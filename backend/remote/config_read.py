"""Read a CoMPASS settings.xml into a model an editor can work with. Shipped
over ssh like collect.py; stdlib only; never imported.

What the file holds (recovered from a real one, CoMPASS 2.6.4):

    <configuration>
      <board>                      one per digitiser
        <id> <modelName> <serialNumber> <label> <channelCount> ...
        <parameters><entry><key>K</key><value><value xsi:type="xs:double">60.0</value>
                                            <descriptor>...</descriptor></value></entry>...
                                     = the BOARD-LEVEL values ("all channels")
        <channel><index>16</index><values><entry><key>K</key><value xsi:type=...>400.0</value></entry>
                                                  <entry><key>K2</key></entry>   (key only = no override)
                                          </values></channel>...
                                     = PER-CHANNEL OVERRIDES of the board value
      </board>
      <parameterDescriptor>        141 of them: id, type (DOUBLE|BOOLEAN|TEXT),
        category, minimum, maximum, step, defaultValue, values (an enum), udm
      <acquisitionMemento> ...
    </configuration>

So the editor's model is "board default + per-channel override", exactly as
CoMPASS's own channel table shows it, and a descriptor tells the editor what
kind of control each parameter needs and what it may be set to.
"""

import hashlib
import json
import os
import sys
from xml.etree import ElementTree as ET


def _text(el, tag):
    node = el.find(tag)
    return node.text.strip() if node is not None and node.text is not None else None


def _typed(el):
    """A <value xsi:type="xs:double">60.0</value> -> (60.0, "double")."""
    if el is None or el.text is None:
        return None, None
    t = (el.get("{http://www.w3.org/2001/XMLSchema-instance}type") or "").split(":")[-1]
    raw = el.text.strip()
    if t == "double":
        try:
            return float(raw), t
        except ValueError:
            return raw, t
    if t == "boolean":
        return raw.lower() == "true", t
    return raw, t or "string"


def descriptor(el):
    out = {"id": _text(el, "id"), "type": _text(el, "type"), "category": _text(el, "category"),
           "unit": _text(el, "udm"), "fractional_digits": _text(el, "fractionalDigits"),
           "priority": _text(el, "priority")}
    for key in ("minimum", "maximum", "step", "defaultValue"):
        node = el.find(key)
        if node is not None:
            out[key], _ = _typed(node)
    vals = el.findall("values")
    if vals:
        out["values"] = [_typed(v)[0] for v in vals]
    try:
        out["fractional_digits"] = int(out["fractional_digits"]) if out["fractional_digits"] is not None else None
        out["priority"] = int(out["priority"]) if out["priority"] is not None else None
    except ValueError:
        pass
    return out


def main():
    cfg = CONFIG                                    # noqa: F821 - injected above
    path = cfg["path"]
    try:
        raw = open(path, "rb").read()
    except OSError as err:
        sys.stdout.write(json.dumps({"ok": False, "error": "%s: %s" % (path, err)}))
        return
    sha = hashlib.sha256(raw).hexdigest()
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as err:
        sys.stdout.write(json.dumps({"ok": False, "error": "not well-formed XML: %s" % err}))
        return

    descriptors = {}
    for d in root.findall("./parameterDescriptor"):
        rec = descriptor(d)
        if rec["id"]:
            descriptors[rec["id"]] = rec

    boards = []
    for b in root.findall("./board"):
        params = {}
        for e in b.findall("./parameters/entry"):
            key = _text(e, "key")
            val, t = _typed(e.find("./value/value"))
            if key:
                params[key] = val
                # A descriptor also travels inside each board entry; it wins
                # over the top-level one for this board's model.
                d = e.find("./value/descriptor")
                if d is not None and key not in descriptors:
                    descriptors[key] = descriptor(d)
        channels = []
        for c in b.findall("./channel"):
            idx = _text(c, "index")
            over = {}
            for e in c.findall("./values/entry"):
                key = _text(e, "key")
                v = e.find("value")
                if key:
                    over[key] = _typed(v)[0] if v is not None else None
            channels.append({"index": int(idx) if idx and idx.isdigit() else idx, "overrides": over})
        boards.append({
            "id": _text(b, "id"), "model": _text(b, "modelName"), "serial": _text(b, "serialNumber"),
            "label": _text(b, "label"), "connected": _text(b, "connected") == "true",
            "channel_count": _text(b, "channelCount"), "family": _text(b, "family"),
            "dpp": _text(b, "dppType"), "firmware": _text(b, "fwVer"),
            "params": params, "channels": channels,
        })

    st = os.stat(path)
    sys.stdout.write(json.dumps({
        "ok": True, "path": path, "sha256": sha, "size_bytes": st.st_size, "mtime_ts": st.st_mtime,
        "descriptors": descriptors, "boards": boards,
        "categories": sorted({d["category"] for d in descriptors.values() if d.get("category")}),
    }))


main()
