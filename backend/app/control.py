"""The gate between a button and a beamline (merged from compass_remote, 2026-12-07).

CoMPASS does whatever anyone who reaches its remote-control port tells it; for
commands sent through this service that stops here. Every command passes, in order:

  1. **armed** -- the source's `control_enabled` is on. A source is never born
     armed, and pointing its commands elsewhere disarms it (source.py).
  2. **reachable** -- a fresh probe (GET /compass) finds CoMPASS's remote control.
  3. **fresh picture** -- the ssh view is polled again and must be live (younger
     than STALE_AFTER). There is no "blind" mode: a DAQ this panel cannot see is
     not commanded.
  4. **expectation** -- STOP carries the run number the operator saw and is refused
     if another run is open; START is refused while a run is open (a stale tab
     cannot stop or restart the wrong run).
  5. **one at a time** -- a per-source lock and a cooldown.

Only the ACTIVE source is commanded (one DAQ at a time, as it is watched). Who may:
access.who's control -- a portal manager or this service's admin (the page's
Control mode); run on its own, whoever reaches it (this machine by default).
Whatever happens is one line in the audit log (app/audit.py).

`timedRunDuration` is SECONDS on the wire even though CoMPASS stores milliseconds.
"""
from __future__ import annotations

import threading
import time
from typing import Any

from fastapi import HTTPException

from . import audit, compass_http, source
from .config import COMMAND_COOLDOWN, STALE_AFTER
from .watcher import watchers

_locks: dict[str, threading.Lock] = {}
_last_sent: dict[str, float] = {}
_locks_lock = threading.Lock()


def _lock_for(source_id: str) -> threading.Lock:
    with _locks_lock:
        return _locks.setdefault(source_id, threading.Lock())


class Refused(Exception):
    """Not sent. `reason` is a sentence for the operator; `code` an HTTP code."""

    def __init__(self, reason: str, code: int = 409, **extra: Any) -> None:
        super().__init__(reason)
        self.reason, self.code, self.extra = reason, code, extra


def _open_run(view: dict[str, Any]) -> int | None:
    """The run CoMPASS has open, by this watch's own judgement (watcher.py)."""
    run = view.get("current_run") or view.get("live_run") or {}
    return run.get("run_number")


def _expected_view(view: dict[str, Any]) -> dict[str, Any]:
    link = view.get("link") or {}
    return {"system_state": view.get("system_state"), "open_run": _open_run(view),
            "ssh_state": link.get("state"),
            "ssh_age_s": round(link["age_seconds"], 1) if link.get("age_seconds") is not None else None,
            "control_state": (view.get("control") or {}).get("state")}


def _gate(src: source.Source, needs_state: bool = True) -> dict[str, Any]:
    """Steps 1-3. Returns the fresh view the caller's expectation is checked against."""
    watch = watchers.get(src.id)
    if not src.enabled:
        raise Refused("This source is switched off (not watched). Enable it first.")
    if not src.control_port:
        raise Refused("This source has no remote-control port: it is watched only.", 409)
    if not src.control_enabled:
        raise Refused("Remote control for this source is DISARMED. Arm it first.", 423)
    link = watch.probe_now(src)
    if not link["ok"]:
        raise Refused(f"CoMPASS's remote control does not answer at {link['endpoint']}: {link['detail']}", 502)
    if needs_state:
        watch.poll_now(wait=min(STALE_AFTER, 6.0))
    view = watch.snapshot()
    ssh = view.get("link") or {}
    if ssh.get("state") != "live":
        raise Refused(f"The DAQ state is not fresh (ssh link is {ssh.get('state')}"
                      f"{': ' + ssh['error'] if ssh.get('error') else ''}). "
                      "Refusing to command a DAQ this panel cannot currently see.", 409)
    return view


def _cooldown(source_id: str) -> None:
    wait = COMMAND_COOLDOWN - (time.monotonic() - _last_sent.get(source_id, 0.0))
    if wait > 0:
        raise Refused(f"Another command went to this DAQ {COMMAND_COOLDOWN - wait:.1f} s ago; "
                      f"wait {wait:.1f} s.", 429)


def _finish(src: source.Source, action: str, who: str, via: str, address: str, params: dict[str, Any],
            expected: dict[str, Any], reply: compass_http.Reply, note: str = "") -> dict[str, Any]:
    _last_sent[src.id] = time.monotonic()
    entry = audit.record(src.id, action=action, who=who, via=via, address=address, params=params,
                         expected=expected, outcome="sent-ok" if reply.ok else "sent-failed",
                         reply=reply.as_dict(), note=note)
    watchers.get(src.id).resettle()                  # whatever happened, look again
    return {"ok": reply.ok, "action": action, "reply": reply.as_dict(), "audit": entry}


def _refuse(src_id: str, action: str, who: str, via: str, address: str, params: dict[str, Any],
            expected: dict[str, Any], err: Refused) -> None:
    audit.record(src_id, action=action, who=who, via=via, address=address, params=params,
                 expected=expected, outcome="refused", note=err.reason)
    raise HTTPException(err.code, {"error": err.reason, **err.extra})


def active() -> source.Source:
    return source.get(None)


def start(who: str, via: str, address: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Optionally set parameters, then START. If setting them fails, START is not sent:
    a run with the wrong name or length is what the panel is here to prevent."""
    src = active()
    params = dict(params or {})
    expected: dict[str, Any] = {}
    with _lock_for(src.id):
        try:
            clean = {k: compass_http.normalise(k, v) for k, v in params.items()}
            view = _gate(src)
            expected = _expected_view(view)
            run = _open_run(view)
            if run is not None:
                raise Refused(f"Run {run} is open right now. STOP it first.", 409, open_run=run)
            _cooldown(src.id)
        except Refused as err:
            _refuse(src.id, "start", who, via, address, params, expected, err)
        except compass_http.ParameterError as err:
            _refuse(src.id, "start", who, via, address, params, expected, Refused(str(err), 422))
        base = src.control_base()
        if clean:
            reply = compass_http.set_parameters(base, clean)
            result = _finish(src, "set_parameters", who, via, address, clean, expected, reply, note="before START")
            if not reply.ok:
                return {**result, "ok": False, "stopped_at": "set_parameters"}
            time.sleep(0.3)                         # let CoMPASS apply them before it is told to go
        return _finish(src, "start", who, via, address, {}, expected, compass_http.start(base))


def stop(who: str, via: str, address: str, expect_run: int | None, force: bool = False) -> dict[str, Any]:
    """STOP the run the caller names; nothing is sent if another run is open.
    `force` sends STOP whatever this panel thinks is open (for a CoMPASS whose GUI
    shows acquiring while no files move) -- still armed, reachable and audited."""
    src = active()
    params = {"expect_run": expect_run, "force": force}
    expected: dict[str, Any] = {}
    with _lock_for(src.id):
        try:
            view = _gate(src, needs_state=not force)
            expected = _expected_view(view)
            run = _open_run(view)
            if not force:
                if run is None:
                    raise Refused("No run is open according to the DAQ host; nothing to stop. "
                                  "(Force STOP if the CoMPASS window disagrees.)", 409)
                if expect_run is None:
                    raise Refused(f"Say which run you mean: run {run} is open. Pass expect_run.", 428, open_run=run)
                if int(expect_run) != int(run):
                    raise Refused(f"You asked to stop run {expect_run}, but run {run} is the one open now. "
                                  "Look again.", 409, open_run=run)
            _cooldown(src.id)
        except Refused as err:
            _refuse(src.id, "stop", who, via, address, params, expected, err)
        return _finish(src, "stop", who, via, address, params, expected, compass_http.stop(src.control_base()))


def set_parameters(who: str, via: str, address: str, params: dict[str, Any]) -> dict[str, Any]:
    """Run parameters without starting (CoMPASS takes them only while idle)."""
    src = active()
    expected: dict[str, Any] = {}
    with _lock_for(src.id):
        try:
            if not params:
                raise Refused("Nothing to set.", 422)
            clean = {k: compass_http.normalise(k, v) for k, v in params.items()}
            view = _gate(src)
            expected = _expected_view(view)
            run = _open_run(view)
            if run is not None:
                raise Refused(f"Run {run} is open; CoMPASS takes parameters only while idle.", 409)
            _cooldown(src.id)
        except Refused as err:
            _refuse(src.id, "set_parameters", who, via, address, params, expected, err)
        except compass_http.ParameterError as err:
            _refuse(src.id, "set_parameters", who, via, address, params, expected, Refused(str(err), 422))
        return _finish(src, "set_parameters", who, via, address, clean, expected,
                       compass_http.set_parameters(src.control_base(), clean))


def load_config(who: str, via: str, address: str, name: str) -> dict[str, Any]:
    """`loadConfigFile=<name>`: CoMPASS replaces its whole configuration with a file
    from its project folder. Idle only; a bare file name (compass_http refuses paths)."""
    return set_parameters(who, via, address, {"loadConfigFile": name})


def guarded_write(src: source.Source, who: str, via: str, address: str, params: dict[str, Any], do) -> Any:
    """A write on the DAQ host that is not a CoMPASS command (a new configuration file
    over ssh): the same door -- watched, a control port, ARMED -- and the same lock and
    cooldown. `do()` does the write; the caller records how it went."""
    with _lock_for(src.id):
        try:
            if not src.enabled:
                raise Refused("This source is switched off (not watched). Enable it first.")
            if not src.control_port:
                raise Refused("This source has no remote-control port: it is watched only.", 409)
            if not src.control_enabled:
                raise Refused("Remote control for this source is DISARMED. Arm it first.", 423)
            _cooldown(src.id)
        except Refused as err:
            _refuse(src.id, "config_write", who, via, address, params, {}, err)
        try:
            return do()
        finally:
            _last_sent[src.id] = time.monotonic()


def arm(who: str, via: str, address: str, armed: bool) -> dict[str, Any]:
    src = active()
    try:
        updated = source.set_armed(src.id, armed)
    except source.SourceError as err:
        raise HTTPException(409, {"error": str(err)}) from None
    audit.record(src.id, action="arm" if armed else "disarm", who=who, via=via, address=address,
                 outcome="sent-ok", note=f"remote control {'ARMED' if armed else 'disarmed'} for {updated.control_base()}")
    watchers.get(src.id).probe_now(updated)
    return {"ok": True, "source": updated.as_dict()}
