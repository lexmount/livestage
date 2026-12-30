"""Bounded focus read inside an isolated Ubuntu desktop. Never read field values."""

import hashlib
import json
import os
import signal
import time


def choose(hits):
    # Calc reports both the worksheet and its in-place editor as focused.
    if len(hits) == 2 and {h[0] for h in hits} == {"sheet", "paragraph"}:
        hits = [h for h in hits if h[0] == "paragraph"]
    if len(hits) != 1:
        return None
    return hits[0]


def current():
    import pyatspi as at
    from Xlib import X, display

    d = display.Display()
    root = d.screen().root

    def owner():
        wid = root.get_full_property(d.intern_atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType).value[
            0
        ]
        win = d.create_resource_object("window", wid)
        pid = win.get_full_property(d.intern_atom("_NET_WM_PID"), X.AnyPropertyType).value[0]
        return wid, pid, d.get_input_focus().focus.id, win.get_wm_class()

    identity = owner()
    _, pid, _, classes = identity
    executable = os.path.realpath(f"/proc/{pid}/exe")
    allowed = {
        "/usr/lib/libreoffice/program/soffice.bin": "soffice",
        "/opt/google/chrome/chrome": "Google Chrome",
        "/usr/bin/gedit": "gedit",
        "/usr/bin/nautilus": "org.gnome.Nautilus",
        "/usr/lib/firefox/firefox": "Firefox",
    }
    app = allowed.get(executable)
    if not app:
        return None
    apps = [a for a in at.Registry.getDesktop(0) if a.get_process_id() == pid]
    if len(apps) != 1:
        return None
    windows = [w for w in apps[0] if w.getState().contains(at.STATE_ACTIVE)]
    if len(windows) != 1 or windows[0].getRoleName() != "frame":
        return None
    hits = []
    visited = 0
    deadline = time.monotonic() + 1.8

    def visit(node, path):
        nonlocal visited
        visited += 1
        if visited > 1200 or len(path) > 30 or time.monotonic() > deadline:
            raise TimeoutError
        state = node.getState().contains
        if not state(at.STATE_SHOWING):
            return
        kind = node.getRoleName()
        if kind in {"terminal", "alert", "dialog", "password text", "menu"}:
            raise ValueError
        if state(at.STATE_FOCUSED) and kind not in {"root pane", "frame"}:
            if not all(state(s) for s in (at.STATE_VISIBLE, at.STATE_ENABLED, at.STATE_EDITABLE)):
                raise ValueError
            if kind == "table" and classes[1] == "libreoffice-calc":
                kind = "sheet"
            role = {
                "entry": "AXTextField",
                "text": "AXTextField" if state(at.STATE_SINGLE_LINE) else "AXTextArea",
                "paragraph": "AXTextArea",
                "sheet": "AXTable",
            }.get(kind)
            if not role or (kind == "paragraph" and app != "soffice"):
                raise ValueError
            name = node.name or ""
            if len(name) > 160:
                raise ValueError
            box = list(node.queryComponent().getExtents(at.DESKTOP_COORDS))
            if min(box[2:]) <= 0:
                raise ValueError
            hits.append((kind, role, name, path, box))
        # Never enumerate virtual spreadsheet cells or the entire document.
        if kind in {"table", "sheet", "tree table", "list", "menu bar"}:
            return
        if node.childCount > 128:
            return
        for i in range(node.childCount):
            visit(node[i], path + [i])

    visit(windows[0], [])
    hit = choose(hits)
    if not hit or owner() != identity:
        return None
    _, role, name, _, _ = hit
    stamp = hashlib.sha256(json.dumps([identity, hit]).encode()).hexdigest()
    return dict(app=app, element=dict(role=role, title=name, editable=True), stamp=stamp)


def read():
    signal.alarm(4)
    try:
        return current()
    except Exception:
        return None
    finally:
        signal.alarm(0)
