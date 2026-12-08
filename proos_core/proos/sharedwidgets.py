"""WIDGETS ADDED FOR ALL DASHBOARDS — the box's list, page by page.

Register 1766. Dave, 9 Dec 2026: "whan adding a widget it only adds on the device that you are on at the time it needs
to be like the App shortcuts and ask if it wants just this device or all devices same popup as the app shortcuts".

A dashboard's layout is each screen's own (layouts.py — a phone, an iPad and a wall panel are different shapes). This is
the other half: for each page ("home", or "room_<area>") the widgets that were added for ALL dashboards. Every screen
brings them onto that page of its own layout; where it puts them and what size it shows them is still its own. Taking one
off on any screen takes it off this list, and so off every screen — the App Shortcuts' own behaviour (appfavs).

  { "<page>": [ {"share": "<id>", "id": "<widget kind>", ...what it is pointed at...}, ... ] }

Core does not interpret a widget; it keeps the dashboard's own record, less the things that are one screen's own (its
uid there, its sync mark). An App Shortcut is not taken here — the room's shortcuts list is its road. Never raises.
"""
import json
import os
import re
import secrets
import threading

STORE = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "shared_widgets.json")
MAX = 48                 # a page's list (layouts.MAX_WIDGETS)
MAX_BYTES = 4096         # one widget's record
_PAGE = re.compile(r"^(home|room_[A-Za-z0-9_\-]{1,80})$")
_OWN = ("uid", "sync", "share")      # one screen's own marks — never kept from what a screen sends
_LOCK = threading.Lock()


def _load() -> dict:
    try:
        with open(STORE, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(d) -> None:
    try:
        os.makedirs(os.path.dirname(STORE), exist_ok=True)
        tmp = STORE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(tmp, STORE)
    except Exception:
        pass


def listed(page) -> list:
    if not _PAGE.match(str(page or "")):
        return []
    return [dict(w) for w in (_load().get(str(page)) or []) if isinstance(w, dict) and w.get("share") and w.get("id")]


def add(page, widget) -> dict:
    page = str(page or "")
    if not _PAGE.match(page):
        return {"error": "not a page"}
    if not isinstance(widget, dict) or not widget.get("id"):
        return {"error": "not a widget"}
    if widget.get("id") == "apps":
        return {"error": "an app shortcut is added through the room's shortcuts"}
    w = {k: v for k, v in widget.items() if k not in _OWN}
    try:
        if len(json.dumps(w)) > MAX_BYTES:
            return {"error": "too large"}
    except Exception:
        return {"error": "not a widget"}
    w["share"] = secrets.token_hex(6)
    with _LOCK:
        d = _load()
        d[page] = ([x for x in (d.get(page) or []) if isinstance(x, dict)] + [w])[-MAX:]
        _save(d)
    return {"ok": True, "share": w["share"], "widget": w}


def remove(page, share) -> bool:
    page = str(page or "")
    if not _PAGE.match(page) or not share:
        return False
    with _LOCK:
        d = _load()
        have = d.get(page) or []
        keep = [x for x in have if not (isinstance(x, dict) and x.get("share") == share)]
        if len(keep) == len(have):
            return False
        if keep:
            d[page] = keep
        else:
            d.pop(page, None)
        _save(d)
    return True


def clear() -> None:
    with _LOCK:
        try:
            os.remove(STORE)
        except Exception:
            pass
