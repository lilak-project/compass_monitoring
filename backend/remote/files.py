"""List a folder on the DAQ host for the file picker (lilak_daq.files). Shipped like collect.py.

CONFIG = {"op": "realpaths", "paths": [...]}  -> {"ok": true, "paths": [...]}
CONFIG = {"op": "scandir", "path": "..."}     -> {"ok": true, "entries": [{name, path, real, isDirectory, size, mtime}]}
                                                 or {"ok": false, "error": "missing" | "notdir" | "denied", "detail": ...}
Names and sizes only: no file is ever read.
"""

import json
import os
import sys


def realpaths(paths):
    return [os.path.realpath(os.path.expanduser(p)) for p in paths]


def scandir(path):
    out = []
    for name in os.listdir(path):
        full = os.path.join(path, name)
        try:
            st = os.stat(full)                  # follows a link: its target's size/time
        except OSError:
            continue                            # a broken link
        is_dir = os.path.isdir(full)
        out.append({"name": name, "path": full, "real": os.path.realpath(full), "isDirectory": is_dir,
                    "size": 0 if is_dir else st.st_size, "mtime": st.st_mtime})
    return out


def main():
    op = CONFIG.get("op")  # noqa: F821 -- CONFIG is prepended by remote.run_script
    if op == "realpaths":
        answer = {"ok": True, "paths": realpaths(CONFIG.get("paths") or [])}  # noqa: F821
    else:
        path = CONFIG.get("path") or ""  # noqa: F821
        try:
            answer = {"ok": True, "entries": scandir(path)}
        except OSError as err:
            kind = {2: "missing", 20: "notdir", 13: "denied"}.get(err.errno, "other")
            answer = {"ok": False, "error": kind, "detail": str(err)}
    sys.stdout.write(json.dumps(answer))


main()
