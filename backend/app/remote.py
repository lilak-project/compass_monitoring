"""Run a collector on the DAQ host over ssh, and get JSON back.

Nothing is installed on that machine. The scripts in `backend/remote/` are read
as text, prefixed with a `CONFIG = {...}` literal, and piped into `python3 -`.
Pointing this service at a different CoMPASS therefore needs an ssh key and
nothing else -- no deploy step, no version to keep in sync, no second service
to remember to restart after a reboot.

The connection is kept alive with ssh's own ControlMaster, so a poll costs one
round trip on an existing channel (~50 ms here) instead of a fresh TCP
handshake and key exchange (~250 ms). At a two-second poll that is the
difference between 3% and 13% of the interval spent connecting.

Every failure is turned into a sentence an operator can act on. "ssh exited
255" is not one; "the host key for 192.168.1.50 is not known yet, run
`ssh-keyscan` or connect once by hand" is.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

from .config import DATA_DIR
from .source import Source

log = logging.getLogger("compass.remote")

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "remote"

#: The multiplexing socket. Kept SHORT and outside the service directory: a
#: unix socket path is capped at ~108 bytes, and the natural place for this
#: (beside the code, or in the portal's data root) blows that limit and makes
#: ssh fall back to a fresh connection every poll -- silently, with only a
#: warning on stderr that nothing reads.
_SOCKET_DIR = Path(tempfile.gettempdir()) / f"compass-mon-{os.getuid()}"

#: Discriminates this instance's sockets from another instance's.
#:
#: ssh's own `%C` hashes (local host, remote host, port, user), so two panels
#: watching the SAME machine -- the standalone one and the portal-managed one,
#: say -- would share a master. Disconnecting one then tears down the other's
#: connection, and the other's next poll fails once for no reason anybody
#: watching it could explain. Keying on this instance's data directory, which
#: is what makes an instance an instance, keeps them apart.
_INSTANCE = hashlib.sha256(str(DATA_DIR).encode()).hexdigest()[:8]

#: How long the master connection outlives the last poll that used it.
_PERSIST = "120"


class RemoteError(RuntimeError):
    """Something went wrong reaching the DAQ host. The message is for a human."""

    def __init__(self, message: str, hint: str = "", detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.detail = detail

    def as_dict(self) -> dict:
        return {"error": self.message, "hint": self.hint, "detail": self.detail}


def ssh_argv(source: Source, extra: list[str] | None = None) -> list[str]:
    _SOCKET_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    argv = [
        "ssh",
        # Never prompt. This runs in a service with no terminal; a password
        # prompt would hang the poll thread until the timeout instead of
        # failing with something the UI can explain.
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=2",
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={_SOCKET_DIR}/{_INSTANCE}-%C",
        "-o", f"ControlPersist={_PERSIST}",
    ]
    if source.ssh_port and source.ssh_port != 22:
        argv += ["-p", str(source.ssh_port)]
    if source.identity_file:
        argv += ["-i", source.identity_file, "-o", "IdentitiesOnly=yes"]
    target = f"{source.user}@{source.host}" if source.user else source.host
    argv.append(target)
    argv += extra or ["python3", "-"]
    return argv


def _script(name: str, config: dict) -> str:
    """The collector, with its settings baked in as a literal.

    Passed this way rather than as argv because the script already travels on
    stdin: one channel, nothing to quote through a remote shell, and no length
    limit to trip over when a dozen DAQ directories are configured.
    """
    body = (SCRIPT_DIR / name).read_text()
    # JSON is not Python (true/false/null): bake it in as a string and parse it there.
    return "import json as _json\nCONFIG = _json.loads(" + repr(json.dumps(config)) + ")\n" + body


def _explain(returncode: int, stderr: str, source: Source) -> RemoteError:
    """Turn ssh's exit into something worth reading."""
    low = stderr.lower()
    where = source.describe()

    if "host key verification failed" in low or "no matching host key" in low:
        return RemoteError(
            f"The ssh host key for {source.host} is not trusted yet.",
            hint=(f"Connect once by hand to record it: ssh {where} true — "
                  f"or add it with ssh-keyscan -H {source.host} >> ~/.ssh/known_hosts "
                  "after checking the fingerprint."),
            detail=stderr.strip()[:800])
    if "permission denied" in low:
        return RemoteError(
            f"{where} refused the key.",
            hint=(f"This service authenticates as {os.environ.get('USER', 'this user')} "
                  f"with no password (BatchMode). Install its public key on "
                  f"{source.host}: ssh-copy-id {where}"),
            detail=stderr.strip()[:800])
    if "connection refused" in low:
        return RemoteError(
            f"{source.host} refused the connection on port {source.ssh_port}.",
            hint="Check the address, and that sshd is running on that machine.",
            detail=stderr.strip()[:800])
    if "no route to host" in low or "network is unreachable" in low:
        return RemoteError(f"{source.host} is not reachable from this machine.",
                           hint="Check the IP and the network.",
                           detail=stderr.strip()[:800])
    if "could not resolve" in low or "name or service not known" in low:
        return RemoteError(f"'{source.host}' does not resolve to an address.",
                           hint="Use an IP, or a name this machine can look up.",
                           detail=stderr.strip()[:800])
    if "timed out" in low or "operation timed out" in low:
        return RemoteError(f"{source.host} did not answer in time.",
                           hint="The machine may be down or the network slow.",
                           detail=stderr.strip()[:800])
    if "command not found" in low and "python3" in low:
        return RemoteError(
            f"{source.host} has no python3 on PATH.",
            hint="The collector is a plain stdlib script; any python3 will do.",
            detail=stderr.strip()[:800])
    return RemoteError(f"ssh to {where} failed (exit {returncode}).",
                       hint="", detail=stderr.strip()[:800])


def run_script(source: Source, name: str, config: dict, timeout: float) -> dict:
    """Ship one script, run it there, parse the JSON it prints."""
    argv = ssh_argv(source)
    script = _script(name, config)
    began = time.monotonic()
    try:
        done = subprocess.run(argv, input=script, capture_output=True,
                              text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RemoteError(
            f"{source.describe()} did not answer within {timeout:g} s.",
            hint="If the DAQ directory holds very many runs, raise the timeout "
                 "or narrow the directories being watched.") from None
    except (OSError, ValueError) as err:
        raise RemoteError(f"could not run ssh: {err}") from err

    elapsed = (time.monotonic() - began) * 1000.0

    if done.returncode != 0:
        raise _explain(done.returncode, done.stderr, source)

    try:
        payload = json.loads(done.stdout)
    except ValueError:
        # The remote python raised, or something on the far side printed into
        # our stdout. Its traceback is the useful part.
        raise RemoteError(
            f"{source.describe()} did not return readable JSON.",
            hint="The collector raised on the far side; its output is below.",
            detail=(done.stderr.strip() or done.stdout.strip())[:1200]) from None

    payload["latency_ms"] = elapsed
    return payload


def collect(source: Source, timeout: float,
            known: dict[str, dict] | None = None, deep_newest: int = 3) -> dict:
    """One poll.

    `known` is `{run path: {"dir_mtime": float}}` for the runs we already hold.
    The collector answers `{"unchanged": true}` for any of those whose directory
    has not been added to or removed from, and re-reads only the rest — which in
    the steady state is the newest few. Without it every poll re-read every run
    on the host, which was 420 ms at 216 runs and would only ever get worse.
    """
    return run_script(source, "collect.py", {
        "daq_dirs": source.daq_dirs,
        "global_settings": source.global_settings,
        "process_matches": source.process_matches,
        "run_limit": source.run_limit,
        "known": known or {},
        # A live run grows its .root file in place, which does not change the
        # run directory's mtime — so the newest few are always read in full
        # regardless of what the listing says.
        "deep_newest": deep_newest,
    }, timeout)


def discover(source: Source, roots: list[str] | None, timeout: float) -> dict:
    return run_script(source, "discover.py", {
        "roots": roots or [],
        "max_depth": 3,
    }, timeout)


def list_configs(source: Source, timeout: float) -> dict:
    """The .xml/.cjf files in each project folder -- what `loadConfigFile` can name."""
    return run_script(source, "configs.py", {"daq_dirs": source.daq_dirs}, timeout)


def read_config(source: Source, path: str, timeout: float) -> dict:
    """One settings.xml as an editor model (remote/config_read.py)."""
    return run_script(source, "config_read.py", {"path": path}, timeout)


def write_config(source: Source, spec: dict, timeout: float) -> dict:
    """A NEW configuration file from a source plus changes (remote/config_write.py);
    the live .compass/settings.xml is never written."""
    return run_script(source, "config_write.py", spec, timeout)


def close(source: Source) -> None:
    """Drop the multiplexed connection — used when the target changes, so the
    old host's socket does not linger for ControlPersist seconds."""
    try:
        subprocess.run(ssh_argv(source, extra=["-O", "exit"]),
                       capture_output=True, text=True, timeout=5)
    except Exception:                     # pragma: no cover - best effort
        pass
