"""COMPASS DAQ monitoring — the panel on the portal host.

Serves a JSON API plus a WebSocket status stream, and (once the frontend is
built) the single-page UI from the same origin and port.

The only way to start or stop a CoMPASS run is the CoMPASS GUI on the DAQ host,
and this process is not on that host. What it does there is read /proc and the
run directories through a collector shipped over ssh; there is no path from a
browser into the acquisition. Read-only is not a policy it enforces -- it is the
shape of the thing.

The one thing a browser CAN change is which machine is being watched, which is
this service's own configuration and not the DAQ's.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import logging
from collections.abc import AsyncIterator

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from starlette.types import Scope

from fastapi import Body, HTTPException, Query

from . import access, elog, remote, source
from .config import (
    BROADCAST_INTERVAL,
    DEFAULT_RUN_LIMIT,
    FETCH_TIMEOUT,
    HISTORY_LIMIT,
    STATIC_DIR,
)
from .watcher import watchers

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("compass")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Wire the logbook in before any watch starts, so a boundary crossed during
    # start-up is not missed for want of a listener.
    watchers.on_new.append(elog.install)
    watchers.start()
    for src in source.all_sources():
        log.info("source '%s': %s over ssh, %d DAQ directory(ies)%s",
                 src.id, src.describe(), len(src.daq_dirs),
                 "" if src.enabled else " (disconnected)")
        try:
            if src.enabled and not elog.registered(watchers.get(src.id)):
                log.info("source '%s' is not registered with elog yet; run "
                         "boundaries will be watched but not pushed. Register "
                         "portal://compass_monitoring/api/elog/%s", src.id, src.id)
        except KeyError:
            pass
        if src.enabled and not src.daq_dirs:
            log.warning("source '%s' has no DAQ directories — pick one in the "
                        "Sources tab, or it will show nothing.", src.id)
    try:
        yield
    finally:
        watchers.stop()


app = FastAPI(
    title="COMPASS DAQ Monitoring",
    description=(
        "CoMPASS run status, read over ssh from whichever machine is running "
        "the DAQ: which run is going, what it is writing and how fast, the "
        "boards and their temperatures, and every run already taken. The target "
        "machine is a setting, not a deployment — nothing is installed on it. "
        "Read-only: it cannot start, stop or configure anything, and every "
        "reading is stamped with how old it is."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

@app.middleware("http")
async def control_gate(request: Request, call_next):
    """Monitoring callers may read everything and change nothing (access.py)."""
    if access.needs_control(request):
        caller = await run_in_threadpool(access.who, request)
        if not caller["control"]:
            return JSONResponse(
                status_code=403,
                content={"detail": "Monitoring only: choosing the watched machines needs a portal manager or an admin of this service."},
            )
    return await call_next(request)


@app.get("/api/me", tags=["meta"])
async def me(request: Request) -> dict:
    """Who is looking, and whether they may control (the page's mode switch)."""
    return await run_in_threadpool(access.who, request)


# The Vite dev server runs on another port; in production the UI is same-origin
# and these headers are simply unused.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=(
        r"http://(localhost|127\.0\.0\.1"
        r"|10\.\d+\.\d+\.\d+"
        r"|192\.168\.\d+\.\d+"
        r"|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)(:\d+)?"
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# The LILAK elog handshake and data requests; see app/elog.py.
app.include_router(elog.router)
# The file pickers: ~/.ssh for the key, and each DAQ host over ssh (app/files_picker.py).
from . import files_picker  # noqa: E402
app.include_router(files_picker.keys)
app.include_router(files_picker.remote_files)


def _watcher(source_id: str | None):
    """The watch for `source_id`, or the active one. 404 rather than a 500 when
    a browser holds a tab for a source somebody else has since removed."""
    try:
        return watchers.get(source_id)
    except KeyError:
        raise HTTPException(status_code=404,
                            detail=f"no source '{source_id}'") from None


@app.get("/api/health", tags=["meta"])
async def health() -> dict:
    """Whether the WATCHES are healthy, which is not whether any DAQ is running.

    `ok` is about this service's links to its machines. A quiet CoMPASS with a
    working link is `ok: true`, `system_state: "idle"` — the portal must not
    paint the tile red because nobody is taking data at lunchtime. A source that
    is deliberately disconnected is not a fault either.
    """
    per_source = []
    for w in watchers.all():
        view = w.snapshot()
        link = view["link"]
        per_source.append({
            "id": w.source_id, "title": link["title"],
            "link": link["state"], "enabled": link["enabled"],
            "target": link["target"], "remote_hostname": link["remote_hostname"],
            "age_seconds": link["age_seconds"],
            "compass_running": view["compass_running"],
            "system_state": view["system_state"],
            "live_run": (view.get("live_run") or {}).get("run_number"),
            "runs_known": view["runs_known"],
            "clock_skew_hours": (view.get("clock_skew") or {}).get("hours"),
            "error": link["error"],
        })
    broken = [s for s in per_source if s["link"] == "offline"]
    return {
        "ok": not broken,
        "active": source.active_id(),
        "sources": per_source,
        "unreachable": [s["id"] for s in broken],
    }


@app.get("/api/live", tags=["meta"], summary="Compact numbers for the portal's live mode")
async def live() -> dict:
    """The run going, how long it has been going, and what it is writing.

    The run NUMBER alone was the whole tile once, and during a run it never
    changes -- so a card watching a perfectly healthy DAQ sat on "593" for an
    hour and read as broken. What moves during a run is the elapsed time, the
    size and the rate, so those are what the tile carries; the number is the
    label on them.

    Answers from the snapshot the poll thread already holds. Nothing here goes
    near the DAQ host -- the wall polls this every few seconds per open card.
    """
    every = watchers.all()
    many = len(every) > 1
    items: list[dict] = []
    notes: list[str] = []

    for w in every:
        view = w.snapshot()
        link = view["link"]
        name = link.get("title") or w.source_id
        prefix = f"{name} · " if many else ""
        # The OPEN run, not just the writing one: a low-rate DAQ pauses between
        # flushes and the tile used to fall back to "last run" mid-run.
        run = view.get("current_run") or view.get("live_run") or view.get("latest_run") or {}
        number = run.get("run_number")
        writing = bool(view.get("live_run"))
        state = "running" if (view.get("current_run") or view.get("live_run")) else view.get("system_state")

        # A reading that has stopped arriving must say so rather than showing
        # its last value as if it were now -- the failure this tile is most
        # likely to be looked at during.
        if not link.get("fresh"):
            age = link.get("age_seconds")
            notes.append(f"{name}: {_ago(age)}" if many else _ago(age))

        if state == "running":
            # `elapsed_s` rather than `duration_seconds`: a run in progress has
            # no start time until CoMPASS writes its info file at the stop, and
            # a blank elapsed on a running tile is the thing that made this card
            # look dead in the first place. Marked "~" because it is estimated
            # from when the run directory appeared.
            exact = run.get("duration_seconds")
            elapsed = exact if exact is not None else run.get("elapsed_s")
            # "~" on the figure itself: the tile has one line for the number
            # and repeating it in the second line to carry a tilde would waste
            # the only other line this tile has.
            clock = _clock(elapsed)
            if exact is None and elapsed is not None:
                clock = "~" + clock
            items.append({"label": f"{prefix}run", "value": str(number or "—"), "unit": "",
                          "state": "running", "sub": _experiment(run),
                          "title": f"{run.get('run_id', '')} · {run.get('daq_dir', '')}"})
            quiet = (run.get("activity") or {}).get("seconds_since_update")
            # A quiet spell is measured in whatever unit makes it readable: a
            # low-rate run here flushes every thirteen minutes, and "no writes
            # 786 s" is a number to decode rather than a fact to read.
            gap = ("" if quiet is None else
                   f"no writes {int(quiet)} s" if quiet < 120 else
                   f"no writes {int(quiet // 60)} min")
            items.append({"label": f"{prefix}run time", "value": clock, "unit": "",
                          "state": "running",
                          "sub": ("" if exact is not None else "from folder time") if writing
                                 else (gap or "waiting")})
            if not many:
                size = run.get("total_size_bytes") or 0
                items.append({"label": "written", "value": _mb(size), "unit": "MB",
                              "state": "running"})
                rates = w.rate_history()
                if rates:
                    items.append({"label": "rate", "value": f"{rates[-1] / 1e6:.2f}",
                                  "unit": "MB/s", "state": "running",
                                  "spark": [round(r, 1) for r in rates],
                                  "spark_window": "2 min"})
        else:
            # Not running: the last run is the useful number, and whether
            # CoMPASS is even up is the useful second line.
            up = view.get("compass_running")
            tone = ("idle" if state == "idle" else
                    "off" if state == "off" else "down")
            items.append({"label": f"{prefix}last run", "value": str(number or "—"),
                          "unit": "",
                          "state": tone,
                          # "not connected" first: a disconnected source is
                          # still holding its last snapshot, so `up` there means
                          # "CoMPASS was up when we last looked", which read as
                          # a live fact on the tile.
                          "sub": ("not connected" if state == "off"
                                  else "CoMPASS up" if up else "CoMPASS down")})
            # How long it ran is the next thing anyone asks after which run it
            # was, so it follows the number rather than leading it.
            ran_for = run.get("duration_seconds")
            if ran_for is not None:
                items.append({"label": f"{prefix}run time", "value": _clock(ran_for),
                              "unit": "", "state": tone, "sub": "last run"})

    if not items:
        items = [{"label": "compass", "value": "—", "unit": "", "state": "off"}]
    answer: dict = {"ok": True, "items": items[:6]}
    if notes:
        answer["note"] = " · ".join(notes)
    return answer


def _clock(seconds) -> str:
    """A run length the way a shifter reads one: 5:01, or 1:04:38 past an hour.

    Not "3 min": the compass_remote panel beside this one already writes run
    lengths this way, and two clocks on one wall disagreeing about their own
    format is a small thing that costs a second every time.
    """
    if seconds is None:
        return "—"
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _experiment(run: dict) -> str:
    """The experiment directory's name — which of the watched trees this run is
    in, which the run number alone does not say."""
    daq = str(run.get("daq_dir") or "")
    if not daq:
        return ""
    parts = daq.rstrip("/").removesuffix("/DAQ").split("/")
    return parts[-1] if parts else ""


def _elapsed(seconds) -> str:
    if seconds is None:
        return ""
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{seconds // 60} min"
    return f"{seconds / 3600:.1f} h"


def _ago(seconds) -> str:
    return "no contact" if seconds is None else f"{_elapsed(seconds)} ago"


def _mb(size_bytes) -> str:
    megabytes = (size_bytes or 0) / 1e6
    if megabytes >= 1000:
        return f"{megabytes / 1000:,.2f} G"
    return f"{megabytes:,.1f}"


@app.get("/api/status", tags=["run"],
         summary="One machine's view: the run going now, the boards, the link's age")
async def status(src: str | None = Query(None, alias="source")) -> dict:
    return _watcher(src).snapshot()


@app.get("/api/upstream", tags=["meta"],
         summary="The link to one DAQ host: state, age, and recent up/down events")
async def upstream(src: str | None = Query(None, alias="source")) -> dict:
    return _watcher(src).link()


@app.get("/api/runs", tags=["run"], summary="Every run seen on one machine, newest first")
async def runs(limit: int = DEFAULT_RUN_LIMIT,
               src: str | None = Query(None, alias="source")) -> dict:
    w = _watcher(src)
    view = w.snapshot()
    return {
        "source": w.source_id,
        "runs": w.runs(max(1, min(limit, HISTORY_LIMIT))),
        "runs_known": view["runs_known"],
        "link": view["link"],
    }


@app.get("/api/runs/{run_number}", tags=["run"], summary="One run by number")
async def one_run(run_number: int, daq_dir: str | None = None,
                  src: str | None = Query(None, alias="source")) -> dict:
    w = _watcher(src)
    found = w.run(run_number, daq_dir)
    return {"source": w.source_id, "run": found,
            "found": found is not None, "link": w.link()}


@app.get("/api/export", tags=["meta"],
         summary="The headline numbers, flat, for anything that does not want the whole view")
async def export(src: str | None = Query(None, alias="source")) -> dict:
    """Kept in the shape the DAQ-host service used to publish, so anything
    already reading that can be pointed here by changing a host and will find
    extra keys rather than missing ones."""
    w = _watcher(src)
    view = w.snapshot()
    link = view["link"]
    run = w.current_run() or {}
    return {
        "generated_at": view["now"],
        "system": "compass",
        "source": w.source_id,
        "state": view["system_state"],
        "app_running": view["compass_running"],
        "run_active": view["run_active"],
        "run_number": run.get("run_number"),
        "run_state": run.get("state"),
        "run_started_at": run.get("started_at"),
        "run_stopped_at": run.get("stopped_at"),
        "run_size_bytes": run.get("total_size_bytes"),
        "boards": [
            {k: board.get(k) for k in
             ("label", "model", "serial_number", "ip_address", "connected", "active")}
            for board in view.get("boards") or []
        ],
        # Not in the DAQ-host version, because there it was always "now".
        "source_link": {"state": link["state"], "age_seconds": link["age_seconds"],
                        "fetched_at": link["fetched_at"], "host": link["host"],
                        "target": link["target"]},
    }


@app.websocket("/ws/status")
async def status_socket(socket: WebSocket) -> None:
    """Push every machine's view at once.

    All of them, not just the one on screen, because the tabs carry each
    machine's state — the whole point of watching several is noticing that the
    one you are NOT looking at has stopped.

    Nothing is read from the browser: there is nothing it could ask this
    service to do.
    """
    await socket.accept()
    try:
        while True:
            await socket.send_json({
                "active": source.active_id(),
                "sources": [w.snapshot() for w in watchers.all()],
            })
            await asyncio.sleep(BROADCAST_INTERVAL)
    except (WebSocketDisconnect, RuntimeError):
        return
    except Exception:
        log.exception("status socket failed")
        with contextlib.suppress(Exception):
            await socket.close()


# ── The machines being watched ───────────────────────────────────────────────

@app.get("/api/sources", tags=["source"], summary="Every machine being watched")
async def get_sources() -> dict:
    return {
        "active": source.active_id(),
        "sources": [{**src.as_dict(), "link": watchers.get(src.id).link()}
                    for src in source.all_sources()],
    }


@app.post("/api/sources", tags=["source"], status_code=201,
          summary="Watch another machine")
async def add_source(body: dict = Body(...)) -> dict:
    try:
        added = source.add(body)
    except source.SourceError as err:
        raise HTTPException(status_code=400, detail=str(err)) from None
    watchers.sync()
    return {"ok": True, "source": added.as_dict()}


@app.put("/api/sources/{source_id}", tags=["source"],
         summary="Change one machine's settings, or disconnect it")
async def put_source(source_id: str, body: dict = Body(...)) -> dict:
    """The watch picks the change up on its next tick, which `resettle()`
    brings forward to now. This writes this service's own settings — never the
    DAQ's."""
    try:
        saved = source.save(source_id, body)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no source '{source_id}'") from None
    except source.SourceError as err:
        raise HTTPException(status_code=400, detail=str(err)) from None
    watchers.resettle(source_id)
    return {"ok": True, "source": saved.as_dict()}


@app.delete("/api/sources/{source_id}", tags=["source"],
            summary="Stop watching a machine, and forget its run history")
async def delete_source(source_id: str) -> dict:
    try:
        directory = source.remove(source_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no source '{source_id}'") from None
    except source.SourceError as err:
        raise HTTPException(status_code=400, detail=str(err)) from None

    # Stop the watch and wait for its thread before touching its files: the
    # history is deleted rather than orphaned, and rows nobody can explain the
    # origin of are worse than no rows.
    await run_in_threadpool(watchers.sync)
    await run_in_threadpool(shutil.rmtree, directory, True)
    return {"ok": True}


@app.post("/api/sources/{source_id}/activate", tags=["source"],
          summary="Which machine the panel opens on")
async def activate_source(source_id: str) -> dict:
    try:
        source.set_active(source_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no source '{source_id}'") from None
    return {"ok": True, "active": source.active_id()}


@app.post("/api/sources/test", tags=["source"],
          summary="Try settings without saving them")
async def test_source(body: dict = Body(...)) -> dict:
    """What the Test button calls.

    Answers the three questions in order and stops at the first that fails,
    because the later ones cannot mean anything until the earlier ones hold:
    can we log in, is there a python3 to run the collector, and are the
    directories actually readable with runs in them.
    """
    try:
        candidate = source.validate(body)
    except source.SourceError as err:
        return {"ok": False, "stage": "settings", "error": str(err)}

    try:
        found = await run_in_threadpool(remote.discover, candidate, None, FETCH_TIMEOUT)
    except remote.RemoteError as err:
        return {"ok": False, "stage": "ssh", **err.as_dict()}

    result = {
        "ok": True, "stage": "ssh",
        "hostname": found.get("hostname"), "home": found.get("home"),
        "latency_ms": found.get("latency_ms"),
        "candidates": found.get("candidates") or [],
        "global_settings_guesses": found.get("global_settings_guesses") or [],
    }

    if not candidate.daq_dirs:
        result["stage"] = "no_dirs"
        result["note"] = ("The machine answers. Now pick at least one DAQ "
                          "directory below — they are not guessed on purpose.")
        return result

    probe = source.validate({**candidate.as_dict(), "run_limit": 3})
    try:
        payload = await run_in_threadpool(remote.collect, probe, FETCH_TIMEOUT, {}, 3)
    except remote.RemoteError as err:
        return {**result, "ok": False, "stage": "collect", **err.as_dict()}

    runs_seen = payload.get("runs") or []
    newest = runs_seen[0] if runs_seen else None
    result.update({
        "stage": "collect",
        "tz_name": payload.get("tz_name"),
        "tz_offset_seconds": payload.get("tz_offset_seconds"),
        "python": payload.get("python"),
        "runs_total": payload.get("runs_total"),
        "runs_returned": payload.get("runs_returned"),
        "processes_running": sum(1 for proc in payload.get("processes") or []
                                 if proc.get("running")),
        "processes_total": len(payload.get("processes") or []),
        "boards": len(payload.get("boards") or []),
        "newest_run": newest and {"run_number": newest.get("run_number"),
                                  "started_at": newest.get("started_at"),
                                  "size_bytes": newest.get("total_size_bytes")},
        "errors": payload.get("errors") or [],
    })
    return result


@app.post("/api/sources/discover", tags=["source"],
          summary="List DAQ directories on a machine, newest activity first")
async def discover_source(body: dict = Body(default={})) -> dict:
    """Auto-discovery is a HELP, never the answer. One real host carries three
    unrelated sets of CoMPASS data at three different depths, so a service that
    picked for you would sooner or later show somebody else's experiment and
    look perfectly healthy doing it."""
    try:
        candidate = source.validate(body or {})
    except source.SourceError as err:
        raise HTTPException(status_code=400, detail=str(err)) from None
    roots = body.get("roots") if isinstance(body, dict) else None
    try:
        found = await run_in_threadpool(remote.discover, candidate, roots, FETCH_TIMEOUT)
    except remote.RemoteError as err:
        raise HTTPException(status_code=502, detail=err.as_dict()) from None
    return found


# ── Remote control (merged from compass_remote, 2026-12-07) ───────────────────
# The active source only. Every route is control-only (access.needs_control:
# /api/control/*), and every command goes through app/control.py's gate.

from . import audit, compass_http, control  # noqa: E402


async def _actor(request: Request) -> tuple[str, str, str]:
    """(who, via, from-address) for the audit line."""
    me = await run_in_threadpool(access.who, request)
    who = me.get("name") or ("local" if me.get("standalone") else "unknown")
    via = "standalone" if me.get("standalone") else "portal"
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return who, via, forwarded or (request.client.host if request.client else "")


@app.post("/api/control/probe", tags=["control"], summary="Test the remote-control port now (safe)")
async def control_probe() -> dict:
    src = control.active()
    return await run_in_threadpool(watchers.get(src.id).probe_now, src)


@app.post("/api/control/arm", tags=["control"], summary="Arm or disarm remote control of the active source")
async def control_arm(request: Request, body: dict = Body(...)) -> dict:
    who, via, addr = await _actor(request)
    return await run_in_threadpool(control.arm, who, via, addr, bool(body.get("armed")))


@app.post("/api/control/start", tags=["control"], summary="START, after setting parameters if given")
async def control_start(request: Request, body: dict = Body(default={})) -> dict:
    """body: {"params": {"runId", "autoIncrementRunId", "timedRunEnabled", "timedRunDuration" (s), "loadConfigFile"}}"""
    params = body.get("params") or {}
    if not isinstance(params, dict):
        raise HTTPException(422, "params must be an object")
    who, via, addr = await _actor(request)
    return await run_in_threadpool(control.start, who, via, addr, params)


@app.post("/api/control/stop", tags=["control"], summary="STOP the run named (expect_run), or force")
async def control_stop(request: Request, body: dict = Body(default={})) -> dict:
    expect = body.get("expect_run")
    if expect is not None:
        try:
            expect = int(expect)
        except (TypeError, ValueError):
            raise HTTPException(422, "expect_run must be a run number") from None
    who, via, addr = await _actor(request)
    return await run_in_threadpool(control.stop, who, via, addr, expect, bool(body.get("force")))


@app.post("/api/control/parameters", tags=["control"], summary="Set run parameters while idle")
async def control_parameters(request: Request, body: dict = Body(...)) -> dict:
    params = body.get("params") or {}
    if not isinstance(params, dict):
        raise HTTPException(422, "params must be an object")
    who, via, addr = await _actor(request)
    return await run_in_threadpool(control.set_parameters, who, via, addr, params)


@app.post("/api/control/load", tags=["control"], summary="loadConfigFile: CoMPASS loads a configuration file (idle)")
async def control_load(request: Request, body: dict = Body(...)) -> dict:
    who, via, addr = await _actor(request)
    return await run_in_threadpool(control.load_config, who, via, addr, str(body.get("name") or ""))


@app.get("/api/control/configs", tags=["control"], summary="Configuration files CoMPASS could load (over ssh)")
async def control_configs() -> dict:
    src = control.active()
    try:
        return await run_in_threadpool(remote.list_configs, src, FETCH_TIMEOUT)
    except remote.RemoteError as err:
        raise HTTPException(502, err.as_dict()) from None


def _settings_paths(src: source.Source) -> list[str]:
    """The live settings.xml files: the project file beside each DAQ directory, and the global one."""
    import posixpath
    out = [posixpath.join(posixpath.dirname(d.rstrip("/")), ".compass", "settings.xml") for d in src.daq_dirs]
    if src.global_settings and src.global_settings not in out:
        out.append(src.global_settings)
    return out


def _projects(src: source.Source) -> list[str]:
    import posixpath
    out = [posixpath.dirname(d.rstrip("/")) for d in src.daq_dirs]
    if src.global_settings:
        out.append(posixpath.dirname(posixpath.dirname(src.global_settings)))
    return out


def _editable_path(src: source.Source, path: str) -> bool:
    """What the editor may open: a live settings.xml, an .xml in a project folder or its
    config/, or in ~/Compass/config. Nothing else on the DAQ host is readable here."""
    import posixpath
    if not path.startswith("/") or ".." in path.split("/") or not path.lower().endswith(".xml"):
        return False
    if path in _settings_paths(src):
        return True
    parent = posixpath.dirname(path)
    if any(parent in (p, posixpath.join(p, "config")) for p in _projects(src)):
        return True
    parts = parent.split("/")
    return len(parts) >= 4 and parts[-2:] == ["Compass", "config"]


def _enums() -> dict:
    import json as _json
    from pathlib import Path as _Path
    try:
        return _json.loads((_Path(__file__).parent / "compass_enums.json").read_text())
    except (OSError, ValueError):
        return {}


@app.get("/api/control/config/model", tags=["control"], summary="A settings.xml as an editable model")
async def control_config_model(path: str = Query(...)) -> dict:
    src = control.active()
    if not _editable_path(src, path):
        raise HTTPException(422, "not a settings/configuration file of this source")
    try:
        model = await run_in_threadpool(remote.read_config, src, path, FETCH_TIMEOUT)
    except remote.RemoteError as err:
        raise HTTPException(502, err.as_dict()) from None
    if not model.get("ok"):
        raise HTTPException(502, model.get("error") or "could not read the file")
    return {**model, "enums": _enums(), "sources": _settings_paths(src)}


@app.post("/api/control/config/write", tags=["control"], summary="Write a NEW configuration file (never the live settings.xml)")
async def control_config_write(request: Request, body: dict = Body(...)) -> dict:
    """body: {"source": "<settings.xml>", "name": "lowThr.xml", "dest": "project"|"home",
              "changes": {...}, "expected_sha256": "...", "overwrite": false, "dry_run": false}"""
    import posixpath
    src = control.active()
    source_path = str(body.get("source") or "")
    if not _editable_path(src, source_path):
        raise HTTPException(422, "source is not a settings/configuration file of this source")
    name = str(body.get("name") or "").strip()
    try:
        compass_http.normalise("loadConfigFile", name)
    except compass_http.ParameterError as err:
        raise HTTPException(422, str(err)) from None
    changes = body.get("changes") or {}
    if not isinstance(changes, dict):
        raise HTTPException(422, "changes must be an object")
    parent = posixpath.dirname(source_path)
    project = posixpath.dirname(parent) if posixpath.basename(parent) in (".compass", "config") else parent
    if posixpath.basename(parent) == "config" and posixpath.basename(project) == "Compass":
        project = None                       # a ~/Compass/config source: no project of its own
    if project is None and body.get("dest") != "home":
        raise HTTPException(422, "a file from ~/Compass/config can only be saved back there (dest: home)")
    dest_dir = posixpath.join(project, "config") if body.get("dest") != "home" else "~/Compass/config"
    spec = {"source": source_path, "dest_dir": dest_dir, "dest_name": name,
            "expected_sha256": body.get("expected_sha256") or "", "overwrite": bool(body.get("overwrite")),
            "dry_run": bool(body.get("dry_run")), "changes": changes, "copy": not changes}
    n = sum(len(v.get("params") or {}) + sum(len(c) for c in (v.get("channels") or {}).values())
            for v in changes.values() if isinstance(v, dict))
    who, via, addr = await _actor(request)
    try:
        if spec["dry_run"]:
            result = await run_in_threadpool(remote.write_config, src, spec, FETCH_TIMEOUT)
        else:
            # A real write goes through the same door as a command: armed, one at a time.
            result = await run_in_threadpool(
                control.guarded_write, src, who, via, addr, {"name": name, "dest": dest_dir},
                lambda: remote.write_config(src, spec, FETCH_TIMEOUT))
    except remote.RemoteError as err:
        if not spec["dry_run"]:
            audit.record(src.id, action="config_write", who=who, via=via, address=addr,
                         params={"name": name, "dest": dest_dir, "changes": n},
                         outcome="error", note=err.message[:200])
        raise HTTPException(502, err.as_dict()) from None
    if not spec["dry_run"]:
        audit.record(src.id, action="config_write", who=who, via=via, address=addr,
                     params={"name": name, "dest": dest_dir, "changes": n},
                     outcome="sent-ok" if result.get("ok") else "refused",
                     note=(result.get("dest") if result.get("ok") else result.get("error") or "")[:200])
    if not result.get("ok"):
        raise HTTPException(409 if result.get("exists") or result.get("stale") else 422, result)
    return result


@app.get("/api/audit", tags=["control"], summary="Commands sent to the active source, newest first")
async def control_audit(limit: int = 100) -> dict:
    return {"source": source.active_id(), "entries": audit.recent(source.active_id(), max(1, min(limit, 1000)))}


class UiFiles(StaticFiles):
    """Serve the built UI, revalidating the entry point on every load.

    Vite fingerprints the asset filenames, so those can be cached hard. The HTML
    that points at them must not be, or a browser keeps running the previous
    build after a redeploy and calls endpoints that no longer exist.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if path.endswith(".html") or path in ("", "."):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif response.status_code == 200 and "/assets/" in scope.get("path", ""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


if STATIC_DIR.is_dir():
    # Mounted last so it never shadows /api or /ws.
    app.mount("/", UiFiles(directory=STATIC_DIR, html=True), name="ui")
else:
    log.warning("Frontend build not found at %s - run `npm run build` in frontend/", STATIC_DIR)

    @app.get("/", tags=["meta"])
    async def missing_ui() -> dict:
        return {
            "ok": False,
            "error": "Frontend is not built.",
            "hint": "cd frontend && npm install && npm run build",
            "api_docs": "/docs",
        }
