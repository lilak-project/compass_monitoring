"""Find candidate DAQ directories on the DAQ host. Shipped like collect.py.

Auto-discovery is a HELP, never the answer. `tops` carries three unrelated
sets of CoMPASS data -- `Cryostar/4digi/DAQ`, `ko2520/csi_*/DAQ` and
`Compass/data/*/DAQ` -- at three different depths, so a service that picked
for you would sooner or later show somebody else's experiment and look
perfectly healthy doing it. This lists what is there, with enough detail to
choose (how many runs, the newest one, when it last changed), and the choosing
happens in the UI.
"""

import glob
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

RUN_DIR_RE = re.compile(r"run_(\d+)$")


def describe(daq_dir):
    runs = []
    try:
        for name in os.listdir(daq_dir):
            m = RUN_DIR_RE.match(name)
            if m and os.path.isdir(os.path.join(daq_dir, name)):
                runs.append(int(m.group(1)))
    except OSError as err:
        return {"path": daq_dir, "readable": False, "error": str(err)}

    newest_ts = 0.0
    if runs:
        newest_dir = os.path.join(daq_dir, "run_%d" % max(runs))
        for path in glob.glob(os.path.join(newest_dir, "**", "*.root"), recursive=True):
            try:
                newest_ts = max(newest_ts, os.stat(path).st_mtime)
            except OSError:
                pass
        if not newest_ts:
            try:
                newest_ts = os.stat(newest_dir).st_mtime
            except OSError:
                pass

    settings = os.path.join(os.path.dirname(daq_dir), ".compass", "settings.xml")
    return {
        "path": daq_dir,
        "readable": True,
        "run_count": len(runs),
        "latest_run": max(runs) if runs else None,
        "last_activity": (datetime.fromtimestamp(newest_ts, tz=timezone.utc).isoformat()
                          if newest_ts else None),
        "age_seconds": (time.time() - newest_ts) if newest_ts else None,
        "settings_file": settings if os.path.isfile(settings) else None,
        # The experiment name is the directory holding DAQ/, which is what
        # people actually call these.
        "label": os.path.basename(os.path.dirname(daq_dir)) or daq_dir,
    }


def main():
    cfg = CONFIG                                    # noqa: F821 - injected above
    roots = cfg.get("roots") or [os.path.expanduser("~")]
    max_depth = int(cfg.get("max_depth") or 3)

    found = []
    seen = set()
    for root in roots:
        root = os.path.expanduser(root).rstrip("/")
        for depth in range(0, max_depth + 1):
            pattern = root + "/*" * depth + "/DAQ"
            for hit in sorted(glob.glob(pattern)):
                real = os.path.realpath(hit)
                if real in seen or not os.path.isdir(hit):
                    continue
                seen.add(real)
                found.append(describe(hit))

    # Most recently active first: on a host with a dozen of these, the one
    # somebody is using right now is the one they are looking for.
    found.sort(key=lambda d: (d.get("age_seconds") is None,
                              d.get("age_seconds") or 0))

    sys.stdout.write(json.dumps({
        "ok": True,
        "hostname": os.uname().nodename,
        "home": os.path.expanduser("~"),
        "roots": roots,
        "candidates": found,
        "global_settings_guesses": [
            p for p in (glob.glob(os.path.expanduser("~/.compass/settings.xml"))
                        + glob.glob(os.path.expanduser("~/*/.compass/settings.xml")))
        ][:10],
    }))


main()
