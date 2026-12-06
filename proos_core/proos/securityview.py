"""
ProOS Core - the home's security view (register 1717).

Which alarm areas the dashboard shows, and in what order — the INSTALLER's choice, set in Pro (Dave, 6 Dec 2026: "All
areas need a show or hide but areas 4-8 or no zones are hidden by default"; "rearranging to be done by the installer
only so in Pro"). One document for the home:

  { "order": ["alarm_control_panel.x", ...],   # areas in the order they are to stand; any not listed follow
    "show":  [...],                             # shown on purpose (an area with no zones is otherwise left out)
    "hide":  [...] }                            # hidden on purpose

An area in neither list is "automatic": the dashboard's own rule decides (an area with no zones is not shown).
Hide wins over Show. Only alarm areas are kept. Never raises to the caller.
"""
import json
import os

STORE = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "security_view.json")
_MAX = 200


def _ids(v) -> list:
    out = []
    if isinstance(v, list):
        for x in v[:_MAX * 4]:
            if isinstance(x, str) and x.startswith("alarm_control_panel.") and len(x) <= 200 and x not in out:
                out.append(x)
    return out[:_MAX]


def _norm(d) -> dict:
    d = d if isinstance(d, dict) else {}
    hide = _ids(d.get("hide"))
    return {"order": _ids(d.get("order")), "show": [x for x in _ids(d.get("show")) if x not in hide], "hide": hide}


def load() -> dict:
    try:
        with open(STORE, encoding="utf-8") as fh:
            return _norm(json.load(fh))
    except Exception:                                            # noqa: BLE001
        return _norm({})


def save(body) -> dict:
    doc = _norm(body)
    try:
        os.makedirs(os.path.dirname(STORE), exist_ok=True)
        tmp = STORE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        os.replace(tmp, STORE)
    except Exception:                                            # noqa: BLE001
        pass
    return doc
