"""Where this service keeps its state, and the few numbers that are not settings.

Unlike its siblings this service reads no hardware and no filesystem of its own.
The CoMPASS DAQ runs on another machine; a collector script is shipped there over
ssh on every poll and prints JSON back. Nothing is installed on that machine.

**Which** machine is deliberately NOT here. It lives in `app/source.py`, backed by
a JSON file the web UI writes, because the point of the service is that pointing
it at a different CoMPASS is a settings change rather than a deployment. What
stays here is what an operator has no reason to touch.
"""

from __future__ import annotations

import os
from pathlib import Path

#: backend/
BACKEND_ROOT = Path(__file__).resolve().parent.parent

#: Where this service's STATE lives -- kept apart from its code so the service is
#: movable as one folder (LILAK SERVICE_CONTRACT §9). Standalone this is
#: ``backend/``; started by the LILAK portal it is the portal's own data dir for
#: this service, handed over as PORTAL_DATA_ROOT + PORTAL_SERVICE.
_portal_root = os.environ.get("PORTAL_DATA_ROOT")
_portal_service = os.environ.get("PORTAL_SERVICE")
STATE_ROOT = (Path(_portal_root) / _portal_service
              if _portal_root and _portal_service else BACKEND_ROOT)

#: The cached snapshot and the accumulated run history.
DATA_DIR = Path(os.environ.get("COMPASS_DATA_DIR", STATE_ROOT / "data")).resolve()

#: Default poll period for a target that has not set its own. Each source
#: carries its own `poll_interval` (see app/source.py); this is only the seed
#: a fresh install starts from.
POLL_INTERVAL = float(os.environ.get("COMPASS_POLL_INTERVAL", "2.0"))

#: How long one collection may take. The first poll against a host reads every
#: run it has and is the slow case; after that the collector re-reads only what
#: changed, so this is generous on purpose and still far short of anything a
#: person would sit and wait through.
FETCH_TIMEOUT = float(os.environ.get("COMPASS_FETCH_TIMEOUT", "20.0"))

#: How often the view is pushed to open browsers.
BROADCAST_INTERVAL = float(os.environ.get("COMPASS_BROADCAST_INTERVAL", "2.0"))

#: Past this age the view is labelled STALE rather than shown as if it were
#: now. One missed poll is a hiccup on a shared LAN; several in a row is the
#: DAQ host being gone.
#:
#: This is the single most important number in the service. A panel that
#: silently shows a two-hour-old "running" is worse than one that shows
#: nothing, because nothing at least looks broken.
STALE_AFTER = float(os.environ.get("COMPASS_STALE_AFTER", "8.0"))

#: Past this age the view is OFFLINE: still drawn, because the last known state
#: of a DAQ is worth reading, but no longer offered as an answer about now.
OFFLINE_AFTER = float(os.environ.get("COMPASS_OFFLINE_AFTER", "60.0"))

#: Runs kept in the local history. More than any one poll returns, because the
#: point of keeping a catalogue here is that it outlives the DAQ host's reboots
#: and this service's own restarts.
HISTORY_LIMIT = int(os.environ.get("COMPASS_HISTORY_LIMIT", "2000"))

#: Runs returned by /api/runs when the caller does not say.
DEFAULT_RUN_LIMIT = 200

#: Built frontend (``frontend/dist``). Served at / when present.
STATIC_DIR = Path(
    os.environ.get("COMPASS_STATIC_DIR", BACKEND_ROOT.parent / "frontend" / "dist")
).resolve()

# ── Control (merged from compass_remote, 2026-12-07) ────────────────────────
#: CoMPASS's remote-control HTTP server: a command waits this long for its answer,
#: the connection test (GET /compass) this long.
COMMAND_TIMEOUT = float(os.environ.get("COMPASS_COMMAND_TIMEOUT", "6.0"))
PROBE_TIMEOUT = float(os.environ.get("COMPASS_PROBE_TIMEOUT", "3.0"))
#: How often the watch tests the remote-control port, when a source has one.
PROBE_INTERVAL = float(os.environ.get("COMPASS_PROBE_INTERVAL", "30.0"))
#: Seconds between two commands to one machine (CoMPASS starts and stops asynchronously).
COMMAND_COOLDOWN = float(os.environ.get("COMPASS_COOLDOWN", "2.0"))
#: The longest timed run the panel will set (seconds, as on the wire).
MAX_TIMED_RUN_S = int(os.environ.get("COMPASS_MAX_TIMED_RUN_S", "604800"))
#: Recent commands kept in memory per machine for the Audit tab (the file keeps all).
AUDIT_RING = int(os.environ.get("COMPASS_AUDIT_RING", "300"))
#: A remote-control host on loopback is refused unless this is 1 (test doubles only:
#: on loopback it could only reach another service on this machine).
ALLOW_LOOPBACK_CONTROL = os.environ.get("COMPASS_ALLOW_LOOPBACK", "") == "1"
