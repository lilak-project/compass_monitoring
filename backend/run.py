#!/usr/bin/env python3
"""Start the COMPASS DAQ monitoring service.

    python run.py                     # listen on the LAN, port 8018
    python run.py --port 8019
    python run.py --host 127.0.0.1    # this machine only
    python run.py --reload            # development

It reads whichever machine is configured in the Source tab, over ssh, and
nothing else. It has no path into the acquisition and cannot start, stop or
configure a run.
"""

from __future__ import annotations

import argparse
import errno
import sys

import uvicorn

from app import remote, source
from app.config import FETCH_TIMEOUT, STATIC_DIR
from app.net import browser_url, lan_addresses


def probe(src) -> str | None:
    """One look at the DAQ host before binding, so the start-up message can say
    whether there is anything to watch.

    A failure here is NOT fatal. The machine being off is the ordinary case this
    service is built to survive, and refusing to start would mean the panel
    showing the last known state is the first thing to disappear exactly when
    somebody wants it.
    """
    try:
        payload = remote.collect(src, timeout=min(FETCH_TIMEOUT, 10.0),
                                 known={}, deep_newest=1)
    except remote.RemoteError as err:
        return f"{err.message}{'  ' + err.hint if err.hint else ''}"
    running = sum(1 for proc in payload.get("processes") or [] if proc.get("running"))
    total = len(payload.get("processes") or [])
    newest = payload.get("latest_run_number")
    print(f"Source {src.id}: {src.describe()} ({payload.get('hostname')}) — "
          f"CoMPASS {running}/{total} up, {payload.get('runs_total', 0)} runs"
          + (f", newest {newest}" if newest is not None else ""), flush=True)
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="COMPASS DAQ monitoring")
    parser.add_argument("--host", default="0.0.0.0",
                        help="0.0.0.0 lets other PCs on the LAN connect")
    parser.add_argument("--port", type=int, default=8018)
    parser.add_argument("--reload", action="store_true", help="restart on code changes")
    args = parser.parse_args()

    primary = browser_url(args.host, args.port)
    print(f"UI:        {primary}", flush=True)
    print(f"API docs:  {primary}/docs", flush=True)

    # A panel that is blank because the DAQ host is unreachable must not look
    # like one that is simply quiet, and the difference has to be visible at
    # start-up, not only in the browser.
    for src in source.all_sources():
        if not src.enabled:
            print(f"Source {src.id}: disconnected ({src.describe()})", flush=True)
            continue
        if not src.daq_dirs:
            print(f"note: source '{src.id}' has no DAQ directories — pick one at "
                  f"{primary} → Sources, or it will show nothing.", flush=True)
        failure = probe(src)
        if failure:
            print(f"warning: source '{src.id}': {failure}", file=sys.stderr, flush=True)
            print("         Its cached view will be served until it answers. "
                  f"Settings are at {primary} → Sources.", file=sys.stderr, flush=True)

    if args.host in ("127.0.0.1", "localhost"):
        print("Bound to loopback only - other machines cannot reach this.", flush=True)
    else:
        others = [ip for ip in lan_addresses() if f"http://{ip}:{args.port}" != primary]
        if others:
            print("Also reachable at:", flush=True)
            for ip in others:
                print(f"  http://{ip}:{args.port}", flush=True)

    if not STATIC_DIR.is_dir():
        print(f"note: no frontend build at {STATIC_DIR}; run `npm run build` in frontend/",
              flush=True)

    try:
        uvicorn.run("app.main:app", host=args.host, port=args.port,
                    reload=args.reload, log_level="info")
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(f"Port {args.port} is already in use. Either the server is already "
                  f"running, or retry with --port {args.port + 1}.", file=sys.stderr)
            return 1
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
