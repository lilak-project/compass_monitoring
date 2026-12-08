"""A stand-in for CoMPASS's remote-control server, so the panel can be exercised
end to end without a DAQ. Same paths, same status codes, same welcome line.

    python3 tools/fake_compass.py 8042
    COMPASS_ALLOW_LOOPBACK=1 python3 backend/run.py --port 8019
    # UI -> Sources -> remote-control host 127.0.0.1, port 8042 -> Save -> Control -> arm -> START/STOP
    # (the ssh side is still the real collector: point the source at a machine you may ssh to,
    #  or use backend/tools/check_control.py, which stands in for the watch)

`GET /__state` shows what the fake believes (running, parameters, requests seen).
"""
import sys, time, urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

STATE = {"running": False, "params": {"runId": "run_1", "autoIncrementRunId": "TRUE",
                                       "timedRunEnabled": "FALSE", "timedRunDuration": "600",
                                       "loadConfigFile": ""},
         "log": []}

class H(BaseHTTPRequestHandler):
    def _send(self, code, body=""):
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        STATE["log"].append((time.time(), self.path))
        if u.path == "/compass" and not u.query:
            return self._send(200, "<h3>Welcome to CoMPASS data acquisition remote control</h3>")
        if u.path == "/compass/START":
            if STATE["running"]:
                return self._send(403, "Forbidden")
            STATE["running"] = True
            return self._send(200, "OK")
        if u.path == "/compass/STOP":
            if not STATE["running"]:
                return self._send(403, "Forbidden")
            STATE["running"] = False
            return self._send(200, "OK")
        if u.path == "/compass" and u.query:
            if STATE["running"]:
                return self._send(403, "Forbidden")
            for k, v in urllib.parse.parse_qsl(u.query):
                if k not in STATE["params"]:
                    return self._send(501, "Not Implemented")
                if k == "runId" and v == "taken" and STATE["params"]["autoIncrementRunId"] == "FALSE":
                    return self._send(599, "Cannot Overwrite")
                STATE["params"][k] = v
            return self._send(200, "OK")
        if u.path == "/__state":
            import json
            return self._send(200, json.dumps(STATE))
        return self._send(404, "Not Found")

    def log_message(self, *a):  # quiet
        pass

if __name__ == "__main__":             # importable by backend/tools/check_control.py
    HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
