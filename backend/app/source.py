"""Which machines we are watching, and how to reach them. Editable from the UI.

The whole point of this service is that pointing it at a different CoMPASS is a
change of SETTINGS, not a deployment. So the targets live in one JSON file that
the web UI writes, not in the environment and not in the code -- an operator who
moves the DAQ to another machine should not need a terminal, and the service
should pick the new host up without a restart.

There can be several. Each has an `id` that never changes once made, because it
names the directory holding that machine's run history and the elog endpoint
that answers about it -- rename the label freely, but the id is a promise.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import asdict, dataclass, field
from typing import Any

from .config import DATA_DIR

log = logging.getLogger("compass.source")

SOURCE_FILE = DATA_DIR / "source.json"

#: The CoMPASS processes that make up a working DAQ, as (label, match) pairs,
#: matched against the full command line of everything on the DAQ host.
DEFAULT_PROCESS_MATCHES: list[list[str]] = [
    ["CoMPASS launcher", "CoMPASS"],
    ["CoMPASS JVM", "compass-v"],
    ["CAEN DPP server", "CAENDPPServer"],
    ["CoMPASS plot", "CoMPASSPlot"],
]

#: A hostname, an IPv4 address, or an ssh_config alias -- all three are things
#: people legitimately type here, so the check is "could ssh use this", not
#: "is this an IP".
_HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,253}$")
_USER_RE = re.compile(r"^[A-Za-z0-9._-]{0,32}$")
#: An id becomes a directory name and a URL path segment, so it is kept to the
#: characters that are unambiguous in both.
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class SourceError(ValueError):
    """The settings offered are not usable. The message is shown to the user."""


@dataclass
class Source:
    #: Stable, short, unique. Names this machine's data directory and its elog
    #: endpoint (`/api/elog/<id>`), so it is never regenerated from the label.
    id: str = "default"
    #: IP, hostname or ssh_config alias of the machine running CoMPASS.
    host: str = "tops"
    #: ssh user. Empty means "whatever ssh_config says for this host".
    user: str = ""
    ssh_port: int = 22
    #: Private key. Empty means ssh's own default lookup.
    identity_file: str = ""

    #: The DAQ directories to watch, absolute on the REMOTE host. Never guessed
    #: -- see remote/discover.py for why.
    daq_dirs: list[str] = field(default_factory=list)
    #: The main .compass/settings.xml, if there is one worth reading.
    global_settings: str = ""

    poll_interval: float = 2.0
    #: How recently a run's files must have changed for it to count as live.
    live_file_window: float = 20.0
    #: How long a run that has produced NO DATA FILE AT ALL may sit as the open
    #: run before it is taken to have been set up and abandoned. A run that has
    #: a data file is not subject to this at all -- it may be silent between
    #: flushes for as long as it likes, and real runs here go 13 minutes.
    armed_max_quiet: float = 600.0
    run_limit: int = 200
    process_matches: list[list[str]] = field(default_factory=lambda:
                                             [list(p) for p in DEFAULT_PROCESS_MATCHES])

    #: Free text, shown in the header. "the 4-digitiser setup in B03".
    label: str = ""

    #: Whether to watch at all. False stops the polling and drops the ssh
    #: connection, without forgetting the settings or the run history -- which
    #: is what "disconnect" has to mean for a service whose whole job is to
    #: remember what a DAQ was doing.
    enabled: bool = True

    # ── remote control (merged from compass_remote) ─────────────────────────
    #: Where CoMPASS's remote-control HTTP server answers. Empty: `host` -- set it
    #: when `host` is an ssh alias the HTTP side cannot resolve.
    control_host: str = ""
    #: CoMPASS's "Remote Control Port" (Preferences → Port Selection; 8080 by
    #: default). 0: this machine is watched only, never commanded.
    control_port: int = 0
    #: The arming switch. Nothing is sent while it is off; a source is never
    #: created armed, and changing where commands go disarms it again.
    control_enabled: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def control_base(self) -> str:
        """`http://host:port` of the remote-control server (validated by _clean)."""
        return f"http://{self.control_host or self.host}:{self.control_port}"

    def describe(self) -> str:
        return f"{self.user + '@' if self.user else ''}{self.host}"

    def title(self) -> str:
        """What to put on a tab."""
        return self.label or self.host


def slug(text: str, taken: set[str]) -> str:
    """A short id from whatever the user typed, unique among `taken`."""
    base = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")[:24]
    base = base or "source"
    if not _ID_RE.match(base):
        base = "source"
    candidate = base
    n = 2
    while candidate in taken:
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def _clean(raw: dict[str, Any], source_id: str | None = None) -> Source:
    """Validate what came from the browser. Everything here is reachable by
    anyone who can open the page, and it ends up in an ssh command line and in
    a filesystem path."""
    ident = str(source_id or raw.get("id") or "default").strip()
    if not _ID_RE.match(ident):
        raise SourceError(f"'{ident}' is not a usable source id: lower-case letters, "
                          "digits, dashes and underscores, starting with a letter "
                          "or digit.")
    host = str(raw.get("host") or "").strip()
    if not host:
        raise SourceError("Host is required — the IP, hostname or ssh alias of "
                          "the machine running CoMPASS.")
    if not _HOST_RE.match(host):
        raise SourceError(f"'{host}' is not a usable host: letters, digits, dots, "
                          "dashes and underscores only.")

    user = str(raw.get("user") or "").strip()
    if not _USER_RE.match(user):
        raise SourceError(f"'{user}' is not a usable ssh user name.")

    try:
        ssh_port = int(raw.get("ssh_port") or 22)
    except (TypeError, ValueError):
        raise SourceError("ssh port must be a number.") from None
    if not 1 <= ssh_port <= 65535:
        raise SourceError("ssh port must be between 1 and 65535.")

    dirs: list[str] = []
    for value in raw.get("daq_dirs") or []:
        path = str(value).strip().rstrip("/")
        if not path:
            continue
        if not path.startswith("/"):
            raise SourceError(f"'{path}' must be an absolute path on {host}.")
        if path not in dirs:
            dirs.append(path)

    settings = str(raw.get("global_settings") or "").strip()
    if settings and not settings.startswith("/"):
        raise SourceError(f"'{settings}' must be an absolute path on {host}.")

    identity = str(raw.get("identity_file") or "").strip()

    def number(key: str, default: float, low: float, high: float) -> float:
        try:
            value = float(raw.get(key, default))
        except (TypeError, ValueError):
            raise SourceError(f"{key} must be a number.") from None
        if not low <= value <= high:
            raise SourceError(f"{key} must be between {low:g} and {high:g}.")
        return value

    matches = []
    for pair in raw.get("process_matches") or DEFAULT_PROCESS_MATCHES:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise SourceError("each process match must be a [label, text] pair.")
        label, needle = str(pair[0]).strip(), str(pair[1]).strip()
        if label and needle:
            matches.append([label, needle])
    if not matches:
        matches = [list(p) for p in DEFAULT_PROCESS_MATCHES]

    return Source(
        id=ident,
        host=host,
        user=user,
        ssh_port=ssh_port,
        identity_file=identity,
        daq_dirs=dirs,
        global_settings=settings,
        poll_interval=number("poll_interval", 2.0, 0.5, 300.0),
        live_file_window=number("live_file_window", 20.0, 1.0, 3600.0),
        armed_max_quiet=number("armed_max_quiet", 600.0, 10.0, 86400.0),
        run_limit=int(number("run_limit", 200, 1, 5000)),
        process_matches=matches,
        label=str(raw.get("label") or "").strip()[:120],
        enabled=bool(raw.get("enabled", True)),
        **_clean_control(raw, host),
    )


def _clean_control(raw: dict[str, Any], host: str) -> dict[str, Any]:
    """The remote-control fields. `control_host` and `control_port` become the URL
    every command goes to (compass_http builds it; nothing a browser sends is used
    as a URL), so they are checked as hard as the ssh host."""
    import ipaddress

    from .config import ALLOW_LOOPBACK_CONTROL

    chost = str(raw.get("control_host") or "").strip()
    if chost and not _HOST_RE.match(chost):
        raise SourceError(f"'{chost}' is not a usable remote-control host.")
    try:
        port = int(raw.get("control_port") or 0)
    except (TypeError, ValueError):
        raise SourceError("remote-control port must be a number (0: none).") from None
    if port and not 1 <= port <= 65535:
        raise SourceError("remote-control port must be between 1 and 65535 (0: none).")
    target = chost or host
    if port and not ALLOW_LOOPBACK_CONTROL:
        loop = target.lower() in ("localhost", "localhost.localdomain")
        try:
            loop = loop or ipaddress.ip_address(target).is_loopback
        except ValueError:
            pass
        if loop:
            raise SourceError("A remote-control host on loopback would only reach another "
                              "service on this machine; give the DAQ host's address.")
    return {"control_host": chost, "control_port": port,
            "control_enabled": bool(raw.get("control_enabled", False)) and port > 0}


_lock = threading.RLock()
_sources: dict[str, Source] | None = None
_order: list[str] = []
_active: str = ""
#: Bumped on every change, so each watch notices its own target moving without
#: a restart and without either side polling the other.
_generation = 0

#: One file for all of them. The previous single-target file is migrated into it
#: on first load and left alone afterwards.
SOURCES_FILE = DATA_DIR / "sources.json"
LEGACY_FILE = DATA_DIR / "source.json"
SOURCES_SCHEMA = 1


def data_dir(source_id: str) -> Path:
    """Where one machine's cache and run history live.

    Per source, not per service: two machines' catalogues must never land in one
    file, and a source that is deleted should take its history with it rather
    than leaving rows nothing can explain.
    """
    return DATA_DIR / "sources" / source_id


def _seed() -> Source:
    """What to watch before anybody has said. The host this service was built
    against, so a fresh install shows something real rather than a blank form."""
    return Source(
        id="default",
        host=os.environ.get("COMPASS_SSH_HOST", "tops"),
        user=os.environ.get("COMPASS_SSH_USER", ""),
        daq_dirs=[p for p in os.environ.get("COMPASS_DAQ_DIRS", "").split(":") if p]
        or ["/home/top-tier/ko2520/csi_260901_W1/DAQ",
            "/home/top-tier/ko2520/csi_260901_ch16-ch19_CsI/DAQ"],
        global_settings=os.environ.get("COMPASS_GLOBAL_SETTINGS",
                                       "/home/top-tier/ko2520/.compass/settings.xml"),
        label=os.environ.get("COMPASS_LABEL", ""),
    )


def _migrate_legacy() -> list[Source]:
    """Fold a single-target install into the list, history and all.

    The run catalogue is the one thing here that cannot be recreated on demand
    for a machine that has since gone away, so the move is done properly:
    `data/source.json` becomes one entry, and `data/{last_snapshot,run_history}.json`
    move into that entry's own directory.
    """
    try:
        raw = json.loads(LEGACY_FILE.read_text())
    except (OSError, ValueError):
        return []
    try:
        migrated = _clean(raw, source_id="default")
    except SourceError as err:
        log.warning("could not migrate %s (%s); starting from the default target",
                    LEGACY_FILE, err)
        return []

    target = data_dir(migrated.id)
    target.mkdir(parents=True, exist_ok=True)
    for name in ("last_snapshot.json", "run_history.json"):
        old = DATA_DIR / name
        if old.is_file() and not (target / name).exists():
            try:
                old.replace(target / name)
            except OSError as err:                # pragma: no cover
                log.warning("could not move %s: %s", old, err)
    try:
        LEGACY_FILE.replace(DATA_DIR / "source.json.migrated")
    except OSError:
        pass
    log.info("migrated the single-target settings into source '%s'", migrated.id)
    return [migrated]


def _write() -> None:
    SOURCES_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": SOURCES_SCHEMA, "active": _active,
               "sources": [_sources[i].as_dict() for i in _order if i in _sources]}
    temporary = SOURCES_FILE.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n")
    os.replace(temporary, SOURCES_FILE)


def _ensure_loaded() -> None:
    global _sources, _order, _active
    if _sources is not None:
        return
    loaded: list[Source] = []
    active = ""
    try:
        raw = json.loads(SOURCES_FILE.read_text())
        if raw.get("schema") == SOURCES_SCHEMA:
            for entry in raw.get("sources") or []:
                try:
                    loaded.append(_clean(entry))
                except SourceError as err:
                    log.warning("dropping unusable source %r: %s", entry.get("id"), err)
            active = str(raw.get("active") or "")
        else:
            log.warning("%s is schema %s, this build reads %s — starting fresh",
                        SOURCES_FILE, raw.get("schema"), SOURCES_SCHEMA)
    except FileNotFoundError:
        loaded = _migrate_legacy()
    except (OSError, ValueError) as err:
        # Settings we cannot read must not stop the service.
        log.warning("could not read %s (%s); starting from the default target",
                    SOURCES_FILE, err)

    fresh = not loaded
    if fresh:
        loaded = [_seed()]
    _sources = {s.id: s for s in loaded}
    _order = [s.id for s in loaded]
    _active = active if active in _sources else _order[0]

    # Persist immediately whenever the in-memory list did not come from
    # sources.json — a migration or a seed. Leaving it unwritten until the next
    # edit means a restart re-runs the migration against a file that has already
    # been renamed, and quietly reverts a customised target to the built-in one.
    if not SOURCES_FILE.exists():
        try:
            _write()
        except OSError as err:            # pragma: no cover
            log.warning("could not write %s: %s", SOURCES_FILE, err)
    log.info("watching %d source(s): %s", len(_order), ", ".join(_order))


def all_sources() -> list[Source]:
    with _lock:
        _ensure_loaded()
        return [_sources[i] for i in _order if i in _sources]


def ids() -> list[str]:
    with _lock:
        _ensure_loaded()
        return list(_order)


def get(source_id: str | None = None) -> Source:
    """One source. Without an id, the active one."""
    with _lock:
        _ensure_loaded()
        if source_id is None:
            source_id = _active
        found = _sources.get(source_id)
        if found is None:
            raise KeyError(source_id)
        return found


def active_id() -> str:
    with _lock:
        _ensure_loaded()
        return _active


def set_active(source_id: str) -> None:
    global _active
    with _lock:
        _ensure_loaded()
        if source_id not in _sources:
            raise KeyError(source_id)
        if _active != source_id:
            _active = source_id
            _write()


def load() -> Source:
    """The active source. Kept for callers that only ever wanted one."""
    return get(None)


def save(source_id: str, raw: dict[str, Any]) -> Source:
    """Validate and persist one source. Raises SourceError with a sentence."""
    global _generation
    with _lock:
        _ensure_loaded()
        if source_id not in _sources:
            raise KeyError(source_id)
        # The id is not editable: it names a directory holding this machine's
        # run history and an elog endpoint elog has already been told about.
        cleaned = _clean({**raw, "id": source_id}, source_id=source_id)
        before = _sources[source_id]
        if cleaned.control_base() != before.control_base() or not before.control_enabled:
            # Arming is its own act (set_armed): a save never arms, and pointing the
            # commands somewhere else disarms.
            cleaned = Source(**{**cleaned.as_dict(), "control_enabled": False})
        _sources[source_id] = cleaned
        _generation += 1
        _write()
        log.info("source '%s' now %s, %d directory(ies)",
                 source_id, cleaned.describe(), len(cleaned.daq_dirs))
    return cleaned


def add(raw: dict[str, Any]) -> Source:
    global _generation, _active
    with _lock:
        _ensure_loaded()
        wanted = str(raw.get("id") or "").strip()
        if wanted and not _ID_RE.match(wanted):
            raise SourceError(f"'{wanted}' is not a usable source id.")
        if wanted and wanted in _sources:
            raise SourceError(f"a source called '{wanted}' already exists.")
        ident = wanted or slug(str(raw.get("label") or raw.get("host") or ""),
                               set(_sources))
        # A new source is never born armed, whatever the form said.
        cleaned = _clean({**raw, "id": ident, "control_enabled": False}, source_id=ident)
        _sources[ident] = cleaned
        _order.append(ident)
        if not _active:
            _active = ident
        _generation += 1
        _write()
        log.info("added source '%s' watching %s", ident, cleaned.describe())
    return cleaned


def remove(source_id: str) -> Path:
    """Forget a machine. Returns the directory its history is in.

    The caller deletes that directory -- but only AFTER stopping the watch,
    which is why this does not do it. Removing the files first loses the race
    against a poll thread that is still running: it rewrites its snapshot a
    moment later and the directory comes back, holding one orphaned record of a
    machine nothing is watching any more.
    """
    global _generation, _active
    with _lock:
        _ensure_loaded()
        if source_id not in _sources:
            raise KeyError(source_id)
        if len(_order) == 1:
            raise SourceError("This is the only source. Edit it, or add another "
                              "one first — the panel always watches something.")
        del _sources[source_id]
        _order.remove(source_id)
        if _active == source_id:
            _active = _order[0]
        _generation += 1
        _write()
    log.info("removed source '%s'", source_id)
    return data_dir(source_id)


def set_armed(source_id: str, armed: bool) -> Source:
    """Flip only the arming switch. Arming needs a remote-control port."""
    global _generation
    with _lock:
        _ensure_loaded()
        if source_id not in _sources:
            raise KeyError(source_id)
        current = _sources[source_id]
        if armed and not current.control_port:
            raise SourceError("This source has no remote-control port; set one first.")
        updated = Source(**{**current.as_dict(), "control_enabled": bool(armed)})
        _sources[source_id] = updated
        _generation += 1
        _write()
    log.info("source '%s' remote control %s", source_id, "ARMED" if armed else "disarmed")
    return updated


def generation() -> int:
    with _lock:
        return _generation


def validate(raw: dict[str, Any]) -> Source:
    """Check without saving — what the Test button uses."""
    return _clean({**raw, "id": raw.get("id") or "probe"})
