"""Collect the CoMPASS state, ON the DAQ host. Ships over ssh; installs nothing.

This file is never imported. It is read as text, prefixed with a `CONFIG = {...}`
literal, and piped into `python3 -` on the DAQ host, which is why it uses only
the standard library and defines everything it needs itself.

It reports FACTS, not judgements: sizes, mtimes, parsed counters, the raw clock
strings. Whether a run counts as "running", how fast it is writing, how stale
the view is -- all of that is decided by the service back home, which is the
only side that sees more than one poll. A collector that guessed would have to
keep state on a machine we promised to leave alone.

Two things here exist because the host's clock is not ours:

  * `tz_offset_seconds` and `now` come from the DAQ host. CoMPASS writes
    `run_*_info.txt` with no timezone, on this host's clock, so the conversion
    is only correct when it happens HERE. Doing it back home would need the
    remote timezone to be configured by hand, and would be wrong the first time
    a CoMPASS in another timezone was pointed at.
  * file mtimes are sent as raw epoch seconds, which are timezone-free and
    therefore cannot be got wrong.
"""

import glob
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

RUN_DIR_RE = re.compile(r"run_(\d+)$")


def _utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else None


def _parse_compass_time(value):
    """`Fri Sep  4 16:49:05 2026` -> aware UTC.

    No timezone in the string; it is this host's local time. `.astimezone()`
    reads a naive datetime as system local and converts, which is right here
    and stays right on a host in any other timezone. `.replace(tzinfo=utc)`
    would relabel instead of convert -- the nine-hour bug.
    """
    try:
        parsed = datetime.strptime(value.strip(), "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).isoformat()


def _first_int(line):
    m = re.search(r"=\s*(\d+)", line)
    return int(m.group(1)) if m else None


def _rate(line):
    m = re.search(r"rate \(cps\)\s*=\s*([0-9.eE+-]+)", line)
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None


def _node_text(root, path):
    node = root.find(path)
    if node is None or node.text is None:
        return None
    return node.text.strip()


def _param_value(board, key):
    for entry in board.findall("./parameters/entry"):
        k = entry.find("key")
        v = entry.find("./value/value")
        if k is None or v is None or k.text != key:
            continue
        try:
            return float((v.text or "").strip())
        except ValueError:
            return None
    return None


def boards_from_settings(path):
    out = []
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return out
    for board in root.findall("./board"):
        out.append({
            "settings_file": path,
            "id": _node_text(board, "id"),
            "label": _node_text(board, "label"),
            "model": _node_text(board, "modelName"),
            "serial_number": _node_text(board, "serialNumber"),
            "ip_address": _node_text(board, "ipaddress"),
            "connected": _node_text(board, "connected") == "true",
            "active": _node_text(board, "active") == "true",
            "firmware": _node_text(board, "fwVer"),
            "amc_firmware": _node_text(board, "amcFirmware/build"),
            "temperature_c": _param_value(board, "SRV_PARAM_DCDC_TEMPERATURE"),
            "core_temperature_c": _param_value(board, "SRV_PARAM_CORE_TEMPERATURE"),
        })
    return out


def scan_processes(matches):
    """Every configured process, present or not.

    Read straight from /proc rather than by shelling out to `ps`: the flags
    that print a full command line differ between distributions, and a monitor
    that silently reported "down" because `ps` printed a truncated line would
    be worse than one that could not read at all.
    """
    found = {}
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        pids = []
    for pid in pids:
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                cmdline = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if not cmdline.strip():
            continue
        for label, needle in matches:
            if label in found or needle not in cmdline:
                continue
            try:
                started = os.stat("/proc/%s" % pid).st_ctime
            except OSError:
                continue
            found[label] = {"label": label, "match": needle, "running": True,
                            "pid": int(pid), "started_at": _utc(started),
                            "cmdline": cmdline.strip()}
    return [found.get(label, {"label": label, "match": needle, "running": False,
                              "pid": None, "started_at": None, "cmdline": None})
            for label, needle in matches]


def parse_run_info(path):
    start = stop = None
    channels = []
    current = None
    total_in = total_out = 0
    try:
        text = open(path, errors="replace").read()
    except OSError:
        return None, None, {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("Start time = "):
            start = _parse_compass_time(line.split("=", 1)[1])
        elif line.startswith("Stop time = "):
            stop = _parse_compass_time(line.split("=", 1)[1])
        elif raw and not raw.startswith("\t") and "@" in raw:
            if current:
                channels.append(current)
            current = {"name": line}
        elif current and line.startswith("Input counts = "):
            current["input_counts"] = _first_int(line)
            current["input_rate_cps"] = _rate(line)
            total_in += current["input_counts"] or 0
        elif current and line.startswith("Output counts = "):
            current["output_counts"] = _first_int(line)
            current["output_rate_cps"] = _rate(line)
            total_out += current["output_counts"] or 0
        elif current and line.startswith("Real time = "):
            current["real_time"] = line.split("=", 1)[1].strip()
        elif current and line.startswith("Live time = "):
            current["live_time"] = line.split("=", 1)[1].strip()
        elif current and line.startswith("Dead time = "):
            current["dead_time"] = line.split("=", 1)[1].strip()
    if current:
        channels.append(current)

    active = [c for c in channels
              if (c.get("input_counts") or 0) > 0 or (c.get("output_counts") or 0) > 0]
    hottest = max(active, key=lambda c: c.get("input_rate_cps") or 0, default=None)
    return start, stop, {
        "channels_total": len(channels),
        "channels_active": len(active),
        "total_input_counts": total_in,
        "total_output_counts": total_out,
        "hot_channel": hottest,
    }


def read_run(run_dir, daq_dir):
    m = RUN_DIR_RE.match(os.path.basename(run_dir))
    if not m:
        return None
    number = int(m.group(1))
    run_id = os.path.basename(run_dir)
    info_file = os.path.join(run_dir, "%s_info.txt" % run_id)
    settings_file = os.path.join(run_dir, "settings.xml")

    started = stopped = None
    metrics = {}
    have_info = os.path.isfile(info_file)
    if have_info:
        started, stopped, metrics = parse_run_info(info_file)

    data_files = []
    total = 0
    newest = 0.0
    for path in glob.glob(os.path.join(run_dir, "**", "*.root"), recursive=True):
        try:
            st = os.stat(path)
        except OSError:
            continue
        total += st.st_size
        newest = max(newest, st.st_mtime)
        data_files.append({"path": path, "name": os.path.basename(path),
                           "size_bytes": st.st_size, "modified_at": _utc(st.st_mtime)})
    if have_info:
        try:
            newest = max(newest, os.stat(info_file).st_mtime)
        except OSError:
            pass

    return {
        "run_number": number,
        "run_id": run_id,
        "daq_dir": daq_dir,
        "path": run_dir,
        "started_at": started,
        "stopped_at": stopped,
        "total_size_bytes": total,
        "info_file": info_file if have_info else None,
        "settings_file": settings_file if os.path.isfile(settings_file) else None,
        "boards": boards_from_settings(settings_file) if os.path.isfile(settings_file) else [],
        "data_files": sorted(data_files, key=lambda d: d["name"]),
        "metrics": metrics,
        # Raw epoch seconds: timezone-free, so the side that computes rates and
        # staleness cannot get them wrong.
        "modified_ts": newest or None,
        "modified_at": _utc(newest),
    }


def main():
    cfg = CONFIG                                    # noqa: F821 - injected above
    now = time.time()
    is_dst = time.daylight and time.localtime().tm_isdst > 0
    result = {
        "ok": True,
        "hostname": os.uname().nodename,
        "now": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "now_ts": now,
        "tz_offset_seconds": -(time.altzone if is_dst else time.timezone),
        "tz_name": time.tzname[1 if is_dst else 0],
        "python": sys.version.split()[0],
        "errors": [],
    }

    matches = [tuple(pair) for pair in cfg.get("process_matches") or []]
    result["processes"] = scan_processes(matches)

    settings_files = []
    if cfg.get("global_settings") and os.path.isfile(cfg["global_settings"]):
        settings_files.append(cfg["global_settings"])

    # ── Which runs exist, cheaply ────────────────────────────────────────────
    #
    # Reading every run in full on every poll costs ~2 ms per run, which was
    # 420 ms at 216 runs and grows for as long as the experiment does. Almost
    # all of that is wasted: a finished run never changes again.
    #
    # So the sweep is two passes. First a listing with one stat() per run
    # directory -- enough to say what is there and whether its contents were
    # added to or removed. Then a full read of only the few that can actually
    # have changed: the newest handful (a live run grows a file in place, which
    # does not touch the directory's mtime), anything whose directory mtime
    # moved, and anything the caller says it has never seen.
    known = cfg.get("known") or {}
    deep_newest = int(cfg.get("deep_newest") or 3)

    listing = []
    daq_dirs = cfg.get("daq_dirs") or []
    for daq_dir in daq_dirs:
        # The per-experiment settings.xml sits beside the DAQ directory, not in
        # it; that is the one that describes the boards actually in use.
        sibling = os.path.join(os.path.dirname(daq_dir), ".compass", "settings.xml")
        if os.path.isfile(sibling) and sibling not in settings_files:
            settings_files.append(sibling)
        try:
            entries = sorted(os.listdir(daq_dir))
        except OSError as err:
            result["errors"].append("%s: %s" % (daq_dir, err))
            continue
        for name in entries:
            m = RUN_DIR_RE.match(name)
            if not m:
                continue
            path = os.path.join(daq_dir, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if not os.path.isdir(path):
                continue
            listing.append({"run_number": int(m.group(1)), "run_id": name,
                            "daq_dir": daq_dir, "path": path,
                            "dir_mtime": st.st_mtime})

    listing.sort(key=lambda r: (r["run_number"], r["dir_mtime"]), reverse=True)
    # How many runs are actually THERE, counted before the window is applied.
    # Reporting the windowed count instead made a probe with run_limit=3 say
    # "3 runs visible" on a host holding 216 of them.
    runs_present = len(listing)
    limit = int(cfg.get("run_limit") or 200)
    listing = listing[:limit]

    runs = []
    deep = 0
    for index, entry in enumerate(listing):
        cached = known.get(entry["path"])
        fresh_enough = (
            cached is not None
            and index >= deep_newest
            and abs(float(cached.get("dir_mtime") or -1) - entry["dir_mtime"]) < 0.001
        )
        if fresh_enough:
            # The caller already holds this one and nothing was added to or
            # removed from its directory. It answers with its own copy.
            runs.append({"run_number": entry["run_number"], "run_id": entry["run_id"],
                         "daq_dir": entry["daq_dir"], "path": entry["path"],
                         "dir_mtime": entry["dir_mtime"], "unchanged": True})
            continue
        record = read_run(entry["path"], entry["daq_dir"])
        if record:
            record["dir_mtime"] = entry["dir_mtime"]
            record["unchanged"] = False
            runs.append(record)
            deep += 1

    result["runs"] = runs
    result["runs_total"] = runs_present
    result["runs_returned"] = len(listing)
    result["runs_read_deep"] = deep
    result["latest_run_number"] = listing[0]["run_number"] if listing else None

    boards = []
    for path in settings_files:
        boards.extend(boards_from_settings(path))
    result["boards"] = boards
    result["settings_files"] = settings_files
    result["daq_dirs"] = daq_dirs

    sys.stdout.write(json.dumps(result))


main()
