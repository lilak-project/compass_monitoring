"""This service as a LILAK elog SYSTEM.

A *service* answers when elog asks. A *system* also speaks first: it owns a run
and tells elog when one starts and when it ends, so the elog's run number and
the DAQ's are the same number by construction rather than by someone retyping
it at four in the morning.

This watches the run rather than owning it -- CoMPASS on the DAQ host owns it,
and has no way to tell a logbook anything. Nothing else knows a run has begun,
so the choice is between a watcher announcing it and nobody announcing it.

That has two consequences this module is built around, and neither is hidden.

**elog cannot command a run back.** There is no path from here into CoMPASS, by
design and by the fact that the only entry point is its GUI. Registration buys
the run boundaries, not remote control.

**A boundary is found, not received.** A run is judged live by its files still
changing, so one crossed while this service was stopped or its link was down is
noticed afterwards. Every push therefore carries how late it was noticed, and a
boundary that was already in the past when this watch started is ADOPTED in
silence rather than announced -- restarting the service mid-run must not put a
second "run began" in the logbook. `elog_pushed.json` makes that survive
restarts.

Three things arrive on one endpoint, `POST /api/elog[/<source>]`:

    {"event": "elog_handshake"}    -> who we are (Discover, at registration)
    {"event": "elog_credentials"}  -> elog's address and our API token, saved
    {"mode": "task"|"snapshot"|"realtime", "run_number": N, ...}
                                   -> elog ASKING about a run

and one outbound call, `POST <elog>/api/logs` with that token, on each boundary.

The third is worth spelling out, because "a system pushes" reads as if it only
pushes. It does not: elog reaches a system on the same `request_url` a plain
service uses, so a task log on one of this system's own run formats is filled by
asking us. A request envelope carries no `event` key, which is how the two are
told apart.

elog gives up after **5 seconds** and `realtime` mode repeats up to twice a
second, so a reply is assembled only from the snapshot the poll thread already
holds -- no ssh on the request path.

**Nothing here may disturb the watch.** elog being down, slow, or not yet
registered is the ordinary case, not an error: every push happens on its own
daemon thread and every failure is logged and dropped.

Each watched machine is its own system, registered at its own
`/api/elog/<source>` with its own credentials, so a logbook can hold several
CoMPASS DAQs without their runs merging.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import portal_peer
from .watcher import watchers

log = logging.getLogger("compass.elog")

router = APIRouter(tags=["elog"])

#: elog's own log_type map (routes/logs.py). Only the two boundaries are pushed
#: from here; Init and Monitoring are the operator's to write.
LOG_TYPE_START = 12
LOG_TYPE_END = 13

#: Long enough for a busy elog, short enough that a stuck one cannot pile up
#: threads across a shift.
PUSH_TIMEOUT = 5.0

#: A boundary noticed more than this long after it happened was not observed --
#: it was found later, and the logbook is told so.
LATE_SECONDS = 60.0

#: Written 0600 in the source's own data directory: the token can post logs as
#: this system. Per source, because each machine registers separately.
CREDENTIALS_NAME = "elog_credentials.json"

#: Which boundaries have already gone up, so a restart cannot repeat them.
PUSHED_NAME = "elog_pushed.json"

_push_lock = threading.Lock()


#: Field for field the original list. Do not "improve" this without meaning to
#: create a second log format: elog matches a format by the signature of these
#: keys, so adding one here splits the COMPASS logbook in two.
LOG_FIELDS: list[dict[str, Any]] = [
    {"key": "run_number", "label": "Run", "type": "number"},
    {"key": "state", "label": "State", "type": "text"},
    {"key": "size_bytes", "label": "Size", "type": "number_entry", "unit": "B"},
    {"key": "dead_time", "label": "Dead time", "type": "number_entry", "unit": "%",
     "metric": True},
    {"key": "trigger_rate", "label": "Trigger", "type": "number_entry", "unit": "Hz",
     "metric": True},
    {"key": "note", "label": "Note", "type": "body"},
]


def _default_watch():
    """The machine the un-suffixed endpoint answers about.

    Emphatically NOT the active source. "Active" is which tab somebody has open,
    and it changes when they click one; a logbook that silently started
    recording a different DAQ because an operator looked at another tab would be
    the worst kind of wrong — plausible, unattributable, and only noticed much
    later.

    So it is a stable choice: the source called `default` when there is one (the
    single-target install that elog was first registered against), otherwise the
    first configured. Anything watching more than one machine should register
    `/api/elog/<id>` per machine and not rely on this at all.
    """
    try:
        return watchers.get("default")
    except KeyError:
        pass
    every = watchers.all()
    if not every:
        raise KeyError("default")
    return every[0]


@router.post("/api/elog", summary="LILAK elog handshake and data requests")
async def elog_endpoint(request: Request):
    """One fixed machine — see `_default_watch`. Kept so the registration made
    when this service watched exactly one CoMPASS keeps working."""
    return await _handle(request, None)


@router.post("/api/elog/{source_id}",
             summary="LILAK elog handshake and data requests, about one machine")
async def elog_endpoint_for(source_id: str, request: Request):
    """One endpoint per machine, so elog can hold several COMPASS services at
    once — `compass_tops`, `compass_b03` — each answering about its own DAQ.

    This is why the machine is a URL path rather than a declared field: elog
    matches a log format by the signature of `log_fields`, so adding a
    `machine` key would fork the format and every existing COMPASS entry would
    stop matching. Same fields, different endpoints, one format.
    """
    return await _handle(request, source_id)


async def _handle(request: Request, source_id: str | None):
    try:
        envelope = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"detail": "body must be JSON"})
    if not isinstance(envelope, dict):
        return JSONResponse(status_code=400, content={"detail": "body must be a JSON object"})

    try:
        watch = watchers.get(source_id) if source_id else _default_watch()
    except KeyError:
        return JSONResponse(status_code=404,
                            content={"detail": f"no source '{source_id}'"})

    event = envelope.get("event")

    if event == "elog_handshake":
        log.info("elog handshake for source '%s' from %s",
                 watch.source_id, envelope.get("elog_url") or "?")
        return handshake_payload(watch)

    if event == "elog_credentials":
        url = str(envelope.get("elog_url") or "").strip()
        token = str(envelope.get("elog_token") or "").strip()
        if not url or not token:
            return JSONResponse(
                status_code=400,
                content={"detail": "elog_url and elog_token are both required"})
        save_credentials(watch, url, token)
        log.info("elog credentials stored for source '%s'; runs will be pushed to %s",
                 watch.source_id, url)
        return {"ok": True}

    if event is None and ("mode" in envelope or "format_id" in envelope):
        return status_reply(envelope, watch)

    return JSONResponse(status_code=400, content={"detail": f"unknown event {event!r}"})


def handshake_payload(watch) -> dict[str, Any]:
    view = watch.snapshot()
    link = view["link"]
    host = link.get("host") or "the DAQ host"
    dirs = view.get("daq_dirs") or []
    # One elog service per machine, so several can coexist in one logbook.
    name = "compass" if watch.source_id == "default" else f"compass_{watch.source_id}"
    return {
        "name": name,
        "description": (
            f"CoMPASS on {host}, watched over ssh. Pushes run start and end as "
            "they are found, and answers with the latest run, trigger-rate "
            "summary, dead-time summary, board status and file activity when "
            "asked. Read-only: it cannot start, stop or configure a run, so "
            "elog cannot command one back."
        ),
        "hostname": socket.gethostname(),
        # The DAQ directories are on the OTHER machine, so they are named with
        # it -- a bare /home/... path read on this host points at nothing, and
        # has sent people looking on the wrong box before.
        "directory": ", ".join(f"{host}:{path}" for path in dirs) or host,
        # elog seeds this system's own Init/Start/End/Monitoring run formats and
        # issues a token at registration. That is what buys the run boundaries.
        "is_system": True,
        # Empty on purpose. A system's fields ARE those seeded formats;
        # declaring the six below as well would create a second, unused format
        # beside them. They are still what a data request answers with — see
        # `status_reply` — because elog stores unknown keys on the entry either
        # way, and the format editor can be pointed at them later.
        "log_fields": [],
    }


def status_reply(envelope: dict[str, Any], watch) -> dict[str, Any]:
    """What is going on, as elog's webhook response shape.

    A `task` fill names the run it is filling for and is answered about THAT
    run: a task log opened for run 566 must not quietly report run 569 because
    569 is the one on screen now. `snapshot` and `realtime` mean "now".
    """
    link = watch.link()
    view = watch.snapshot()

    if not view.get("have_data"):
        return {
            "title": "COMPASS: the monitor has no data",
            "body": _link_lines(link, "No snapshot has ever been received."),
            "fields": {"state": "unknown"},
        }

    run = _pick_run(envelope, view, watch)
    if run is None:
        return {
            "title": "COMPASS: no run on record",
            "body": _link_lines(link, "No CoMPASS run has been discovered yet."),
            "fields": {"state": "none"},
        }

    # The open run counts as running even between flushes -- see watcher.py.
    open_run = view.get("current_run") or view.get("live_run")
    live = bool(open_run and open_run.get("run_number") == run.get("run_number"))
    state = "running" if run.get("state") in ("running", "armed") or live else "finished"

    metrics = run.get("metrics") or {}
    activity = run.get("activity") or {}
    hot = metrics.get("hot_channel") or {}

    dead_time = _percent(hot.get("dead_time"))
    trigger_rate = _number(hot.get("input_rate_cps"))
    duration = _number(run.get("duration_seconds"))

    lines = [f"Run {run.get('run_number')} — {state}",
             f"started: {run.get('started_at') or '-'}"]
    if run.get("stopped_at"):
        lines.append(f"stopped: {run['stopped_at']}")
    if duration is not None:
        lines.append(f"duration: {duration:,.0f} s")
    lines.append(f"size: {_size(run.get('total_size_bytes') or 0)}")
    if run.get("daq_dir"):
        lines.append("directory: {}:{}".format(link.get("host") or "?", run["daq_dir"]))
    if activity.get("last_file_update_at"):
        lines.append(f"last file update: {activity['last_file_update_at']}")
    if activity.get("write_rate_bps") is not None:
        lines.append(f"write rate: {_size(int(activity['write_rate_bps']))}/s")
    if metrics.get("channels_active") is not None:
        lines.append(f"channels: {metrics['channels_active']} active "
                     f"of {metrics.get('channels_total', '?')}")
    if hot.get("name"):
        lines.append(f"hot channel: {hot['name']}")
    if trigger_rate is not None:
        lines.append(f"trigger rate: {trigger_rate:,.1f} Hz")
    if dead_time is not None:
        lines.append(f"dead time: {dead_time:.2f} %")

    down = [p.get("label") for p in view.get("processes") or [] if not p.get("running")]
    if down:
        lines.append("DOWN: " + ", ".join(str(d) for d in down))

    # Always last, and always present. A reading pasted into a logbook outlives
    # the page it came from, so how old it was when it was taken has to travel
    # with it.
    lines += ["", _link_sentence(link)]

    return {
        "title": _title(run, state, link),
        "body": "\n".join(lines),
        "fields": {
            "run_number": _number(run.get("run_number")),
            "state": state,
            "size_bytes": _number(run.get("total_size_bytes")),
            "dead_time": dead_time,
            "trigger_rate": trigger_rate,
            "note": _note(view, run, link),
        },
    }


def _pick_run(envelope: dict[str, Any], view: dict[str, Any], watch) -> dict[str, Any] | None:
    mode = str(envelope.get("mode") or "task")
    asked = envelope.get("run_number")
    if mode == "task" and isinstance(asked, int):
        found = watch.run(asked)
        if found is not None:
            return found
    return (view.get("current_run") or view.get("live_run") or view.get("latest_run")
            or next(iter(watch.runs(1)), None))


def _title(run: dict[str, Any], state: str, link: dict[str, Any]) -> str:
    number = run.get("run_number")
    if not link.get("fresh"):
        # The staleness goes in the TITLE, not only the body: a logbook list
        # shows titles, and "running" on a row whose numbers stopped updating an
        # hour ago is the one sentence nobody should have to open an entry to find.
        return f"COMPASS run {number} — last known {state} ({_age(link)} old)"
    return (f"COMPASS run {number} running" if state == "running"
            else f"COMPASS run {number} snapshot")


def _note(view: dict[str, Any], run: dict[str, Any], link: dict[str, Any]) -> str:
    parts = [f"system_state={view.get('system_state')}"]
    if (run.get("activity") or {}).get("recently_updated"):
        parts.append("files are still changing")
    hot = (run.get("metrics") or {}).get("hot_channel") or {}
    if hot.get("name"):
        parts.append(f"hot={hot['name']}")
    parts.append(f"source={link.get('state')}")
    if not link.get("fresh"):
        parts.append(f"age={_age(link)}")
    return "; ".join(parts)


def _link_sentence(link: dict[str, Any]) -> str:
    """Where this reading came from and how old it was when it was taken.

    Always attached, because a number pasted into a logbook outlives the page
    it came from — and this service can be re-pointed at a different machine,
    so "which CoMPASS" is not answered by the logbook's own name either.
    """
    where = "read from {} over ssh".format(link.get("target") or link.get("host") or "?")
    if link.get("fresh"):
        return f"[{where}, current as of {link.get('fetched_at')}]"
    reason = link.get("error") or "the DAQ host did not answer"
    return (f"[STALE — {where}. Last update {link.get('fetched_at') or 'never'} "
            f"({_age(link)} ago): {reason}]")


def _link_lines(link: dict[str, Any], first: str) -> str:
    return "\n".join([first, "", _link_sentence(link)])


def _age(link: dict[str, Any]) -> str:
    seconds = link.get("age_seconds")
    if seconds is None:
        return "unknown"
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


# ── Credentials, per source ──────────────────────────────────────────────────

def _credentials_file(watch):
    from . import source
    return source.data_dir(watch.source_id) / CREDENTIALS_NAME


def load_credentials(watch) -> dict[str, str]:
    """elog's address and our token, or {} before registration."""
    try:
        data = json.loads(_credentials_file(watch).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_credentials(watch, elog_url: str, elog_token: str) -> None:
    path = _credentials_file(watch)
    with _push_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"elog_url": elog_url,
                                    "elog_token": elog_token}, indent=2) + "\n")
        try:
            path.chmod(0o600)
        except OSError:                       # pragma: no cover - exotic filesystem
            log.warning("could not restrict permissions on %s", path)


def registered(watch) -> bool:
    creds = load_credentials(watch)
    return bool(creds.get("elog_url") and creds.get("elog_token"))


# ── Not pushing the same boundary twice ─────────────────────────────────────

def _pushed_file(watch):
    from . import source
    return source.data_dir(watch.source_id) / PUSHED_NAME


def _already_pushed(watch, kind: str, run_key: str) -> bool:
    """Has this exact boundary already gone up?

    Restarts are routine here -- a deploy, a moved directory, a reboot -- and a
    logbook entry cannot be taken back by the thing that wrote it. So the last
    boundary of each kind is remembered on disk and checked before posting.
    """
    try:
        seen = json.loads(_pushed_file(watch).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(seen, dict) and seen.get(kind) == run_key


def _mark_pushed(watch, kind: str, run_key: str) -> None:
    path = _pushed_file(watch)
    with _push_lock:
        try:
            seen = json.loads(path.read_text())
            if not isinstance(seen, dict):
                seen = {}
        except (OSError, ValueError):
            seen = {}
        seen[kind] = run_key
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(seen, indent=2) + "\n")
            os.replace(temporary, path)
        except OSError as err:                # pragma: no cover
            log.warning("could not record the pushed boundary: %s", err)


# ── Pushing a run boundary ──────────────────────────────────────────────────

def _post(watch, log_type: int, run_number: Any, title: str, body: str) -> None:
    """One log into elog. Runs on its own thread; never raises to the caller."""
    creds = load_credentials(watch)
    url, token = creds.get("elog_url"), creds.get("elog_token")
    if not url or not token:
        log.debug("source '%s' has no elog credentials; run %s not pushed",
                  watch.source_id, run_number)
        return
    try:
        # Resolved per call: elog is portal-managed too, and its port is
        # assigned at start time. Ordinary http:// URLs pass through untouched.
        target = portal_peer.resolve(url.rstrip("/")) + "/api/logs"
    except portal_peer.PortalPeerError as err:
        log.warning("cannot reach elog for run %s: %s", run_number, err)
        return

    request = urllib.request.Request(
        target,
        data=json.dumps({"title": title, "body": body, "log_type": log_type,
                         "run_number": run_number, "is_auto": True}).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"},
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=PUSH_TIMEOUT) as answer:
            if answer.status not in (200, 201):
                log.warning("elog answered %s for run %s", answer.status, run_number)
            else:
                log.info("run %s %s pushed to elog for source '%s'", run_number,
                         "start" if log_type == LOG_TYPE_START else "end",
                         watch.source_id)
    except (urllib.error.URLError, OSError, ValueError) as err:
        # The logbook being unreachable must never be the watch's problem.
        log.warning("could not push run %s to elog: %s", run_number, err)


def _push(watch, log_type: int, run_number: Any, title: str, body: str) -> None:
    threading.Thread(target=_post, args=(watch, log_type, run_number, title, body),
                     name=f"elog-push-{watch.source_id}-{run_number}",
                     daemon=True).start()


# ── What the watch calls ────────────────────────────────────────────────────

def _daq_name(watch) -> str:
    """What to call this DAQ in a logbook shared with other systems.

    "Run 540" alone does not say whose, and with two CoMPASS machines it does
    not even say which CoMPASS.
    """
    if watch.source_id == "default":
        return "CoMPASS"
    return f"CoMPASS {watch.link().get('title') or watch.source_id}"


def _local(watch, iso: str | None) -> str:
    """A timestamp in the DAQ host's own clock, which is the one an operator
    standing at that machine was reading."""
    if not iso:
        return "-"
    try:
        when = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    offset = watch.link().get("remote_tz_offset_seconds")
    if isinstance(offset, (int, float)):
        when = when.astimezone(timezone(timedelta(seconds=offset)))
    return when.isoformat()


def _late_note(late: float) -> list[str]:
    if late <= LATE_SECONDS:
        return []
    return ["", f"(noticed {_duration(late)} after the fact — this watcher was "
                f"not running, or could not reach the DAQ host, at the time. "
                f"The time above is the run's, not the entry's.)"]


def _duration(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def run_started(watch, run: dict[str, Any], late: float) -> None:
    from .watcher import _run_key
    key = _run_key(run)
    if _already_pushed(watch, "start", key):
        log.debug("run %s start already pushed", run.get("run_number"))
        return
    number = run.get("run_number")
    # CoMPASS writes run_N_info.txt — and with it the start time — only when the
    # run STOPS, so a run that is going has no recorded start. A bare "-" read as
    # a fault; saying why does not.
    began = run.get("started_at")
    lines = [f"started: {_local(watch, began)}" if began
             else "started: (CoMPASS records the start time only when a run stops)"]
    if run.get("daq_dir"):
        lines.append(f"directory: {watch.link().get('host')}:{run['daq_dir']}")
    boards = run.get("boards") or watch.snapshot().get("boards") or []
    if boards:
        lines.append("boards: " + ", ".join(
            f"{b.get('model')} #{b.get('serial_number')}" for b in boards))
    lines += _late_note(late)
    _mark_pushed(watch, "start", key)
    _push(watch, LOG_TYPE_START, number,
          f"{_daq_name(watch)} · Run {number}", "\n".join(lines))


def run_ended(watch, run: dict[str, Any], late: float) -> None:
    from .watcher import _run_key
    key = _run_key(run)
    if _already_pushed(watch, "end", key):
        log.debug("run %s end already pushed", run.get("run_number"))
        return
    number = run.get("run_number")
    metrics = run.get("metrics") or {}
    hot = metrics.get("hot_channel") or {}
    lines = [f"stopped: {_local(watch, run.get('stopped_at'))}"]
    if run.get("duration_seconds") is not None:
        lines.append(f"elapsed: {run['duration_seconds']:,.0f} s")
    files = run.get("data_files") or []
    if files:
        lines.append(f"size: {_size(run.get('total_size_bytes') or 0)} "
                     f"in {len(files)} file(s)")
        for data in files:
            lines.append(f"  {data.get('name')}  ({_size(data.get('size_bytes') or 0)})")
    else:
        lines.append("no data file found for this run")
    if metrics.get("channels_active") is not None:
        lines.append(f"channels: {metrics['channels_active']} active "
                     f"of {metrics.get('channels_total', '?')}")
    if hot.get("name"):
        lines.append(f"hot channel: {hot['name']} — "
                     f"{(hot.get('input_rate_cps') or 0):,.0f} cps, "
                     f"dead time {hot.get('dead_time') or '?'}")
    lines += _late_note(late)
    # This went up with an EMPTY title on two sibling systems, so the end of a
    # run -- the entry you most want to find -- was a blank row in the list.
    _mark_pushed(watch, "end", key)
    _push(watch, LOG_TYPE_END, number,
          f"{_daq_name(watch)} · Run {number} — finished", "\n".join(lines))


def install(watch) -> None:
    """Announce this watch's run boundaries to elog, and answer about them."""
    if run_started not in watch.on_run_started:
        watch.on_run_started.append(run_started)
    if run_ended not in watch.on_run_ended:
        watch.on_run_ended.append(run_ended)


def _number(value: Any) -> float | None:
    """A number for elog, sent as a PLAIN number rather than a `{"single": x}`
    wrapper. elog canonicalizes only the keys the format declares as
    `number_entry`; anything else passes through and a wrapper reaches the
    logbook rendered as `[object Object]`."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _percent(value: Any) -> float | None:
    """CoMPASS writes dead time as the string `50.07 %`."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    try:
        return float(str(value).replace("%", "").strip())
    except ValueError:
        return None


def _size(n: float) -> str:
    size = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:,.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"
