"""The CoMPASS remote-control protocol, exactly as CoMPASS speaks it.

Recovered from CAEN's own demo (`CoMPASS-vX/demo/remoteControlClient.cpp`) and
the symbol table of `CoMPASSPlot`, which hosts the server
(`HttpClientConnection::clientCtrl_{Start,Stop,SetParameters}`). There is
nothing else: three commands, five parameters, one connection test, and a
status code for an answer.

    GET /compass                       connection test   -> 200 + a welcome line
    GET /compass/START                 start acquisition -> 200
    GET /compass/STOP                  stop acquisition  -> 200
    GET /compass?k=v&k=v               set parameters    -> 200

    parameters: runId, autoIncrementRunId (TRUE|FALSE), timedRunEnabled
                (TRUE|FALSE), timedRunDuration (seconds), loadConfigFile (name)

    codes:  200 OK · 403 Forbidden (state does not allow it) · 404 · 500 ·
            501 Not Implemented (unknown parameter) · 599 Cannot Overwrite
            (the run id already exists and auto-increment is off)

The server is plain HTTP with no authentication of any kind; whoever can reach
the port can command the DAQ. That is CoMPASS's design, and it is why the
gatekeeping in this service (app/control.py) is as heavy as it is.

Everything is a GET, which means a browser prefetch or a pasted link could
start a run. This module is therefore the ONLY place such a URL is formed, it
is never returned to a browser, and every value in it is validated here again
even though targets.py and control.py already did.
"""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from .config import COMMAND_TIMEOUT, MAX_TIMED_RUN_S, PROBE_TIMEOUT

#: What CoMPASS answers a bare `GET /compass` with, so the probe can tell a
#: CoMPASS from some other web server that happens to sit on the port.
WELCOME_MARK = "CoMPASS data acquisition remote control"

#: The five parameters `CmdSetParameters` understands. Anything else is
#: answered 501 by CoMPASS and refused here before it is sent.
PARAMETERS: dict[str, dict[str, Any]] = {
    "runId":              {"kind": "runid"},
    "autoIncrementRunId": {"kind": "bool"},
    "timedRunEnabled":    {"kind": "bool"},
    "timedRunDuration":   {"kind": "seconds"},
    "loadConfigFile":     {"kind": "filename"},
}

#: What CoMPASS accepts as a run id in its own text field; slashes and spaces
#: would become directory names on the DAQ host.
_RUNID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: A configuration file NAME, resolved by CoMPASS in its own project folder.
#: No path separators: this must not be able to name a file outside it.
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,127}\.(xml|cjf)$", re.IGNORECASE)

CODES: dict[int, str] = {
    200: "OK",
    403: "Forbidden — CoMPASS refused; the acquisition state does not allow it",
    404: "Not found — no remote-control server on that path",
    500: "CoMPASS internal error",
    501: "Not implemented — CoMPASS does not know that parameter",
    599: "Cannot overwrite — that run id already exists and auto-increment is off",
}


class ParameterError(ValueError):
    """A parameter value this module will not send. The message is for a human."""


@dataclass
class Reply:
    ok: bool
    status: int | None           #: HTTP status, None when nothing answered
    latency_ms: float
    detail: str                  #: a sentence
    body: str = ""               #: first line of whatever CoMPASS sent back
    url_path: str = ""           #: what was asked (path + query, no host)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "status": self.status, "latency_ms": round(self.latency_ms, 1),
                "detail": self.detail, "body": self.body, "request": self.url_path}


def normalise(name: str, value: Any) -> str:
    """One parameter, as the string CoMPASS will receive. Raises ParameterError."""
    spec = PARAMETERS.get(name)
    if spec is None:
        raise ParameterError(f"'{name}' is not a CoMPASS remote-control parameter.")
    kind = spec["kind"]
    if kind == "bool":
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return "TRUE"
            if low in ("false", "0", "no", "off"):
                return "FALSE"
            raise ParameterError(f"{name} must be true or false.")
        return "TRUE" if bool(value) else "FALSE"
    if kind == "seconds":
        try:
            seconds = int(float(value))
        except (TypeError, ValueError):
            raise ParameterError(f"{name} must be a number of seconds.") from None
        if not 1 <= seconds <= MAX_TIMED_RUN_S:
            raise ParameterError(f"{name} must be between 1 and {MAX_TIMED_RUN_S} seconds.")
        return str(seconds)
    if kind == "runid":
        text = str(value or "").strip()
        if not _RUNID_RE.match(text):
            raise ParameterError("A run id is 1–64 letters, digits, dots, dashes or "
                                 "underscores, starting with a letter or digit.")
        return text
    if kind == "filename":
        text = str(value or "").strip()
        if not _FILENAME_RE.match(text) or "/" in text or "\\" in text or ".." in text:
            raise ParameterError("A configuration file is a bare file name ending in "
                                 ".xml or .cjf — no directories.")
        return text
    raise ParameterError(f"unknown parameter kind for {name}")      # pragma: no cover


def _get(base: str, path: str, timeout: float) -> Reply:
    """One GET. `base` is `http://host:port` from Target.control_base(); `path`
    starts with /compass. No redirects are followed: a redirect from a DAQ host
    is not a thing that happens, and following one would send the command
    somewhere we did not validate."""
    url = base + path
    began = time.monotonic()

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):  # noqa: D401
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, method="GET",
                                     headers={"User-Agent": "lilak-compass-control/1.0",
                                              "Accept": "text/html"})
    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.status
            body = response.read(512).decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        status = err.code
        try:
            body = err.read(512).decode("utf-8", "replace")
        except Exception:                          # pragma: no cover
            body = ""
    except urllib.error.URLError as err:
        reason = str(getattr(err, "reason", err))
        low = reason.lower()
        if "refused" in low:
            detail = ("Connection refused — CoMPASS is not listening there. Either "
                      "the Remote Control toggle in the Plotter window is off, or "
                      "the port differs (Preferences → Port Selection).")
        elif "timed out" in low:
            detail = "No answer in time — the host may be down or the port filtered."
        elif "no route" in low or "unreachable" in low:
            detail = "Host unreachable from this machine."
        elif "name or service not known" in low or "nodename" in low or "resolve" in low:
            detail = "That host name does not resolve to an address."
        else:
            detail = f"Could not connect: {reason}"
        return Reply(False, None, (time.monotonic() - began) * 1000, detail, "", path)
    except (TimeoutError, OSError) as err:
        return Reply(False, None, (time.monotonic() - began) * 1000,
                     f"Could not connect: {err}", "", path)

    latency = (time.monotonic() - began) * 1000
    first = re.sub(r"<[^>]+>", "", body).strip().splitlines()
    line = first[0].strip() if first else ""
    detail = CODES.get(status, f"HTTP {status}")
    return Reply(status == 200, status, latency, detail, line[:200], path)


def probe(base: str, timeout: float = PROBE_TIMEOUT) -> Reply:
    """The connection test: `GET /compass`. Changes nothing on the DAQ.

    Marks the reply `ok` only when the body is CoMPASS's own welcome line, so a
    stray web server on the same port cannot make the panel say "armed and
    reachable" about a DAQ it is not talking to.
    """
    reply = _get(base, "/compass", timeout)
    if reply.ok and WELCOME_MARK not in reply.body:
        reply.ok = False
        reply.detail = ("Something answers on that port, but it is not CoMPASS's "
                        "remote control (no welcome line).")
    return reply


def start(base: str, timeout: float = COMMAND_TIMEOUT) -> Reply:
    return _get(base, "/compass/START", timeout)


def stop(base: str, timeout: float = COMMAND_TIMEOUT) -> Reply:
    return _get(base, "/compass/STOP", timeout)


def set_parameters(base: str, params: dict[str, Any], timeout: float = COMMAND_TIMEOUT) -> Reply:
    """Send every parameter in one request, the way the demo does. CoMPASS applies
    them together and answers once; a 501 means one of them was unknown and
    NONE was applied."""
    if not params:
        raise ParameterError("nothing to set")
    clean = {name: normalise(name, value) for name, value in params.items()}
    # Deterministic order so two identical requests audit identically.
    query = urllib.parse.urlencode([(k, clean[k]) for k in sorted(clean)], safe="")
    return _get(base, "/compass?" + query, timeout)
