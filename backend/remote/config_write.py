"""Write a NEW CoMPASS configuration file from an existing one plus a set of
changes. Shipped over ssh like collect.py; stdlib only; never imported.

The source is read as TEXT and edited surgically -- only the bytes of the
values being changed (and any override entries added or removed) differ from
the original. Nothing is re-serialised: CoMPASS writes these files with JAXB
and declares its namespaces on every typed element, and a round trip through
a generic XML writer would drop those declarations and produce a file JAXB
may refuse. Byte-for-byte fidelity everywhere else is the point.

CONFIG = {
  "source": "/.../.compass/settings.xml",
  "dest_dir": "/home/user/Compass/config",  "dest_name": "lowThr.xml",
  "expected_sha256": "...",       the source the editor was looking at; refused if it moved
  "overwrite": false,
  "changes": {"<board id>": {"params": {"KEY": value, ...},
                             "channels": {"16": {"KEY": value | null}}}}   null = clear override
}

Every change is validated against the file's own parameter descriptors
(type, range, allowed values) before anything is written, and the result is
parsed back and compared with the request before it is kept.
"""

import hashlib
import json
import os
import re
import sys
import tempfile
from xml.etree import ElementTree as ET

XS_TYPE = {"DOUBLE": "xs:double", "BOOLEAN": "xs:boolean", "TEXT": "xs:string"}
NS = 'xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'


class Bad(Exception):
    pass


def _descriptors(root):
    out = {}
    for d in root.iter("parameterDescriptor"):
        key = d.findtext("id")
        if key:
            out[key] = d
    for d in root.iter("descriptor"):
        key = d.findtext("id")
        if key and key not in out:
            out[key] = d
    return out


def _num(el, tag):
    node = el.find(tag)
    if node is None or node.text is None:
        return None
    try:
        return float(node.text.strip())
    except ValueError:
        return None


def normalise(key, value, desc):
    """-> (text as CoMPASS writes it, xs type). Raises Bad."""
    if desc is None:
        raise Bad("%s: not a parameter this file knows" % key)
    kind = (desc.findtext("type") or "").strip()
    allowed = [v.text.strip() for v in desc.findall("values") if v.text]
    if kind == "BOOLEAN":
        if isinstance(value, str):
            low = value.strip().lower()
            if low not in ("true", "false"):
                raise Bad("%s must be true or false" % key)
            return low, XS_TYPE[kind]
        return ("true" if value else "false"), XS_TYPE[kind]
    if kind == "DOUBLE":
        try:
            num = float(value)
        except (TypeError, ValueError):
            raise Bad("%s must be a number" % key)
        if num != num or num in (float("inf"), float("-inf")):
            raise Bad("%s must be finite" % key)
        lo, hi = _num(desc, "minimum"), _num(desc, "maximum")
        if lo is not None and num < lo:
            raise Bad("%s: %s is below the minimum %s" % (key, num, lo))
        if hi is not None and num > hi:
            raise Bad("%s: %s is above the maximum %s" % (key, num, hi))
        if allowed:
            try:
                ok = any(abs(float(a) - num) < 1e-9 for a in allowed)
            except ValueError:
                ok = str(value) in allowed
            if not ok:
                raise Bad("%s must be one of %s" % (key, ", ".join(allowed)))
        # Java's Double.toString: integral values keep one decimal.
        text = repr(num) if num != int(num) else "%d.0" % int(num)
        if "e" in text or "E" in text:
            text = text.upper()
        return text, XS_TYPE[kind]
    # TEXT
    text = str(value).strip()
    if allowed and text not in allowed:
        raise Bad("%s must be one of %s" % (key, ", ".join(allowed)))
    if len(text) > 128 or any(ch in text for ch in "<>&\"\n"):
        raise Bad("%s: not a usable text value" % key)
    return text, XS_TYPE.get(kind, "xs:string")


# ── text surgery ─────────────────────────────────────────────────────────────

def _board_span(text, board_id):
    for m in re.finditer(r"<board>.*?</board>", text, re.S):
        if re.search(r"<id>\s*%s\s*</id>" % re.escape(board_id), m.group(0)):
            return m.start(), m.end()
    raise Bad("no board with id %s in the file" % board_id)


def set_board_param(text, board_id, key, value_text, xs):
    start, end = _board_span(text, board_id)
    board = text[start:end]
    pm = re.search(r"<parameters>.*?</parameters>", board, re.S)
    if not pm:
        raise Bad("board %s has no <parameters>" % board_id)
    params = pm.group(0)
    em = re.search(r"<entry>\s*<key>%s</key>\s*<value>\s*<value xsi:type=\"([^\"]+)\"([^>]*)>([^<]*)</value>"
                   % re.escape(key), params, re.S)
    if not em:
        raise Bad("%s is not a board-level parameter of %s (per-channel only?)" % (key, board_id))
    if em.group(1) != xs:
        raise Bad("%s: file says %s, editor sent %s" % (key, em.group(1), xs))
    new_entry = params[em.start():em.start(3)] + value_text + params[em.end(3):em.end()]
    params2 = params[:em.start()] + new_entry + params[em.end():]
    board2 = board[:pm.start()] + params2 + board[pm.end():]
    return text[:start] + board2 + text[end:]


def _channel_span(board, index):
    m = re.search(r"<channel>\s*<index>%d</index>\s*(<values/>|<values>.*?</values>)\s*</channel>" % index,
                  board, re.S)
    if not m:
        raise Bad("no channel %d in this board" % index)
    return m


def set_channel_override(text, board_id, index, key, value_text, xs):
    start, end = _board_span(text, board_id)
    board = text[start:end]
    cm = _channel_span(board, index)
    chan = cm.group(0)
    # indentation, copied from the file itself
    ind_m = re.search(r"\n([ \t]*)<index>", chan)
    ind = ind_m.group(1) if ind_m else "            "
    e_ind, k_ind = ind + "    ", ind + "        "
    value_line = '<value xsi:type="%s" %s>%s</value>' % (xs, NS, value_text)
    em = re.search(r"<entry>\s*<key>%s</key>(\s*<value[^>]*>[^<]*</value>)?\s*</entry>" % re.escape(key), chan, re.S)
    if em:
        new_entry = "<entry>\n%s<key>%s</key>\n%s%s\n%s</entry>" % (k_ind, key, k_ind, value_line, e_ind)
        chan2 = chan[:em.start()] + new_entry + chan[em.end():]
    else:
        block = "%s<entry>\n%s<key>%s</key>\n%s%s\n%s</entry>\n" % (e_ind, k_ind, key, k_ind, value_line, e_ind)
        if "<values/>" in chan:
            chan2 = chan.replace("<values/>", "<values>\n%s%s</values>" % (block, ind), 1)
        else:
            chan2 = chan.replace("</values>", block + ind + "</values>", 1)
    board2 = board[:cm.start()] + chan2 + board[cm.end():]
    return text[:start] + board2 + text[end:]


def clear_channel_override(text, board_id, index, key):
    start, end = _board_span(text, board_id)
    board = text[start:end]
    cm = _channel_span(board, index)
    chan = cm.group(0)
    em = re.search(r"[ \t]*<entry>\s*<key>%s</key>(\s*<value[^>]*>[^<]*</value>)?\s*</entry>[ \t]*\n?" % re.escape(key),
                   chan, re.S)
    if not em:
        return text                                  # nothing to clear
    chan2 = chan[:em.start()] + chan[em.end():]
    if re.search(r"<values>\s*</values>", chan2):
        chan2 = re.sub(r"<values>\s*</values>", "<values/>", chan2)
    board2 = board[:cm.start()] + chan2 + board[cm.end():]
    return text[:start] + board2 + text[end:]


# ── driver ───────────────────────────────────────────────────────────────────

def _value_of(el):
    if el is None or el.text is None:
        return None
    t = (el.get("{http://www.w3.org/2001/XMLSchema-instance}type") or "").split(":")[-1]
    raw = el.text.strip()
    if t == "double":
        return float(raw)
    if t == "boolean":
        return raw == "true"
    return raw


def verify(result_text, changes):
    """Parse what we made and check every requested change is in it."""
    root = ET.fromstring(result_text.encode("utf-8"))
    for board_id, spec in changes.items():
        board = next((b for b in root.findall("./board") if (b.findtext("id") or "").strip() == board_id), None)
        if board is None:
            raise Bad("verify: board %s vanished" % board_id)
        for key, val in (spec.get("params") or {}).items():
            got = None
            for e in board.findall("./parameters/entry"):
                if (e.findtext("key") or "").strip() == key:
                    got = _value_of(e.find("./value/value"))
            exp = _value_of_request(val, got)
            if got != exp:
                raise Bad("verify: %s wrote %r, expected %r" % (key, got, exp))
        for idx, overrides in (spec.get("channels") or {}).items():
            chan = next((c for c in board.findall("./channel") if (c.findtext("index") or "").strip() == str(idx)), None)
            if chan is None:
                raise Bad("verify: channel %s vanished" % idx)
            present = {}
            for e in chan.findall("./values/entry"):
                present[(e.findtext("key") or "").strip()] = _value_of(e.find("value"))
            for key, val in overrides.items():
                if val is None:
                    if key in present:
                        raise Bad("verify: channel %s still overrides %s" % (idx, key))
                else:
                    got = present.get(key)
                    exp = _value_of_request(val, got)
                    if got != exp:
                        raise Bad("verify: channel %s %s wrote %r, expected %r" % (idx, key, got, exp))
    return root


def _value_of_request(val, like):
    if isinstance(like, bool) or isinstance(val, bool):
        return val if isinstance(val, bool) else str(val).lower() == "true"
    if isinstance(like, float):
        return float(val)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return str(val).strip()


def main():
    cfg = CONFIG                                    # noqa: F821 - injected above
    source, dest_dir, dest_name = cfg["source"], os.path.expanduser(cfg["dest_dir"]), cfg["dest_name"]
    changes = cfg.get("changes") or {}
    try:
        raw = open(source, "rb").read()
    except OSError as err:
        return sys.stdout.write(json.dumps({"ok": False, "error": "%s: %s" % (source, err)}))
    sha = hashlib.sha256(raw).hexdigest()
    if cfg.get("expected_sha256") and cfg["expected_sha256"] != sha:
        return sys.stdout.write(json.dumps({"ok": False, "stale": True, "error":
                                            "the source file changed since the editor read it; reload and redo"}))
    text = raw.decode("utf-8")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as err:
        return sys.stdout.write(json.dumps({"ok": False, "error": "source is not well-formed XML: %s" % err}))
    descs = _descriptors(root)

    applied = []
    try:
        for board_id, spec in changes.items():
            for key, val in (spec.get("params") or {}).items():
                vt, xs = normalise(key, val, descs.get(key))
                text = set_board_param(text, board_id, key, vt, xs)
                applied.append({"board": board_id, "scope": "board", "key": key, "value": vt})
            for idx, overrides in (spec.get("channels") or {}).items():
                index = int(idx)
                for key, val in overrides.items():
                    if val is None:
                        text = clear_channel_override(text, board_id, index, key)
                        applied.append({"board": board_id, "scope": "channel", "channel": index, "key": key, "value": None})
                    else:
                        vt, xs = normalise(key, val, descs.get(key))
                        text = set_channel_override(text, board_id, index, key, vt, xs)
                        applied.append({"board": board_id, "scope": "channel", "channel": index, "key": key, "value": vt})
        verify(text, changes)
    except Bad as err:
        return sys.stdout.write(json.dumps({"ok": False, "error": str(err)}))
    except ET.ParseError as err:
        return sys.stdout.write(json.dumps({"ok": False, "error": "internal: result is not well-formed: %s" % err}))

    if not applied and not cfg.get("copy"):
        return sys.stdout.write(json.dumps({"ok": False, "error": "no changes to write"}))

    dest = os.path.join(dest_dir, dest_name)
    if os.path.basename(os.path.dirname(dest)) == ".compass" or dest_name == "settings.xml":
        return sys.stdout.write(json.dumps({"ok": False, "error": "refusing to write the live settings.xml"}))
    if os.path.exists(dest) and not cfg.get("overwrite"):
        return sys.stdout.write(json.dumps({"ok": False, "exists": True, "error": "%s already exists" % dest}))
    if cfg.get("dry_run"):
        return sys.stdout.write(json.dumps({"ok": True, "dry_run": True, "dest": dest, "applied": applied,
                                            "size_bytes": len(text.encode("utf-8"))}))
    try:
        os.makedirs(dest_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".%s." % dest_name, dir=dest_dir)
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
    except OSError as err:
        return sys.stdout.write(json.dumps({"ok": False, "error": "could not write %s: %s" % (dest, err)}))
    sys.stdout.write(json.dumps({"ok": True, "dest": dest, "applied": applied,
                                 "size_bytes": os.path.getsize(dest),
                                 "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}))


main()
