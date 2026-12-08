"""Check remote control (app/control.py) end to end against the fake CoMPASS.

    cd backend && python tools/check_control.py

Nothing real is touched: tools/fake_compass.py answers on a loopback port, and the
watch is a stand-in (no ssh) whose view the test sets -- run open or not, link live
or stale. Every refusal must leave an audit line and send nothing.
"""
import os, sys, tempfile, threading, json
os.environ.update(COMPASS_DATA_DIR=tempfile.mkdtemp(), COMPASS_ALLOW_LOOPBACK="1", COMPASS_COOLDOWN="0")
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(here))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(here)), "tools"))
from http.server import HTTPServer
import fake_compass
from fastapi import HTTPException
from app import audit, control, source

server = HTTPServer(("127.0.0.1", 0), fake_compass.H)
threading.Thread(target=server.serve_forever, daemon=True).start()
PORT = server.server_address[1]


class Watch:
    """The watch, without ssh: a view the test sets, the real probe."""
    def __init__(self):
        self.view = {"link": {"state": "live", "age_seconds": 0.5}, "current_run": None, "system_state": "idle"}
        self.ctl = {}
    def probe_now(self, src=None):
        from app import compass_http
        src = src or source.get(None)
        r = compass_http.probe(src.control_base())
        self.ctl = {"state": "up" if r.ok else "down", "ok": r.ok, "endpoint": src.control_base(), "detail": r.detail}
        return self.ctl
    def poll_now(self, wait=6.0):
        return True
    def snapshot(self):
        return {**self.view, "control": self.ctl}
    def resettle(self):
        pass


watch = Watch()
control.watchers = type("W", (), {"get": staticmethod(lambda _id=None: watch)})()


def commands():
    """What reached CoMPASS, the connection test (GET /compass, changes nothing) left out."""
    return [p for _, p in fake_compass.STATE["log"] if p != "/compass"]


def refused(fn, *a, code=None, why=""):
    before = len(audit.recent(source.active_id(), 1000))
    sent = len(commands())
    try:
        fn(*a)
    except HTTPException as err:
        assert code is None or err.status_code == code, (err.status_code, err.detail)
        assert why in json.dumps(err.detail), err.detail
        assert len(commands()) == sent, "a refused command reached CoMPASS"
        after = audit.recent(source.active_id(), 1000)
        assert len(after) == before + 1 and after[0]["outcome"] == "refused", after[:1]
        return
    raise AssertionError(f"{fn.__name__}{a} was not refused")


src = source.add({"host": "fakehost", "control_host": "127.0.0.1", "control_port": PORT, "control_enabled": True,
                  "daq_dirs": ["/data/DAQ"]})
source.set_active(src.id)
assert not source.get(src.id).control_enabled                         # never born armed
who = ("tester", "standalone", "127.0.0.1")

refused(control.start, *who, {}, code=423, why="DISARMED")
control.arm(*who, True)
assert source.get(src.id).control_enabled

# START with parameters: sent in order, parameters first
r = control.start(*who, {"runId": "run_42", "timedRunEnabled": True, "timedRunDuration": 600})
assert r["ok"] and fake_compass.STATE["running"] and fake_compass.STATE["params"]["runId"] == "run_42"
assert commands()[-2].startswith("/compass?runId=run_42") and commands()[-1] == "/compass/START"
watch.view.update(current_run={"run_number": 42}, system_state="running")
refused(control.start, *who, {}, code=409, why="open")                # a run is open
refused(control.stop, *who, 41, code=409, why="run 42")                 # the wrong run
refused(control.stop, *who, None, code=428)                             # say which
refused(control.set_parameters, *who, {"runId": "x"}, code=409)        # idle only
r = control.stop(*who, 42)
assert r["ok"] and not fake_compass.STATE["running"]
watch.view.update(current_run=None, system_state="idle")
refused(control.stop, *who, 42, code=409, why="No run is open")
refused(control.start, *who, {"runId": "../etc"}, code=422)            # a run id with a path
refused(control.load_config, *who, "/abs/path.xml", code=422)
assert control.set_parameters(*who, {"autoIncrementRunId": False})["ok"]

# a stale picture, an unreachable port
watch.view["link"] = {"state": "stale", "age_seconds": 30}
refused(control.start, *who, {}, code=409, why="not fresh")
watch.view["link"] = {"state": "live", "age_seconds": 0.5}
server.shutdown(); server.server_close()
refused(control.start, *who, {}, code=502, why="does not answer")

# settings.xml editor: the write spec carries true/false/null (it once died on them
# with NameError), and a real write goes through the arm door. The scripts run here
# with local python instead of over ssh, on a file in a temp project.
from fastapi.testclient import TestClient
from app import remote
from app.main import app as web
remote.ssh_argv = lambda src, extra=None: [sys.executable, "-"]
proj = tempfile.mkdtemp()
os.makedirs(os.path.join(proj, ".compass")); os.makedirs(os.path.join(proj, "DAQ"))
XSI = 'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xs="http://www.w3.org/2001/XMLSchema"'
def entry(k, t, v):
    return f'<entry><key>{k}</key><value><value xsi:type="xs:{t}">{v}</value></value></entry>'
live = os.path.join(proj, ".compass", "settings.xml")
open(live, "w").write(f"""<?xml version="1.0" encoding="UTF-8"?>
<configuration {XSI}><board><id>b0</id><modelName>V1725</modelName><serialNumber>1</serialNumber><channelCount>2</channelCount>
<parameters>{entry("SRV_PARAM_CH_ENABLED", "boolean", "true")}{entry("SRV_PARAM_CH_THRESHOLD", "double", "100.0")}</parameters>
<channel><index>0</index><values><entry><key>SRV_PARAM_CH_THRESHOLD</key><value xsi:type="xs:double">400.0</value></entry></values></channel>
<channel><index>1</index><values/></channel>
</board>
<parameterDescriptor><id>SRV_PARAM_CH_ENABLED</id><type>BOOLEAN</type><category>Input</category></parameterDescriptor>
<parameterDescriptor><id>SRV_PARAM_CH_THRESHOLD</id><type>DOUBLE</type><category>Trigger</category><minimum>0</minimum><maximum>16383</maximum></parameterDescriptor>
</configuration>""")
source.save(src.id, {**source.get(src.id).as_dict(), "daq_dirs": [os.path.join(proj, "DAQ")]})
assert source.get(src.id).control_enabled, "a daq_dirs change must not disarm"
web_client = TestClient(web)
model = web_client.get("/api/control/config/model", params={"path": live})
assert model.status_code == 200, model.text
body = {"source": live, "name": "edit.xml", "dest": "project", "expected_sha256": model.json()["sha256"],
        "changes": {"b0": {"params": {"SRV_PARAM_CH_ENABLED": False}, "channels": {"0": {"SRV_PARAM_CH_THRESHOLD": None}}}},
        "overwrite": False, "dry_run": True}
r = web_client.post("/api/control/config/write", json=body)
assert r.status_code == 200 and r.json()["dry_run"], r.text
out = os.path.join(proj, "config", "edit.xml")
assert not os.path.exists(out)
control.arm(*who, False)
before = len(audit.recent(src.id, 1000))
r = web_client.post("/api/control/config/write", json={**body, "dry_run": False})
assert r.status_code == 423 and not os.path.exists(out), r.text
assert audit.recent(src.id, 1)[0]["outcome"] == "refused" and len(audit.recent(src.id, 1000)) == before + 1
r = web_client.post("/api/control/config/write", json={**body, "dry_run": True})
assert r.status_code == 200, "a preview needs no arming"
control.arm(*who, True)
r = web_client.post("/api/control/config/write", json={**body, "dry_run": False})
assert r.status_code == 200 and r.json()["ok"] and os.path.exists(out), r.text
written = open(out).read()
assert ">false<" in written and "400.0" not in written and open(live).read().count("400.0") == 1
assert audit.recent(src.id, 1)[0]["action"] == "config_write" and audit.recent(src.id, 1)[0]["outcome"] == "sent-ok"
print("ok   config write: booleans and null, preview unarmed, write armed only")

# where commands go changes -> disarmed; loopback refused without the test switch
source.save(src.id, {**source.get(src.id).as_dict(), "control_port": PORT + 1})
assert not source.get(src.id).control_enabled
os.environ.pop("COMPASS_ALLOW_LOOPBACK")
import importlib, app.config
importlib.reload(app.config)
try:
    source._clean({"host": "fakehost", "control_host": "127.0.0.1", "control_port": 8080})
except source.SourceError:
    pass
else:
    raise AssertionError("loopback control host taken")

lines = audit.recent(src.id, 1000)
assert len(lines) >= 14 and all(l["who"] in ("tester", "local") for l in lines), lines[:2]
print("ok", len(lines), "audit lines")
