"""The watch: one thread that polls the DAQ host over ssh, and the view it holds.

This used to mirror a second service running on the DAQ host. It does not any
more: the collector goes over ssh, so the machine being watched needs an ssh key
and nothing else. Changing which CoMPASS this panel shows is a settings change,
not a deployment -- which is the whole reason the service exists in this shape.

The division of labour with `remote/collect.py` is deliberate. The collector,
which runs on someone else's machine and sees exactly one moment, reports facts:
sizes, mtimes, parsed counters, timestamps converted in the timezone they were
written in. Everything that needs MEMORY is decided here: how fast a run is
writing, whether it counts as live, how stale the view is, and the run
catalogue that outlives any single poll.

Four things hold regardless of what the DAQ host does.

**The request path never touches the network.** Browsers and elog are answered
from the snapshot this thread refreshes. elog gives up after 5 s and its
realtime mode asks twice a second; an ssh round trip per request would turn one
slow link into a stalled logbook.

**A stale view is labelled, never disguised.** `link.state` is `live`, `stale`
or `offline` and `link.age_seconds` says how old the numbers are. A panel that
quietly shows a two-hour-old "running" is worse than a blank one: the blank one
at least looks broken.

**History accumulates here.** The catalogue survives the DAQ host rebooting,
the network going away, and this service restarting.

**The target can change under it.** `source.generation()` is checked every
poll, so saving new settings in the browser re-points the watch on the next
tick -- no restart, and the old ssh connection is dropped rather than left to
expire.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timezone
from typing import Any

from . import remote, source
from .config import (
    FETCH_TIMEOUT,
    PROBE_INTERVAL,
    HISTORY_LIMIT,
    OFFLINE_AFTER,
    STALE_AFTER,
)

log = logging.getLogger("compass.watcher")

#: State file names, per source. `source.data_dir(id)` says where.
SNAPSHOT_NAME = "last_snapshot.json"
HISTORY_NAME = "run_history.json"

#: Bumped whenever the shape of a stored run, or the key it is filed under,
#: changes. A file from an older schema is dropped rather than migrated: the
#: catalogue is rebuilt from the DAQ host on the very next poll, so the cost is
#: one poll, and a half-migrated history is a bug that hides for months.
HISTORY_SCHEMA = 2

HISTORY_WRITE_INTERVAL = 15.0
LINK_EVENTS = 50

#: Write-rate samples kept for the portal's live tile sparkline. Sixty at a
#: two-second poll is the last two minutes -- enough to show the shape of the
#: rate, small enough that a wall polling every few seconds can carry it.
RATE_HISTORY = 60

#: How far the clock CoMPASS writes into `run_*_info.txt` and the clock the
#: filesystem stamps on the data may disagree before it is a bug rather than
#: rounding. They normally agree to under a second; a mislabelled timezone is at
#: least half an hour.
CLOCK_SKEW_TOLERANCE = 300.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _run_key(run: dict[str, Any]) -> str:
    """Identity of a run across DAQ directories AND across machines.

    `run_number` alone is not it: CoMPASS numbers runs per directory and this
    watches several, so two different runs are both `run_1`. The full remote
    path is unique within a machine, and the machine is in the key because the
    target is a setting that can change -- pointing the panel at another
    machine must not merge its run 1 into the previous one's.

    The machine is identified by the name it reports for ITSELF, not by the
    address we happened to reach it at. `tops`, `192.168.1.37` and
    `top-tier@192.168.1.37` are three ways of typing one computer, and keying
    on the address made re-pointing the panel from the alias to the IP list
    every run twice.
    """
    return f"{run.get('host') or '?'}:{run.get('path') or run.get('daq_dir')}"


def _sort_key(run: dict[str, Any]) -> tuple:
    return (run.get("run_number") or -1, str(run.get("modified_at") or ""))


def clock_skew(run: dict[str, Any] | None) -> dict[str, Any] | None:
    """Do the two clocks describing one run agree?

    `started_at`/`stopped_at` are parsed from CoMPASS's `run_*_info.txt`, which
    carries no timezone and is written on the DAQ host's own clock;
    `modified_at` comes from stat and is unambiguous. For a finished run they
    describe the same moment -- the last write to the directory IS the stop --
    so a difference of hours is not a measurement, it is a timezone that was
    relabelled rather than converted.

    That bug was real: until 2026-09-05 every run read nine hours into the
    future. The conversion now happens on the DAQ host, in the timezone the
    string was written in, which is both correct and portable to a CoMPASS
    anywhere else. This check is what would catch it going wrong again -- wrong
    timestamps are otherwise indistinguishable from right ones.
    """
    if not run:
        return None
    stopped = _parse(run.get("stopped_at"))
    modified = _parse(run.get("modified_at"))
    if stopped is None or modified is None:
        return None
    seconds = (stopped - modified).total_seconds()
    if abs(seconds) < CLOCK_SKEW_TOLERANCE:
        return None
    hours = seconds / 3600.0
    return {
        "seconds": seconds,
        "hours": hours,
        "run_number": run.get("run_number"),
        "stopped_at": run.get("stopped_at"),
        "modified_at": run.get("modified_at"),
        "detail": (
            f"run {run.get('run_number')} says it stopped at "
            f"{run.get('stopped_at')}, but its files were last written at "
            f"{run.get('modified_at')} — {hours:+.1f} h apart. The run times come "
            f"from run_*_info.txt, which CoMPASS writes with no timezone; the "
            f"file times come from stat and are right."
        ),
    }


class Watcher:
    """One machine's watch. Everything about it is per-instance: its thread, its
    snapshot, its run history, its ssh connection and its files. Two watchers
    share nothing, which is what lets one DAQ host going away leave the other
    panel untouched."""

    def __init__(self, source_id: str) -> None:
        self.source_id = source_id
        self._dir = source.data_dir(source_id)
        self._snapshot_file = self._dir / SNAPSHOT_NAME
        self._history_file = self._dir / HISTORY_NAME
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()

        self._payload: dict[str, Any] | None = None      # last good collection
        self._collected_at: datetime | None = None
        self._from_cache = False
        self._error: dict[str, str] | None = None
        self._latency_ms: float | None = None
        self._failures = 0
        self._polls = 0
        self._ok = 0
        self._deep_last = 0

        self._history: dict[str, dict[str, Any]] = {}
        self._samples: dict[str, dict[str, float]] = {}
        self._history_dirty = False
        self._history_written = 0.0

        self._events: deque[dict[str, str]] = deque(maxlen=LINK_EVENTS)
        self._link_up: bool | None = None

        #: The run this watch believes is going, as a run key. Boundaries are
        #: the transitions of this value and nothing else.
        self._live_key: str | None = None
        #: True until the first successful poll. The state found then is
        #: ADOPTED, not announced: a run already going when the service starts
        #: did not start because the service started, and a restart mid-run must
        #: not put a second "run began" in the logbook.
        self._adopting = True

        #: Called with (watcher, record, detected_late_seconds).
        self.on_run_started: list = []
        self.on_run_ended: list = []

        #: Recent write rates (bytes/s) for the live tile, oldest first. Cleared
        #: when the run changes: a sparkline carrying the previous run's shape
        #: into a new one would be drawing a fact that never happened.
        self._rates: deque[float] = deque(maxlen=RATE_HISTORY)
        self._generation = -1
        self._host = ""
        self._paused = False
        #: The remote-control port's last connection test (merged from compass_remote):
        #: GET /compass, which changes nothing on the DAQ.
        self._control: dict[str, Any] = {}
        self._probed_at = 0.0

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        self._load_cache()
        self._thread = threading.Thread(target=self._loop,
                                        name=f"compass-watch-{self.source_id}",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=FETCH_TIMEOUT + 2.0)
        self._write_history(force=True)
        self._write_snapshot()

    def resettle(self) -> None:
        """The target changed: poll it now rather than at the next tick."""
        self._wake.set()

    def _source(self) -> source.Source | None:
        """This watcher's settings, or None if the source has been removed."""
        try:
            return source.get(self.source_id)
        except KeyError:
            return None

    def _loop(self) -> None:
        while not self._stop.is_set():
            src = self._source()
            if src is None:               # removed under us; the registry stops us
                self._stop.wait(1.0)
                continue
            began = time.monotonic()
            try:
                self._poll_once(src)
            except Exception as err:
                # A fault in THIS service, not in the machine being watched.
                # It used to be only logged, which left `link.error` empty and
                # the panel showing its generic "the DAQ host did not answer" --
                # so a monitoring service that could not read its own collector
                # script spent an hour blaming a DAQ host that was perfectly
                # fine. Whatever is wrong, say whose fault it is.
                log.exception("poll failed")
                with self._lock:
                    self._polls += 1
                    self._failures += 1
                    self._error = {
                        "error": (f"The monitoring service failed while polling "
                                  f"{src.describe()}: {type(err).__name__}: {err}"),
                        "hint": ("This is a fault in compass_monitoring itself, not "
                                 "in the DAQ host. Its log has the traceback; a "
                                 "restart clears anything left over from a move or "
                                 "an upgrade."),
                        "internal": "yes",
                        "detail": traceback.format_exc()[-1200:],
                    }
                self._note_link(False, f"{type(err).__name__}: {err}")
            if src.enabled and src.control_port and time.monotonic() - self._probed_at >= PROBE_INTERVAL:
                self.probe_now(src)
            elapsed = time.monotonic() - began
            self._wake.wait(max(0.2, src.poll_interval - elapsed))
            self._wake.clear()

    # ── Polling ──────────────────────────────────────────────────────────────

    def _poll_once(self, src: source.Source) -> None:
        generation = source.generation()
        with self._lock:
            changed = generation != self._generation and self._generation != -1
            previous_host = self._host
            self._generation = generation
            self._host = src.host
            # Everything we hold, whichever machine it came from: the collector
            # only ever asks about paths it just listed on the machine it is on,
            # so a stale path from another host simply never matches.
            known = {} if changed else {
                run["path"]: {"dir_mtime": run["dir_mtime"]}
                for run in self._history.values()
                if run.get("path") and run.get("dir_mtime") is not None
            }
        if changed:
            # A new target invalidates the incremental sweep and the write-rate
            # samples; the old host's multiplexed connection is dropped rather
            # than left to idle out.
            log.info("target changed to %s; re-reading everything", src.describe())
            with self._lock:
                self._samples.clear()
            if previous_host and previous_host != src.host:
                remote.close(source.Source(host=previous_host))

        if not src.enabled:
            # Coming back from disconnected is the same as starting up: whatever
            # is going then was not started by us noticing it.
            self._adopting = True
            # Switched off. Nothing is polled and the ssh connection is dropped,
            # but the settings and the catalogue are kept -- a service whose job
            # is remembering what a DAQ did must not forget it just because
            # somebody stopped watching.
            with self._lock:
                if not self._paused:
                    self._paused = True
                    log.info("watch disabled; not polling %s", src.describe())
                    remote.close(src)
            return
        with self._lock:
            was_paused, self._paused = self._paused, False
        if was_paused:
            log.info("watch enabled; polling %s", src.describe())

        try:
            payload = remote.collect(src, timeout=FETCH_TIMEOUT, known=known)
        except remote.RemoteError as err:
            with self._lock:
                self._polls += 1
                self._failures += 1
                self._error = err.as_dict()
            self._note_link(False, err.message)
            return

        self._absorb(src, payload)
        self._note_link(True, None)
        self._write_snapshot()
        self._write_history()

    def _absorb(self, src: source.Source, payload: dict[str, Any]) -> None:
        remote_now = float(payload.get("now_ts") or time.time())
        # What the machine calls itself. Falls back to how we addressed it only
        # if it somehow did not say.
        machine = payload.get("hostname") or src.host
        compass_running = any(p.get("running") for p in payload.get("processes") or [])
        latest_number = payload.get("latest_run_number")

        with self._lock:
            merged: list[dict[str, Any]] = []
            for entry in payload.get("runs") or []:
                entry["host"] = machine
                key = _run_key(entry)
                if entry.get("unchanged"):
                    # The collector says this one is untouched; our copy is the
                    # record. Missing it entirely means the cache was dropped,
                    # so ask for it in full next poll by forgetting its mtime.
                    held = self._history.get(key)
                    if held is None:
                        continue
                    record = dict(held)
                    record["dir_mtime"] = entry.get("dir_mtime")
                else:
                    record = entry

                record["activity"] = self._activity(key, record, remote_now,
                                                    src.live_file_window)
                record["state"] = self._state(record, compass_running, latest_number,
                                              src.armed_max_quiet)
                record["duration_seconds"] = self._duration(record, remote_now)
                record["elapsed_s"] = self._elapsed(record, remote_now)
                self._history[key] = record
                merged.append(record)

            if len(self._history) > HISTORY_LIMIT:
                keep = sorted(self._history.items(), key=lambda kv: _sort_key(kv[1]),
                              reverse=True)[:HISTORY_LIMIT]
                self._history = dict(keep)

            merged.sort(key=_sort_key, reverse=True)
            live = next((r for r in merged if r["state"] == "running"), None)
            # The run CoMPASS has open, whether or not it wrote in the last few
            # seconds. A DAQ at a low rate flushes in bursts -- 30 s of silence
            # inside a perfectly healthy run is ordinary -- so "is a run open"
            # (newest, no stop time, CoMPASS up) and "is it writing right now"
            # are two different questions. Boundaries and the portal's live
            # tile ask the first; the run rows ask the second.
            current = live or next((r for r in merged if r["state"] == "armed"), None)
            payload["_current_run"] = current
            payload["_live_run"] = live
            payload["_latest_run"] = merged[0] if merged else None
            payload["_compass_running"] = compass_running

            boundaries = self._boundaries(current, remote_now)
            if boundaries:
                self._rates.clear()
            if live is not None:
                rate = (live.get("activity") or {}).get("write_rate_bps")
                if rate is not None:
                    self._rates.append(float(rate))

            self._payload = payload
            self._collected_at = _now()
            self._from_cache = False
            self._error = None
            self._latency_ms = payload.get("latency_ms")
            self._deep_last = int(payload.get("runs_read_deep") or 0)
            self._failures = 0
            self._polls += 1
            self._ok += 1
            self._history_dirty = True

        # Announced OUTSIDE the lock: a listener that posts to a logbook must
        # never be able to hold up the next poll, and must never be able to
        # deadlock this watch by asking it a question while it is answering.
        for kind, record, late in boundaries:
            for listener in (self.on_run_started if kind == "start" else self.on_run_ended):
                try:
                    listener(self, record, late)
                except Exception:             # pragma: no cover - never the watch's problem
                    log.exception("a %s listener failed for run %s",
                                  kind, record.get("run_number"))

    def _boundaries(self, live: dict[str, Any] | None,
                    remote_now: float) -> list[tuple[str, dict[str, Any], float]]:
        """What changed about which run is going. Call holding the lock.

        Returns `(kind, record, detected_late_seconds)` in the order they
        happened -- an end before the start that replaced it.

        A run that simply stopped writing for a while is NOT an end: the end of
        a run is CoMPASS writing its stop time, a different run becoming the
        open one, or CoMPASS going away -- all of which take the open run out
        of `current`. Judging it by file activity alone put a false "run ended"
        in the logbook every time a low-rate run paused between flushes.

        `detected_late_seconds` is how long after the fact this was noticed, and
        it is the reason a watcher may announce a boundary at all rather than
        pretending to be the DAQ. A run is judged live by its files still
        changing, so a boundary crossed while this service was stopped, or while
        the link was down, is found afterwards. Reporting that as "now" would be
        a lie the logbook would keep forever.
        """
        key = _run_key(live) if live else None
        if key == self._live_key:
            return []

        previous_key, self._live_key = self._live_key, key
        if self._adopting:
            # First poll: take the world as we find it and say nothing.
            self._adopting = False
            if key and live is not None:
                log.info("joined run %s already in progress", live.get("run_number"))
            return []

        out: list[tuple[str, dict[str, Any], float]] = []
        if previous_key is not None:
            ended = self._history.get(previous_key)
            if ended:
                stopped = _parse(ended.get("stopped_at"))
                late = (remote_now - stopped.timestamp()) if stopped else 0.0
                out.append(("end", ended, max(0.0, late)))
        if key and live is not None:
            started = _parse(live.get("started_at"))
            late = (remote_now - started.timestamp()) if started else 0.0
            out.append(("start", live, max(0.0, late)))
        return out

    def _activity(self, key: str, run: dict[str, Any], remote_now: float,
                  window: float) -> dict[str, Any]:
        """Write rate and liveness, from this poll and the one before it.

        Both timestamps come from the DAQ host, never from ours: the two clocks
        can differ by seconds and a rate computed across them would swing with
        the difference rather than with the data.
        """
        modified = run.get("modified_ts")
        size = float(run.get("total_size_bytes") or 0)
        previous = self._samples.get(key)

        delta_bytes = delta_seconds = write_rate = None
        if previous is not None:
            delta_bytes = size - previous["size"]
            delta_seconds = max(0.0, remote_now - previous["at"])
            if delta_seconds > 0:
                write_rate = max(0.0, delta_bytes / delta_seconds)
        self._samples[key] = {"size": size, "at": remote_now}

        since = max(0.0, remote_now - modified) if modified else None
        return {
            "seconds_since_update": since,
            "recently_updated": bool(since is not None and since <= window),
            "delta_bytes": delta_bytes,
            "delta_seconds": delta_seconds,
            "write_rate_bps": write_rate,
            "last_file_update_at": run.get("modified_at"),
        }

    @staticmethod
    def _state(run: dict[str, Any], compass_running: bool,
               latest_number: Any, max_quiet: float = 180.0) -> str:
        # A run CoMPASS has written a stop time for is over, full stop. This
        # used to fall through to the `armed` branch whenever it was still the
        # newest run, which kept it standing as the open run — so its end was
        # not noticed until a LATER run appeared and took `latest_number` away
        # from it. Run 616 stopped at 10:34:53 and reached the logbook at
        # 10:46:45, arriving beside "Run 617" as though the two had happened
        # together.
        if run.get("stopped_at"):
            return "stopped"
        if compass_running and (run.get("activity") or {}).get("recently_updated"):
            return "running"
        # Newest run, CoMPASS up, not writing this second: either set up and not
        # started yet, or an open run between flushes. Both are "the open run" —
        # which is why boundaries watch `live or armed` and not `live` alone.
        #
        # HOW LONG a run may be silent and still be open is not ours to bound.
        # Run 635 wrote 50 kB in 45 minutes with THIRTEEN MINUTE gaps between
        # flushes, and it was a perfectly healthy run the whole time. Any
        # timeout short enough to catch an abandoned run would have declared
        # that one dead and put a false end in the logbook.
        #
        # What CAN be said is that a run which has produced no data file at all
        # is not taking data. CoMPASS creates DataR_run_N.root the moment
        # acquisition starts, so a run directory holding nothing but
        # settings.xml — run 634, made 20:51, never anything else — was set up
        # and abandoned. That, and only that, is what `max_quiet` applies to.
        if compass_running and run.get("run_number") == latest_number:
            quiet = (run.get("activity") or {}).get("seconds_since_update")
            if run.get("data_files") or quiet is None or quiet <= max_quiet:
                return "armed"
        return "stopped"

    @staticmethod
    def _elapsed(run: dict[str, Any], remote_now: float) -> float | None:
        """How long this run has been going -- ESTIMATED when it has to be.

        CoMPASS writes `run_N_info.txt`, and with it the start time, only when
        the run STOPS. So a run in progress has no start time at all, which is
        exactly when somebody wants to know how long it has been going.

        The run directory's mtime stands in: CoMPASS creates the directory and
        its first files when the run starts, and appending to a file afterwards
        does not touch the directory. It is good to a few seconds, which is
        what an elapsed readout needs.

        Deliberately a SEPARATE field from `duration_seconds`, which stays None
        until the real start time exists. An estimate is fine on a wall tile and
        wrong in a logbook entry or a clock-skew check, so the two never share
        a name.
        """
        exact = Watcher._duration(run, remote_now)
        if exact is not None:
            return exact
        if run.get("state") != "running":
            return None
        started = run.get("dir_mtime")
        if started is None:
            return None
        return max(0.0, remote_now - float(started))

    @staticmethod
    def _duration(run: dict[str, Any], remote_now: float) -> float | None:
        started = _parse(run.get("started_at"))
        if started is None:
            return None
        stopped = _parse(run.get("stopped_at"))
        if stopped is not None:
            return (stopped - started).total_seconds()
        if run.get("state") == "running":
            return max(0.0, remote_now - started.timestamp())
        return None

    def _note_link(self, up: bool, error: str | None) -> None:
        with self._lock:
            if self._link_up is up:
                return
            first = self._link_up is None
            self._link_up = up
            self._events.appendleft({"at": _now().isoformat(),
                                     "state": "up" if up else "down",
                                     "detail": error or ("connected" if up else "")})
        if not first:
            log.info("DAQ host is back") if up else log.warning(
                "DAQ host unreachable: %s", error)

    # ── Persistence ──────────────────────────────────────────────────────────

    def _load_cache(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        try:
            cached = json.loads(self._snapshot_file.read_text())
        except (OSError, ValueError):
            cached = None
        if isinstance(cached, dict) and isinstance(cached.get("payload"), dict):
            self._payload = cached["payload"]
            self._from_cache = True
            self._collected_at = _parse(cached.get("collected_at"))
            log.info("restored the cached view from %s", cached.get("collected_at"))

        try:
            stored = json.loads(self._history_file.read_text())
        except (OSError, ValueError):
            stored = None
        schema = stored.get("schema") if isinstance(stored, dict) else None
        runs = stored.get("runs") if isinstance(stored, dict) else stored
        if schema != HISTORY_SCHEMA:
            if runs:
                log.info("run history is schema %s, this build writes %s — "
                         "dropping it; the next poll rebuilds the catalogue",
                         schema, HISTORY_SCHEMA)
            return
        if isinstance(runs, list):
            for run in runs:
                if isinstance(run, dict) and run.get("host"):
                    self._history[_run_key(run)] = run
            log.info("restored %d run(s) from the local history", len(self._history))

    @staticmethod
    def _write_json(path, payload: dict[str, Any]) -> None:
        """Replace atomically: a half-written history that fails to parse on the
        next start would throw away every run collected, to save one poll."""
        temporary = path.with_suffix(path.suffix + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(payload, indent=1, default=str) + "\n")
            os.replace(temporary, path)
        except OSError as err:
            log.warning("could not write %s: %s", path, err)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _write_snapshot(self) -> None:
        with self._lock:
            if self._payload is None:
                return
            payload = {"collected_at": self._collected_at.isoformat()
                       if self._collected_at else None,
                       "host": self._host,
                       "payload": self._payload}
        self._write_json(self._snapshot_file, payload)

    def _write_history(self, force: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if not self._history_dirty:
                return
            if not force and now - self._history_written < HISTORY_WRITE_INTERVAL:
                return
            self._history_dirty = False
            self._history_written = now
            runs = sorted(self._history.values(), key=_sort_key, reverse=True)
        self._write_json(self._history_file, {"schema": HISTORY_SCHEMA,
                                        "written_at": _now().isoformat(),
                                        "runs": runs})

    # ── Remote control: the probe, and a fresh look on demand ────────────────

    def probe_now(self, src: source.Source | None = None) -> dict[str, Any]:
        """Test the remote-control port now (GET /compass: safe, changes nothing)."""
        from . import compass_http

        src = src or self._source()
        self._probed_at = time.monotonic()
        if src is None or not src.control_port:
            with self._lock:
                self._control = {}
            return self.control_link()
        reply = compass_http.probe(src.control_base())
        with self._lock:
            self._control = {**reply.as_dict(), "at": _now().isoformat(), "endpoint": src.control_base()}
        return self.control_link()

    def control_link(self) -> dict[str, Any]:
        src = self._source() or source.Source(id=self.source_id, host="?")
        with self._lock:
            last = dict(self._control)
        if not src.control_port:
            return {"state": "none", "ok": False, "armed": False, "endpoint": None,
                    "detail": "No remote-control port is set for this source: it is watched only."}
        state = "unknown" if not last else ("up" if last.get("ok") else "down")
        return {"state": state, "ok": bool(last.get("ok")), "armed": src.control_enabled,
                "endpoint": src.control_base(), "detail": last.get("detail") or "not tested yet",
                "at": last.get("at"), "latency_ms": last.get("latency_ms"), "status": last.get("status")}

    def poll_now(self, wait: float = 6.0) -> bool:
        """Poll now and wait (up to `wait` s) for it to land. True if a new collection came in."""
        with self._lock:
            before, failures = self._collected_at, self._failures
        self._wake.set()
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            time.sleep(0.1)
            with self._lock:
                if self._collected_at != before:
                    return True
                if self._failures != failures:
                    return False
        return False

    # ── The view ─────────────────────────────────────────────────────────────

    def link(self) -> dict[str, Any]:
        src = self._source() or source.Source(id=self.source_id, host="?")
        with self._lock:
            collected, error = self._collected_at, self._error
            latency, failures = self._latency_ms, self._failures
            polls, ok, deep = self._polls, self._ok, self._deep_last
            from_cache = self._from_cache
            events = list(self._events)
            have = self._payload is not None
            payload = self._payload or {}

        age = (_now() - collected).total_seconds() if collected else None
        # `off` and `offline` are different facts and must not share a word.
        # `offline` means we are trying and failing, which is a problem to go
        # and fix. `off` means nobody asked us to watch, which is not.
        if not src.enabled:
            state = "off"
        elif not have or age is None:
            state = "offline"
        elif age <= STALE_AFTER and not from_cache:
            state = "live"
        elif age <= OFFLINE_AFTER and not from_cache:
            state = "stale"
        else:
            state = "offline"

        return {
            "source_id": self.source_id,
            "title": src.title(),
            "host": src.host,
            "user": src.user,
            "target": src.describe(),
            "label": src.label,
            "remote_hostname": payload.get("hostname"),
            "remote_tz": payload.get("tz_name"),
            "remote_tz_offset_seconds": payload.get("tz_offset_seconds"),
            "remote_python": payload.get("python"),
            "daq_dirs": src.daq_dirs,
            "state": state,
            "fresh": state == "live",
            "enabled": src.enabled,
            "age_seconds": age,
            "fetched_at": collected.isoformat() if collected else None,
            "from_cache": from_cache,
            "error": (error or {}).get("error"),
            "hint": (error or {}).get("hint"),
            "detail": (error or {}).get("detail"),
            #: True when the last failure was ours rather than the machine's.
            "internal": bool((error or {}).get("internal")),
            "latency_ms": latency,
            "consecutive_failures": failures,
            "polls": polls,
            "polls_ok": ok,
            "runs_read_deep": deep,
            "stale_after_s": STALE_AFTER,
            "offline_after_s": OFFLINE_AFTER,
            "events": events,
        }

    def snapshot(self) -> dict[str, Any]:
        src = self._source() or source.Source(id=self.source_id, host="?")
        with self._lock:
            payload = dict(self._payload) if self._payload else None
        link = self.link()

        if payload is None:
            return {
                "now": _now().isoformat(), "source_id": self.source_id,
                "link": link, "have_data": False,
                "compass_running": None, "run_active": None, "writing": None,
                # Not "stopped": we do not know that. A watcher that has never
                # heard from its host knows nothing, and `unknown` is the only
                # word for it that cannot be misread as a measurement.
                "system_state": "off" if not src.enabled else "unknown",
                "daq_dirs": src.daq_dirs, "processes": [], "boards": [],
                "live_run": None, "current_run": None, "latest_run": None,
                "runs_known": len(self._history), "clock_skew": None,
                "upstream_errors": [],
                "control": self.control_link(),
            }

        live = payload.get("_live_run")
        current = payload.get("_current_run")
        latest = payload.get("_latest_run")
        running = payload.get("_compass_running")
        return {
            "now": _now().isoformat(),
            "source_id": self.source_id,
            "link": link,
            "have_data": True,
            "upstream_now": payload.get("now"),
            "service": {"name": "compass_monitoring", "source": "ssh"},
            "compass_running": running,
            # A run is ACTIVE when CoMPASS has one open, not when it happens to
            # be flushing this second. Deriving this from `live` alone said
            # "idle" for the thirteen minutes between run 635's flushes, on the
            # tab, in /api/health, and to anything else reading this field --
            # which is exactly the evidence that made a healthy run look dead.
            "run_active": current is not None,
            #: Flushing right now. The other half of the same question, kept
            #: separate because they are answered differently and mean
            #: different things.
            "writing": live is not None,
            "system_state": ("running" if current else "idle" if running else "stopped"),
            "daq_dirs": payload.get("daq_dirs") or src.daq_dirs,
            "global_settings": src.global_settings,
            "processes": payload.get("processes") or [],
            "boards": payload.get("boards") or [],
            "live_run": live,
            "current_run": payload.get("_current_run"),
            "latest_run": latest,
            "upstream_errors": payload.get("errors") or [],
            "runs_known": len(self._history),
            "clock_skew": clock_skew(latest or live),
            "control": self.control_link(),
        }

    def rate_history(self) -> list[float]:
        """Recent write rates, oldest first, for the live tile's sparkline."""
        with self._lock:
            return list(self._rates)

    def runs(self, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            runs = sorted(self._history.values(), key=_sort_key, reverse=True)
        return runs[:limit]

    def run(self, run_number: int, daq_dir: str | None = None) -> dict[str, Any] | None:
        for candidate in self.runs(HISTORY_LIMIT):
            if candidate.get("run_number") != run_number:
                continue
            if daq_dir and candidate.get("daq_dir") != daq_dir:
                continue
            return candidate
        return None

    def current_run(self) -> dict[str, Any] | None:
        view = self.snapshot()
        return (view.get("current_run") or view.get("live_run") or view.get("latest_run")
                or next(iter(self.runs(1)), None))


class Watchers:
    """One watcher per configured source, started and stopped with the list.

    Kept in step lazily, on every access, rather than by having the settings
    module call back into this one: the two would then have to be careful about
    which lock they take first, and a deadlock between "save a setting" and
    "read the panel" is exactly the kind of bug that only shows up under load.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._watchers: dict[str, Watcher] = {}
        self._started = False
        #: Called with each new Watcher before it starts. `app.elog` registers
        #: its run-boundary listeners here, which is how a watch gets a logbook
        #: without this module having to know that logbooks exist.
        self.on_new: list = []

    def start(self) -> None:
        with self._lock:
            self._started = True
        self.sync()

    def stop(self) -> None:
        with self._lock:
            self._started = False
            running, self._watchers = self._watchers, {}
        for w in running.values():
            w.stop()

    def sync(self) -> None:
        """Start watchers for new sources, stop them for removed ones."""
        wanted = set(source.ids())
        with self._lock:
            if not self._started:
                return
            new = [i for i in wanted if i not in self._watchers]
            gone = [i for i in self._watchers if i not in wanted]
            starting = {}
            for i in new:
                starting[i] = self._watchers[i] = Watcher(i)
            stopping = [self._watchers.pop(i) for i in gone]
        for w in starting.values():
            log.info("starting the watch on source '%s'", w.source_id)
            for hook in list(self.on_new):
                try:
                    hook(w)
                except Exception:             # pragma: no cover
                    log.exception("a new-watcher hook failed for '%s'", w.source_id)
            w.start()
        for w in stopping:
            log.info("stopping the watch on source '%s'", w.source_id)
            w.stop()

    def get(self, source_id: str | None = None) -> Watcher:
        self.sync()
        ident = source_id or source.active_id()
        with self._lock:
            found = self._watchers.get(ident)
        if found is None:
            raise KeyError(ident)
        return found

    def all(self) -> list[Watcher]:
        self.sync()
        order = source.ids()
        with self._lock:
            return [self._watchers[i] for i in order if i in self._watchers]

    def resettle(self, source_id: str | None = None) -> None:
        self.sync()
        with self._lock:
            targets = ([self._watchers[source_id]] if source_id in self._watchers
                       else list(self._watchers.values()))
        for w in targets:
            w.resettle()


#: The API and the elog endpoints share this.
watchers = Watchers()
