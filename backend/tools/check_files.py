"""The DAQ-host file picker end to end, with `python3 -` standing in for ssh.

    python tools/check_files.py      (portal venv, from backend/)

remote/files.py is run here exactly as ssh would run it there (CONFIG prepended,
piped to python3), so the script, SshLister and the router are what is checked;
only the ssh hop is not.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
base = Path(tempfile.mkdtemp())
os.environ["COMPASS_DATA_DIR"] = str(base / "data")
for k in ("PORTAL_DATA_ROOT", "PORTAL_SERVICE"):
    os.environ.pop(k, None)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import files_picker, remote, source  # noqa: E402

daq = base / "host" / "Compass" / "DAQ"
(daq / "run_1").mkdir(parents=True)
(daq / "settings.xml").write_text("<x/>")
(daq / ".compass").mkdir()
(daq / ".compass" / "settings.xml").write_text("<x/>")
(daq / ".ssh").mkdir()
outside = base / "elsewhere"
outside.mkdir()
os.symlink(outside, daq / "out")
src = source.Source(host="tops", daq_dirs=[str(daq)])
source.get = lambda sid=None: src if sid == "tops" else (_ for _ in ()).throw(KeyError(sid))


def local_run(s, name, config, timeout):
    done = subprocess.run([sys.executable, "-"], input=remote._script(name, config), capture_output=True, text=True, timeout=timeout)
    import json
    return json.loads(done.stdout)


remote.run_script = local_run
app = FastAPI()
app.include_router(files_picker.remote_files)
c = TestClient(app)
bad = []


def check(what, ok):
    print(("ok   " if ok else "FAIL ") + what)
    if not ok:
        bad.append(what)


real = os.path.realpath
got = c.get("/api/sources/tops/files", params={"path": str(daq)}).json()
check("roots: home and the DAQ directory", got["roots"] == [real(os.path.expanduser("~")), real(daq)])
check("lists the DAQ directory: link out and .ssh left out, .compass shown",
      sorted(e["name"] for e in got["entries"]) == [".compass", "run_1", "settings.xml"])
check("`..` up to / refused", c.get("/api/sources/tops/files", params={"path": str(daq) + "/.." * 12}).status_code == 403)
check("link out refused", c.get("/api/sources/tops/files", params={"path": str(daq / "out")}).status_code == 403)
check("a missing folder is 404", c.get("/api/sources/tops/files", params={"path": str(daq / "nope")}).status_code == 404)
check("a file is not a folder", c.get("/api/sources/tops/files", params={"path": str(daq / "settings.xml")}).status_code == 400)
check("unknown machine is 404", c.get("/api/sources/nope/files").status_code == 404)
hits = c.get("/api/sources/tops/files", params={"path": str(daq), "q": "settings"}).json()["entries"]
check("name search over ssh (into .compass too)", sorted(e["path"] for e in hits) == sorted([real(daq / "settings.xml"), real(daq / ".compass" / "settings.xml")]))
print("compass files check ok" if not bad else f"compass files check: {len(bad)} failed")
sys.exit(1 if bad else 0)
