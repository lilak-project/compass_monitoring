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
assert len(lines) >= 14 and all(l["who"] == "tester" for l in lines), lines[:2]
print("ok", len(lines), "audit lines")
