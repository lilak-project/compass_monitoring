"""Every command, whoever sent it, whatever came back. Append-only.

A remote START button is only acceptable if "who stopped run 412 at 03:14 and
what did CoMPASS say" has an answer that does not depend on anyone's memory.
So every attempt -- refused ones included -- is one JSON line in
`<data>/<source id>/audit.jsonl`: when, who (portal user or operator key), from which
address, what was asked, what the panel believed the state to be, what CoMPASS
answered and how long it took.

The file is never rewritten or truncated by this service. The UI reads a
bounded tail through the in-memory ring; the file keeps everything.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

from .config import AUDIT_RING
from .source import data_dir

log = logging.getLogger("compass.audit")

_lock = threading.Lock()
_rings: dict[str, deque] = {}
_seq = 0


def _file(target_id: str):
    return data_dir(target_id) / "audit.jsonl"


def _ring(target_id: str) -> deque:
    ring = _rings.get(target_id)
    if ring is None:
        ring = deque(maxlen=AUDIT_RING)
        # Warm the ring from the file's tail so a restart does not blank the
        # panel's "recent commands".
        try:
            with open(_file(target_id), "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 256 * 1024))
                lines = fh.read().decode("utf-8", "replace").splitlines()
            if size > 256 * 1024 and lines:
                lines = lines[1:]                  # the first one may be cut
            for line in lines[-AUDIT_RING:]:
                try:
                    ring.append(json.loads(line))
                except ValueError:
                    continue
        except FileNotFoundError:
            pass
        except OSError as err:
            log.warning("could not read audit tail for %s: %s", target_id, err)
        _rings[target_id] = ring
    return ring


def record(target_id: str, *, action: str, who: str, via: str, address: str,
           params: dict[str, Any] | None = None, expected: dict[str, Any] | None = None,
           outcome: str, reply: dict[str, Any] | None = None, note: str = "") -> dict[str, Any]:
    """One line. `outcome` is one of sent-ok | sent-failed | refused | error."""
    global _seq
    entry = {
        "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "target": target_id,
        "action": action,
        "who": who,
        "via": via,
        "from": address,
        "params": params or {},
        "expected": expected or {},
        "outcome": outcome,
        "reply": reply or {},
        "note": note,
    }
    with _lock:
        _seq += 1
        entry["seq"] = _seq
        ring = _ring(target_id)              # warm from the file BEFORE appending to it
        path = _file(target_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as err:
            # The command already happened (or was refused); losing the line
            # is bad, losing the service is worse. Say so loudly.
            log.error("AUDIT WRITE FAILED for %s: %s -- %s", target_id, err, entry)
        ring.append(entry)
    level = logging.WARNING if outcome != "sent-ok" else logging.INFO
    log.log(level, "[%s] %s by %s (%s) from %s -> %s %s", target_id, action, who, via,
            address, outcome, (reply or {}).get("detail", ""))
    return entry


def recent(target_id: str, limit: int = 50) -> list[dict[str, Any]]:
    with _lock:
        ring = _ring(target_id)
        return list(ring)[-limit:][::-1]


def forget(target_id: str) -> None:
    with _lock:
        _rings.pop(target_id, None)
