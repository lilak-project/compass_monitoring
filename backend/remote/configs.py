"""List the configuration files CoMPASS could load, ON the DAQ host. Shipped
over ssh like collect.py; installs nothing; stdlib only.

`loadConfigFile=<name>` is resolved by CoMPASS against its PROJECT FOLDER --
the directory holding `.compass/settings.xml` and `DAQ/` (the plot process
keeps `JobsManager::projectFolderPath()` and `remoteLoadConfig` takes the
folder and the name). So the candidates are the `.xml` / `.cjf` files sitting
in each project folder, plus the live `.compass/settings.xml` itself, which is
what the GUI is currently running with and the natural thing to copy before
editing. Nothing is guessed elsewhere on the disk.
"""

import json
import os
import sys
import time
from datetime import datetime, timezone
from xml.etree import ElementTree as ET


def _utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else None


def _summary(path):
    """A few facts from a settings-style XML so the list is more than names."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as err:
        return {"parse_error": str(err)}
    boards = root.findall("./board")
    memento = root.find("./acquisitionMemento")
    out = {"boards": len(boards),
           "models": sorted({(b.findtext("modelName") or "?").strip() for b in boards})}
    if memento is not None:
        for key in ("runId", "acquisitionMode", "timedRunEnabled", "timedRunDuration", "saveUnfiltered", "saveRaw"):
            node = memento.find(key)
            if node is not None and node.text is not None:
                out[key] = node.text.strip()
    return out


def main():
    cfg = CONFIG                                    # noqa: F821 - injected above
    folders = []
    for daq_dir in cfg.get("daq_dirs") or []:
        project = os.path.dirname(daq_dir.rstrip("/"))
        if project and project not in folders:
            folders.append(project)
    files = []
    for project in folders:
        entries = []
        try:
            for name in sorted(os.listdir(project)):
                low = name.lower()
                if low.endswith(".xml") or low.endswith(".cjf"):
                    entries.append((name, os.path.join(project, name), False))
        except OSError as err:
            files.append({"project": project, "error": str(err)})
            continue
        live = os.path.join(project, ".compass", "settings.xml")
        if os.path.isfile(live):
            entries.append((".compass/settings.xml", live, True))
        # ConfigFileLoadTask resolves the name against the project folder's
        # CONFIG constant ("config"); the GUI's file chooser is locked there.
        sub = os.path.join(project, "config")
        if os.path.isdir(sub):
            for name in sorted(os.listdir(sub)):
                if name.lower().endswith((".xml", ".cjf")):
                    entries.append(("config/" + name, os.path.join(sub, name), False))
        for name, path, is_live in entries:
            try:
                st = os.stat(path)
            except OSError:
                continue
            record = {"project": project, "name": name, "path": path, "live": is_live,
                      "basename": os.path.basename(path),
                      # loadConfigFile takes a bare name resolved in <project>/config/;
                      # a file elsewhere in the project folder is not reachable that way.
                      "loadable": name.startswith("config/"),
                      "size_bytes": st.st_size, "modified_at": _utc(st.st_mtime),
                      "age_seconds": max(0.0, time.time() - st.st_mtime)}
            if name.lower().endswith(".xml"):
                record["summary"] = _summary(path)
            files.append(record)
    # The application-level folder beside data/ and logs/, in case a build
    # resolves there instead. Listed and labelled, never guessed as the target.
    home_cfg = os.path.expanduser("~/Compass/config")
    if os.path.isdir(home_cfg):
        for name in sorted(os.listdir(home_cfg)):
            path = os.path.join(home_cfg, name)
            if name.lower().endswith((".xml", ".cjf")) and os.path.isfile(path):
                st = os.stat(path)
                files.append({"project": home_cfg, "name": name, "path": path, "live": False, "home": True,
                              "basename": name, "loadable": True,
                              "size_bytes": st.st_size, "modified_at": _utc(st.st_mtime),
                              "age_seconds": max(0.0, time.time() - st.st_mtime),
                              "summary": _summary(path) if name.lower().endswith(".xml") else None})
    sys.stdout.write(json.dumps({"ok": True, "hostname": os.uname().nodename,
                                 "projects": folders, "home_config": home_cfg if os.path.isdir(home_cfg) else None,
                                 "files": files}))


main()
