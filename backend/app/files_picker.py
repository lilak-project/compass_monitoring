"""The file pickers (neon_ui FileDialog over lilak_daq.files).

  /api/files                    this machine's ~/.ssh, for the Identity file (names only)
  /api/sources/<id>/files       the DAQ host of source <id> over its ssh connection,
                                for the DAQ directories and the global settings.xml

Both are browsable only by those who may control (access.needs_control): a listing
of keys or of the DAQ host, read through this service's own account, is not for
every viewer.
"""

from __future__ import annotations

import os

from fastapi import HTTPException, Request
from lilak_daq.files import make_router

from . import access, remote, source
from .config import DATA_DIR

#: Where Identity file may be picked from. COMPASS_KEY_ROOTS (':' between) to widen.
KEY_ROOTS = [os.path.expanduser(p) for p in os.environ.get("COMPASS_KEY_ROOTS", "~/.ssh").split(":") if p]

_TIMEOUT = 15.0


class SshLister:
    """One DAQ host's folders, through remote/files.py on its ssh connection."""

    def __init__(self, src: source.Source):
        self.src = src

    def _run(self, config: dict) -> dict:
        try:
            return remote.run_script(self.src, "files.py", config, _TIMEOUT)
        except remote.RemoteError as err:
            raise HTTPException(502, err.message) from None

    def realpaths(self, paths: list[str]) -> list[str]:
        return self._run({"op": "realpaths", "paths": paths})["paths"]

    def realpath(self, p: str) -> str:
        return self.realpaths([p])[0]

    def scandir(self, p: str) -> list[dict]:
        got = self._run({"op": "scandir", "path": p})
        if got.get("ok"):
            return got["entries"]
        if got.get("error") == "missing":
            raise FileNotFoundError(p)
        if got.get("error") == "notdir":
            raise NotADirectoryError(p)
        raise HTTPException(403 if got.get("error") == "denied" else 502, got.get("detail") or "cannot read that folder")


def _remote(request: Request):
    try:
        src = source.get(request.path_params["sid"])
    except KeyError:
        raise HTTPException(404, "no such machine") from None
    # The remote user's home, and the DAQ directories already chosen (they may lie outside it).
    return ["~", *src.daq_dirs], SshLister(src)


def _control(request: Request) -> bool:
    """The middleware already refuses the rest (access.needs_control); checked here again so the
    router never relies on how it is mounted."""
    return access.who(request)["control"]


keys = make_router(roots=lambda: [r for r in KEY_ROOTS if os.path.isdir(r)], store=DATA_DIR / "file-marks",
                   allow=_control, why="the ssh key compass connects to the DAQ host with (Identity file picker)")
# .compass is where CoMPASS keeps its global settings.xml; other hidden names stay hidden.
remote_files = make_router(prefix="/api/sources/{sid}/files", context=_remote, allow=_control, dots=[".compass"],
                           store=lambda request: DATA_DIR / "file-marks" / request.path_params["sid"])
