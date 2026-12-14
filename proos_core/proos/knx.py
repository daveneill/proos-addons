"""ProOS KNX — importing an ETS project into ProOS (register 1988, Dave 14 Dec 2026).

THE SPLIT (Dave 13:01/15:11, design §10): the platform's KNX integration is the bus and the project reader, and since
2026.12.0 it SUGGESTS the entities a project describes (knx/get_entity_suggestions: from actuator channels, existing
configuration and ETS Functions; each with its platform options, first the default, and a ready `knx` config for
knx/create_entity). ProOS does not rebuild that. ProOS adds what the platform leaves to its own panel, which installers
never see: the rooms (an ETS space → a ProOS floor and room, matched to the home's own rooms by name and confirmed), the
per-device Decide when the platform offers more than one platform, "Commanded Only" when nothing reports a state, and
the creation itself — floors, rooms, a device per suggestion in its room, its entity.

Everything here is a pure function of what the platform answered, so it is benched on the parser's own sample projects.
The calls themselves (config flow, file upload, knx/* commands) are done by the caller with its own connection.
"""
from __future__ import annotations

import re

# ETS space types (xknxproject SpaceType values) — which become rooms, which are floors, which are not rooms
ROOM_TYPES = {"Room", "Corridor", "Area"}
FLOOR_TYPES = {"Floor"}
NOT_ROOM = {"DistributionBoard", "Stairway", "Building", "BuildingPart", "Cabinet", "Segment"}

# what a device is, by the platform it is created as — the grouping Health uses (Dave's ruling 3)
TYPE_OF = {"light": "Lighting", "cover": "Blinds", "climate": "Climate", "fan": "Fans & Switches",
           "switch": "Fans & Switches", "sensor": "Sensors & Contacts", "binary_sensor": "Sensors & Contacts",
           "scene": "Scenes"}
TYPE_ORDER = ["Lighting", "Blinds", "Climate", "Fans & Switches", "Sensors & Contacts", "Scenes", "Other"]
# platforms whose device is commanded — they need a state address to be known; a sensor's only address IS its state
COMMANDED = {"light", "cover", "fan", "switch", "climate"}
SOURCE_WORD = {"functions": "Function", "functional_blocks": "Channel", "existing_config": "Existing"}

_STOP = {"the", "room", "rm", "area", "zone", "space"}
_ALIAS = {"bed": "bedroom", "bedrm": "bedroom", "lounge": "living", "family": "family", "living": "living",
          "liv": "living", "kit": "kitchen", "bath": "bathroom", "ens": "ensuite", "wc": "toilet", "ldry": "laundry",
          "gar": "garage", "din": "dining", "study": "study", "office": "office"}


def norm(name: str) -> tuple:
    """A name reduced to its words, for close matching ("Master Bed" ~ "Bedroom", "Living" ~ "Living Room")."""
    words = re.findall(r"[a-z0-9]+", str(name or "").lower())
    out = []
    for w in words:
        if w in _STOP:
            continue
        out.append(_ALIAS.get(w, w))
    return tuple(out)


def spaces(project: dict) -> dict:
    """Every space of the ETS building, by identifier: name, type, the floor above it, the room it belongs to."""
    out = {}

    def walk(node: dict, floor, room):
        typ = node.get("type") or ""
        sid = node.get("identifier")
        this_floor = node.get("name") if typ in FLOOR_TYPES else floor
        this_room = sid if typ in ROOM_TYPES and room is None else room
        out[sid] = {"id": sid, "name": node.get("name") or "", "type": typ, "floor": this_floor,
                    "room": this_room}
        for child in (node.get("spaces") or {}).values():
            walk(child, this_floor, this_room)

    for top in (project.get("locations") or {}).values():
        walk(top, None, None)
    return out


def room_of(sugg: dict, project: dict, sp: dict):
    """The ETS room a suggestion belongs to, or None.
    An ETS Function belongs to its space (the platform puts the space's identifier in group_id); a channel belongs to
    its device, and the device to the space ETS placed it in."""
    gid = str(sugg.get("group_id") or "")
    sid = gid if gid in sp else None
    if sid is None:
        dev = (project.get("devices") or {}).get(gid) or {}
        sid = dev.get("space_id")
    if not sid or sid not in sp:
        return None
    return sp[sid]["room"] or None


def match_room(ets_name: str, areas: list) -> dict:
    """The home's own room for an ETS room: exact (case-blind), then close (same words), else none. Never merged
    without the installer — the caller shows it as a suggestion."""
    low = str(ets_name or "").strip().casefold()
    for a in areas:
        if str(a.get("name") or "").strip().casefold() == low:
            return {"area_id": a.get("area_id"), "name": a.get("name"), "how": "exact"}
    n = set(norm(ets_name))
    best = None
    for a in areas:
        m = set(norm(a.get("name")))
        if n and m and (n <= m or m <= n):
            score = len(n & m)
            if best is None or score > best[0]:
                best = (score, a)
    if best:
        return {"area_id": best[1].get("area_id"), "name": best[1].get("name"), "how": "close"}
    return {"area_id": None, "name": None, "how": "new"}


def _has_state(cfg) -> bool:
    if isinstance(cfg, dict):
        if cfg.get("state"):
            return True
        return any(_has_state(v) for v in cfg.values())
    if isinstance(cfg, list):
        return any(_has_state(v) for v in cfg)
    return False


def plan(suggestions: dict, project: dict, areas: list, floors: list) -> dict:
    """What an import would create, from the platform's suggestions — nothing is created here.
    rooms: each ETS room with its floor and the home's room it matches (exact / close / new); devices: each suggestion
    with its default platform, its options (Decide when more than one), its type, evidence and room."""
    sp = spaces(project)
    rows, used = [], set()
    for s in (suggestions or {}).get("suggestions") or []:
        opts = [p for p in (s.get("platform_options") or []) if p in (s.get("suggestions") or {})]
        if not opts:
            continue
        default = opts[0]
        cfg = (s["suggestions"].get(default) or {}).get("knx") or {}
        rid = room_of(s, project, sp)
        if rid:
            used.add(rid)
        rows.append({
            "id": s.get("id"),
            "name": s.get("suggested_name") or s.get("secondary_info") or s.get("group_name") or "",
            "detail": s.get("secondary_info") or "",
            "group": s.get("group_name") or "",
            "source": SOURCE_WORD.get(s.get("source"), s.get("source") or ""),
            "platform": default,
            "options": opts,
            "decide": len(opts) > 1,
            "type": TYPE_OF.get(default, "Other"),
            "room": rid,
            "commanded_only": default in COMMANDED and not _has_state(cfg),
            "addresses": [g.get("address") for g in (s["suggestions"][default].get("matched_group_addresses") or [])],
            "existing": list(s.get("existing_entity_ids") or []),
        })
    fl_names = {str(f.get("name") or "").casefold(): f.get("floor_id") for f in floors or []}
    rooms = []
    for rid in sorted(used, key=lambda r: (sp[r]["floor"] or "", sp[r]["name"])):
        r = sp[rid]
        m = match_room(r["name"], areas or [])
        fl = r["floor"]
        rooms.append({"id": rid, "name": r["name"], "type": r["type"], "floor": fl,
                      "floor_id": fl_names.get(str(fl or "").casefold()) if fl else None,
                      "match": m, "devices": sum(1 for x in rows if x["room"] == rid)})
    counts = {t: sum(1 for x in rows if x["type"] == t) for t in TYPE_ORDER}
    return {"rooms": rooms, "devices": rows,
            "counts": {k: v for k, v in counts.items() if v},
            "decide": sum(1 for x in rows if x["decide"]),
            "unplaced": sum(1 for x in rows if not x["room"]),
            "already": sum(1 for x in rows if x["existing"]),
            "floors_new": sorted({r["floor"] for r in rooms if r["floor"] and not r["floor_id"]})}


def entity_request(row: dict, sugg: dict, platform: str, device_id: str) -> dict:
    """The knx/create_entity message for one decided suggestion, in the platform's own config (never rewritten)."""
    ps = (sugg.get("suggestions") or {}).get(platform) or {}
    return {"platform": platform,
            "data": {"entity": {"name": None, "device_info": device_id, "entity_category": None},
                     "knx": ps.get("knx") or {}}}


def flow_routing_input() -> dict:
    """The platform's KNX setup answered for a box with no interface yet: routing, the standard multicast group.
    Reading an ETS project needs the KNX connection to exist, not a bus; the interface is chosen later in Pro."""
    return {"individual_address": "0.0.240", "routing_secure": False,
            "multicast_group": "224.0.23.12", "multicast_port": 3671}
