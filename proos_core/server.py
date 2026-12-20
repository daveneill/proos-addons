"""
ProOS Core -- HTTP API.

Stdlib only (http.server), so it runs as a plain script now and drops into an HA
add-on later with no dependency story. The dashboard talks to this instead of
computing device logic itself.

Endpoints:
  GET  /health
  GET  /rooms/<area>/activities      -> generated activities + live verdicts
  POST /rooms/<area>/intent          -> {"activity": "<key>"}  (kicks off async)
  GET  /rooms/<area>/status          -> live run state + transcript

Async model: POST returns immediately with status "reconciling"; the dashboard
polls /status and watches it go reconciling -> achieved | degraded | superseded.

Note: unauthenticated on the LAN for the PoC. Behind an HA add-on it sits on
HA's ingress; for direct exposure add a token check here.
"""
from __future__ import annotations
from proos.live_ha import all_states as _all_states  # register 173: one seam
import json
import os
import re
import sys
import time
import shutil
import socket
import threading
import queue
import datetime
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse, parse_qs, quote

from proos.live_ha import RestHAClient
from proos.controller import RoomController
from proos.monitor import Monitor, check_room
from proos import commands as _commands
from proos import unifinet as _unifinet_mod
from proos import mastore          # ProOS's own state ABOUT Music Assistant
from proos.watcher import Watcher, discover_watches
from proos.music import MusicLayer
from proos.ma import MaCommissioner, MaUnavailable
from proos.ma_ws import MaAuthFailed, MaClient
from proos.credentials import CredentialStore
try:
    from proos import push          # optional: APNs sender (needs proos/push.py)
except Exception as _e:             # a missing/broken push module must NOT stop Core booting
    push = None
    print(f"  push · module unavailable ({_e}); /push disabled", flush=True)
try:
    from proos import proactive as _proactive_mod   # optional: fault -> notify loop
except Exception as _e:
    _proactive_mod = None
    print(f"  proactive · module unavailable ({_e})", flush=True)
_proactive = None
try:
    from proos import ctlbridge as _ctlbridge_mod   # optional: activity verdict publisher
    from proos import netevidence as _netev_mod     # network evidence providers
except Exception as _e:
    _ctlbridge_mod = None
    _netev_mod = None
    print(f"  ctlbridge · module unavailable ({_e})", flush=True)
_ctlbridge = None
try:                                    # the Savant feed (register 629/630)
    from proos import savantfeed as _savantfeed_mod
except Exception:                       # noqa: BLE001
    _savantfeed_mod = None
try:
    from proos import knx as _knx_mod                           # register 1988
except Exception:                                                # noqa: BLE001
    _knx_mod = None


def _savant_start():
    """Open the feed and hand it to the publisher. Idempotent."""
    if _savantfeed_mod is None or _ctlbridge is None:
        return None
    if getattr(_ctlbridge, "feed", None) is not None:
        return _ctlbridge.feed
    try:
        f = _savantfeed_mod.SavantFeed(port=_savantfeed_mod.PORT,
                                       version=CORE_VERSION)
        f.on_savant = _savant_report
        f.start()
        n = _ctlbridge.attach_feed(f)      # primed: every settled room, at once (reg 633)
        print("  savantfeed · primed with %d room verdicts" % n, flush=True)
        return f
    except Exception as _e:                                      # noqa: BLE001
        print("  savantfeed · not started: %s" % _e, flush=True)
        return None


def _savant_stop():
    f = getattr(_ctlbridge, "feed", None) if _ctlbridge is not None else None
    if f is not None:
        try:
            f.stop()
        except Exception:                                        # noqa: BLE001
            pass
        _ctlbridge.feed = None


def _savant_report(zone, key, value):
    """A Savant zone reported (register 630 mirror + register 635 CONTROL).
    First the mirror, always: sensor.proos_savant_<zone> says what Savant
    said. Then, if the installer mapped this zone to a ProOS room and this
    value to a ProOS activity in Pro, FIRE that activity — exactly the plan the
    dashboard would run — unless the room is already in it. This is Dave's
    concept: the Savant remote selects the service (device control off in
    Blueprint), ProOS runs the devices, the ACT line closes the loop."""
    try:
        _ctlbridge.mirror_savant(zone, key, value)
    except Exception:                                            # noqa: BLE001
        pass
    if str(key or "").lower() not in ("service", "state", "activity", "power"):
        return
    hit = _savantfeed_mod.mapped_target(_savantfeed_mod.load_config(), zone, value)
    if not hit:   # 1972: the Blueprint workflow named ProOS's own room id and activity key
        hit = _savantfeed_mod.direct_target(zone, value, _savant_script_exists)
    if not hit:
        return
    area, target = hit
    threading.Thread(target=_savant_fire, args=(zone, value, area, target),
                     daemon=True, name="proos-savant-fire").start()


def _savant_script_exists(eid):
    """1972: the activity a Savant service named is a real ProOS activity on the platform."""
    try:
        return bool((_client.snapshot([eid]) or {}).get(eid))
    except Exception:                                            # noqa: BLE001
        return False


def _savant_fire(zone, value, area, target):
    try:
        # already there? the verdict names the activity key; the target script's
        # key is its tail (script.proos_<area>_<key>). "off" answers tv_off.
        cur = (_ctlbridge._last.get("sensor.proos_activity_%s" % area) or "").strip()
        key = target.split(".", 1)[-1]
        pre = "proos_%s_" % area
        key = key[len(pre):] if key.startswith(pre) else key
        if cur and (cur == key or (cur == "off" and key in ("tv_off", "off", "room_off"))):
            print("  savantfeed · %s reported %s → %s already %s, nothing fired"
                  % (zone, value, area, cur), flush=True)
            return
        steps = None
        try:
            if project:
                steps = project.room_fire_plan(_client, project.load(), area, target)
        except Exception:                                        # noqa: BLE001
            steps = None
        if steps is None:
            steps = get_controller(area).fire_plan(target)
        for st in steps or []:
            try:
                _client.call_service(st["domain"], st["service"], st["entity_id"])
            except Exception as e:                               # noqa: BLE001
                print("  savantfeed · step failed %s: %s" % (st, e), flush=True)
        print("  savantfeed · %s reported %s → fired %s in %s (%d steps)"
              % (zone, value, target, area, len(steps or [])), flush=True)
        if _journal_mod is not None:
            try:
                _journal_mod.emit(area, "savant_fire", {"zone": zone, "value": value,
                                                        "script": target, "steps": len(steps or [])})
            except Exception:                                    # noqa: BLE001
                pass
    except Exception as e:                                       # noqa: BLE001
        print("  savantfeed · fire failed: %s" % e, flush=True)


def _savant_profile_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "savant", "proos_avbridge.xml")



# ── KNX (register 1988) ─────────────────────────────────────────────────────────────────────────────────────────
# The platform's KNX integration is the bus and the project reader, and from 2026.12.0 it suggests the entities a
# project describes. Core drives it for Pro (the platform's panel stays hidden) and adds the rooms, Decide and the
# creation (proos/knx.py). Every write here is one the installer pressed in Pro.
_KNX_PLAN = {}            # the last suggestions Pro was shown, by id — creation uses exactly what was shown


def _knx_entry():
    try:
        rows = _client._req("GET", "/api/config/config_entries/entry") or []
    except Exception:                                            # noqa: BLE001
        return None
    for e in rows:
        if e.get("domain") == "knx":
            return {"entry_id": e.get("entry_id"), "state": e.get("state"), "title": e.get("title"),
                    "disabled": bool(e.get("disabled_by"))}
    return None


def _knx_status():
    out = {"entry": _knx_entry(), "base": None, "error": None}
    if out["entry"] and out["entry"]["state"] == "loaded":
        try:
            out["base"] = _ws_call("knx/get_base_data") or {}
        except Exception as e:                                   # noqa: BLE001
            out["error"] = str(e)[:200]
    try:
        out["platform"] = (_client._req("GET", "/api/config") or {}).get("version")
    except Exception:                                            # noqa: BLE001
        out["platform"] = None
    return out


def _knx_add():
    """Add the platform's KNX connection for a box with no interface yet (routing; the interface comes later)."""
    if _knx_entry():
        return {"ok": True, "words": "KNX is already added."}
    flow = _client._req("POST", "/api/config/config_entries/flow", {"handler": "knx", "show_advanced_options": False}) or {}
    fid = flow.get("flow_id")
    if not fid:
        return {"ok": False, "words": "The platform did not start the KNX setup."}
    step = _client._req("POST", "/api/config/config_entries/flow/%s" % fid, {"connection_type": "routing"}) or {}
    if step.get("step_id") == "routing":
        step = _client._req("POST", "/api/config/config_entries/flow/%s" % fid, _knx_mod.flow_routing_input()) or {}
    if step.get("type") != "create_entry":
        try:
            _client._req("DELETE", "/api/config/config_entries/flow/%s" % fid)
        except Exception:                                        # noqa: BLE001
            pass
        return {"ok": False, "words": "The KNX setup stopped at %s." % (step.get("step_id") or step.get("type") or "?")}
    return {"ok": True, "words": "KNX added."}


def _platform_upload(filename, data):
    """One file into the platform's file_upload (multipart), its file_id back."""
    boundary = "----proos" + os.urandom(8).hex()
    head = ("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n" % (boundary, re.sub(r'["\r\n]', "_", filename or "project.knxproj"))).encode()
    body = head + data + ("\r\n--%s--\r\n" % boundary).encode()
    req = urllib.request.Request(_cfg["base_url"] + "/api/file_upload", data=body, method="POST")
    req.add_header("Authorization", "Bearer " + _cfg["token"])
    req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return (json.loads(resp.read().decode() or "{}") or {}).get("file_id")


def _knx_import(body):
    import base64 as _b64
    st = _knx_entry()
    if not st or st.get("state") != "loaded":
        return {"ok": False, "words": "Add KNX first."}
    try:
        data = _b64.b64decode(str(body.get("data") or ""), validate=False)
    except Exception:                                            # noqa: BLE001
        data = b""
    if not data:
        return {"ok": False, "words": "No project file came with the request."}
    fid = _platform_upload(str(body.get("name") or "project.knxproj"), data)
    if not fid:
        return {"ok": False, "words": "The platform did not take the file."}
    try:
        _ws_call("knx/project_file_process", timeout=120, file_id=fid, password=str(body.get("password") or ""))
    except Exception as e:                                       # noqa: BLE001
        msg = str(e)
        return {"ok": False, "words": "The project couldn't be read%s." % (" — wrong password?" if "assword" in msg else ": " + msg[:160])}
    _KNX_PLAN.clear()
    return {"ok": True, "words": "Project read."}


def _knx_plan():
    sug = _ws_call("knx/get_entity_suggestions", timeout=60) or {}
    proj = _ws_call("knx/get_knx_project", timeout=60) or {}
    areas = _ws_call("config/area_registry/list") or []
    floors = _ws_call("config/floor_registry/list") or []
    _KNX_PLAN.clear()
    for s in sug.get("suggestions") or []:
        _KNX_PLAN[s.get("id")] = s
    p = _knx_mod.plan(sug, proj, areas, floors)
    p["project"] = (proj.get("info") or {}).get("name")
    p["areas"] = [{"area_id": a.get("area_id"), "name": a.get("name")} for a in areas]
    return p


def _knx_create(body):
    """Create what the installer confirmed: floors, rooms, then a device in its room and its entity per suggestion.
    body: {rooms: {ets_room_id: {area_id} | {new: name, floor}}, devices: {suggestion_id: platform | "leave"},
           room_of: {suggestion_id: ets_room_id}}"""
    if not _KNX_PLAN:
        return {"ok": False, "words": "Read the plan again first."}
    floors = {str(f.get("name") or "").casefold(): f.get("floor_id") for f in (_ws_call("config/floor_registry/list") or [])}
    area_for, made = {}, {"floors": 0, "rooms": 0, "devices": 0, "failed": []}
    for rid, choice in (body.get("rooms") or {}).items():
        if choice.get("area_id"):
            area_for[rid] = choice["area_id"]
            continue
        name = str(choice.get("new") or "").strip()
        if not name:
            continue
        fid = None
        fl = str(choice.get("floor") or "").strip()
        if fl:
            fid = floors.get(fl.casefold())
            if not fid:
                fid = (_ws_call("config/floor_registry/create", name=fl) or {}).get("floor_id")
                floors[fl.casefold()] = fid
                made["floors"] += 1
        a = _ws_call("config/area_registry/create", name=name, **({"floor_id": fid} if fid else {})) or {}
        area_for[rid] = a.get("area_id")
        made["rooms"] += 1
    room_of = body.get("room_of") or {}
    for sid, platform in (body.get("devices") or {}).items():
        s = _KNX_PLAN.get(sid)
        if not s or not platform or platform == "leave" or platform not in (s.get("suggestions") or {}):
            continue
        try:
            area = area_for.get(room_of.get(sid))
            dev = _ws_call("knx/create_device", name=str(s.get("suggested_name") or "KNX device"), **({"area_id": area} if area else {})) or {}
            res = _ws_call("knx/create_entity", **_knx_mod.entity_request({}, s, platform, dev.get("id"))) or {}
            if res.get("success") is False or res.get("error_base"):
                made["failed"].append({"id": sid, "words": str(res.get("error_base") or res.get("errors") or "")[:160]})
                continue
            made["devices"] += 1
        except Exception as e:                                   # noqa: BLE001
            made["failed"].append({"id": sid, "words": str(e)[:160]})
    made["ok"] = not made["failed"]
    return made


def _savant_status():
    cfg = _savantfeed_mod.load_config() if _savantfeed_mod else {"enabled": False}
    f = getattr(_ctlbridge, "feed", None) if _ctlbridge is not None else None
    out = {"enabled": bool(cfg.get("enabled")),
           "port": _savantfeed_mod.PORT if _savantfeed_mod else None,
           "listening": False, "connected": False, "clients": 0, "rooms": {},
           "zones": {}, "last_hello": None, "last_ping": None, "ping_age": None,
           "ignored": 0}
    if f is not None:
        out.update(f.status())
    out["profile_shipped"] = os.path.exists(_savant_profile_path())
    out["zone_map"] = cfg.get("zones") or {}
    return out
try:
    from proos import journal as _journal_mod       # event journal + live bus
    from proos import healthmon as _healthmon_mod   # health & drift incidents
except Exception as _e:
    _journal_mod = None
    _healthmon_mod = None
    print(f"  journal/healthmon · module unavailable ({_e})", flush=True)
try:
    from proos import netmap        # optional: auto reachability harvesting
except Exception as _e:
    netmap = None
    print(f"  reachability · netmap unavailable ({_e}); manual reachability only", flush=True)
from proos import sync
try:
    from proos import project     # optional: commissioning project (AV orchestration model)
except Exception as _e:
    project = None
    print(f"  project · module unavailable ({_e}); /project disabled", flush=True)
try:
    from proos import auth
except Exception as _ae:  # noqa: BLE001
    # 5 Oct 2026: FAIL CLOSED. With the auth module missing, every route used to open
    # with no log line — and the remote door puts Core on the internet. Now Core says
    # so at boot and refuses everything except the bare health ping (see _auth).
    auth = None
    print(f"  AUTH MODULE UNAVAILABLE ({_ae}) — every route except /health is refused", flush=True)
try:
    from proos import drivers as _drivers             # our certified drivers, carried by Core (reg 969a)
except Exception:  # noqa: BLE001 — never stop boot
    _drivers = None
try:
    from proos import provision, users, consent, terminal, navconfig, catalog
    from proos import door as _door                     # the remote door (reg 351)
    from proos import roomorder
    from proos import unifi
except Exception:  # optional - missing modules must not stop boot
    provision = users = consent = terminal = navconfig = catalog = None
    _door = None
    roomorder = None
try:
    from proos import remotes as _remotes, remotekeys as _remotekeys   # the ProOS Remote (register 969j)
except Exception:  # noqa: BLE001 — never stop boot
    _remotes = _remotekeys = None
try:
    from proos import layouts as _layouts        # dashboard layouts on the box (register 960)
except Exception:  # noqa: BLE001
    _layouts = None
try:
    from proos import assist as _assist          # Pro Assist AI gateway (optional)
except Exception:  # noqa: BLE001
    _assist = None


def _home_line_ask(prompt):
    """REGISTER 1545: the one short question behind the Home page's written line. The installer's fast model when Pro has
    one set, else the supplier's small one (the same choice as 1531's one-line music reading). No AI set up -> None, quietly."""
    if _assist is None:
        return None
    cfg = _assist.load_config()
    if not (cfg.get("provider") and cfg.get("api_key")):
        return None
    small = (cfg.get("fast_model") or "").strip() or _assist.WORDS_MODELS.get(cfg.get("provider") or "")
    return _assist._one_answer(cfg, prompt, max_tokens=120, quick=True, model=small)


try:
    from proos import homesummary as _hsum
    _hsum.ASK = _home_line_ask                   # WORDS_MODELS / fast_model: see _home_line_ask
except Exception:  # noqa: BLE001
    _hsum = None
try:
    # A TURN IS A JOB (register 466) — it outlives the browser that asked for
    # it, it is watched while it runs, and there is only ever one of it.
    from proos import assistjobs as _assistjobs
except Exception:  # noqa: BLE001
    _assistjobs = None
try:
    from proos import scenephotos as _scenephotos   # per-scene photo store + matching
except Exception:  # noqa: BLE001
    _scenephotos = None
try:
    from proos import roomart as _roomart           # room icon + generated background
except Exception:  # noqa: BLE001
    _roomart = None
try:
    from proos import roomdevices as _roomdevices   # per-room non-AV device commissioning
except Exception:  # noqa: BLE001
    _roomdevices = None
try:
    from proos import visibility as _visibility     # what an installer may see (register 338)
except Exception:  # noqa: BLE001
    _visibility = None
try:
    from proos import appfavs as _appfavs           # house-wide app-shortcut favourites
except Exception:  # noqa: BLE001
    _appfavs = None
try:
    from proos import shortcuts as _shortcuts       # per-room app shortcuts (widget model)
except Exception:  # noqa: BLE001
    _shortcuts = None
try:
    from proos import channels as _channels         # the house's channel lists, confirmed on a TV (register 1049)
except Exception:  # noqa: BLE001
    _channels = None
try:
    from proos import castlinks as _castlinks       # which Cast player is which Shield's other half, installer-linked (register 1059)
except Exception:  # noqa: BLE001
    _castlinks = None
_CH_SENT = {}   # register 1049: (list, channel, device, number) -> when ProOS SENT it — Confirm needs a send first
try:
    from proos import avrzones as _avrzones         # brand-agnostic AVR zone detection
except Exception:  # noqa: BLE001
    _avrzones = None
try:
    from proos import appart as _appart   # app tile artwork (shipped pack + Tech Tools uploads)
except Exception:  # noqa: BLE001
    _appart = None
try:
    from proos import appctl as _appctl   # room app launching (multi-source)
except Exception:  # noqa: BLE001
    _appctl = None
_ASSIST_HOME_NAME = ""   # cached HA location name for the assist system prompt
try:
    from proos import proauth
except Exception:  # optional - installer login must not stop boot
    proauth = None


# ── The speaker music service's two readings (register 748) ─────────────────────────────
_SPM_TZ = {"name": None}


def _speaker_net_info():
    """The Supervisor's network report — where the box's own address is read from."""
    try:
        from proos import sysadmin as _sa
        return _sa._info("/network/info") or {}
    except Exception:                                            # noqa: BLE001
        return {}


def _home_time_zone():
    """The home's time zone as the platform holds it (Settings › System › General) — sent to the music
    service so its home page greets the right time of day (register 746: "Good evening" at 5:39 am)."""
    if not _SPM_TZ["name"]:
        try:
            _SPM_TZ["name"] = (_client._req("GET", "/api/config") or {}).get("time_zone") or None
        except Exception:                                        # noqa: BLE001
            return None
    return _SPM_TZ["name"]


_controllers: dict[str, RoomController] = {}
_state_version = 0  # bumps on any project/activity change; clients poll /health

def _read_core_version():
    try:
        import re as _re
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "config.yaml")) as _f:
            m = _re.search(r'^version:\s*"([^"]+)"', _f.read(), _re.M)
        return m.group(1) if m else "dev"
    except Exception:                                        # noqa: BLE001
        return "dev"

CORE_VERSION = _read_core_version()
# ── WHO IS ASKING, AND WHAT MAY THEY SEE (register 338) ──────────────────────
# Dave's model: the Developer/Tech mirrors everything; the installer sees only
# what is published to them (certified per Core's catalog, or published by
# Tech); a homeowner has no commissioning surface. Until 338 every room door
# was tech-only, so an installer opened a commissioned room and was told it
# held no AV at all. Now the doors open to installers with the SAME gate the
# Integrations page applies, and an installer's save can never drop what
# they were not shown (visibility.unveil).
def _project_caller(u):
    """'tech' | 'installer' | None. Asks the one tier answer (users.tier_of,
    register 721): a Developer has every Tech door, so both open as 'tech'."""
    if not u or not users:
        return None
    t = users.tier_of(u)
    if t in ("developer", "tech"):
        return "tech"
    if t == "installer":
        return "installer"
    return None


def _installer_gate():
    """is_visible(domain) from Core's catalog + the published list — the
    rule Pro's _catVisible applies on Integrations. No catalog module →
    nothing is visible (fail closed)."""
    if not _visibility:
        return lambda dom: False
    doc = catalog.load() if catalog else {}
    pub = catalog.load_published() if catalog else []
    return _visibility.gate_from_catalog(doc, pub)


def _platform_resolver():
    """entity_id → platform, from the live registry, read once per request."""
    cache = {}

    def _read():
        if "_ents" not in cache:
            try:
                cache["_ents"] = {e.get("entity_id"): (e.get("platform") or "")
                                  for e in (_client.entity_registry() or [])}
            except Exception:
                cache["_ents"] = {}
        return cache["_ents"]

    return lambda eid: _read().get(eid, "")


def _veil_for(u, project_doc):
    """The project as this caller may see it."""
    if _project_caller(u) == "installer" and _visibility:
        return _visibility.veil(project_doc, _installer_gate(), _platform_resolver())
    return project_doc


def _bump_state():
    global _state_version
    _state_version += 1
    return _state_version


# ── Dashboard push channel ──
_dash_lock = threading.Lock()
_dash_clients = {}
_dash_pub_version = 0
_dash_seen_ever = 0      # screens that have EVER registered since boot

def _dash_get(device, name=None):
    global _dash_seen_ever
    c = _dash_clients.get(device)
    if c is None:
        c = {"name": name or device, "version": None, "last_seen": time.time(), "q": queue.Queue()}
        _dash_clients[device] = c
        _dash_seen_ever += 1
        print("  [dash] screen registered: %s (%s)" % (name or device, device), flush=True)
    elif name:
        c["name"] = name
    return c

def _dash_publish():
    global _dash_pub_version
    with _dash_lock:
        _dash_pub_version += 1
        v = _dash_pub_version
        targets = list(_dash_clients.values())
    for c in targets:
        try:
            c["q"].put_nowait(v)
        except Exception:
            pass
    return v

def _prepare_entry_for(display_eid):
    """{data, options} for the display's config entry via HA diagnostics —
    the same fetch /project/prepare does inline, shared with healthmon's
    preparation-posture incidents (2 Aug: prepare failures must reach the
    installer as OPEN ALARMS, never sit waiting in a tab). None = unknown,
    never failure."""
    try:
        eid = _client.resolve_config_entry(display_eid)
        if not eid:
            return None
        diag = _client._req("GET",
                            "/api/diagnostics/config_entry/%s" % eid)

        def _find(node, depth=0):
            if depth > 6 or not isinstance(node, dict):
                return None
            if (isinstance(node.get("options"), dict)
                    and isinstance(node.get("data"), dict)
                    and "entry_id" in node):
                return node
            for v in node.values():
                got = _find(v, depth + 1)
                if got:
                    return got
            return None

        found = _find(diag)
        if found:
            return {"data": found.get("data") or {},
                    "options": found.get("options") or {}}
    except Exception:                                            # noqa: BLE001
        pass
    return None


def _shortcut_from_device(body):
    """Pro's add and the dashboard's press-and-hold build a shortcut THE SAME WAY (register 1045): the device's platform
    from the registry, then only what the device itself has — its own entry gives the launch token (the Apple TV's exact
    app name, the Shield's package). Returns (shortcut, error)."""
    sc, err = _shortcuts.from_request(_client, body)
    if err:
        return None, err
    _ent, _why = _shortcuts.offered(
        _shortcuts.device_apps(_client, sc["target"], platform=sc.get("platform"),
                               android_held=_atv_held(sc["target"])), sc["app"])
    if _why:
        return None, _why
    if _ent and not ((body or {}).get("token") or "").strip():
        sc["token"] = _ent["token"]
    return sc, None


def _cast_devices():
    """REGISTER 1059: every Android TV box and Cast player, read from the registry, with the installer's links."""
    try:
        return _castlinks.devices(_client.entity_registry() or [], _client.device_registry() or [], _client.all_states() or [])
    except Exception:                                            # noqa: BLE001
        return {"boxes": [], "cast_players": []}


def _channel_tuners():
    """REGISTER 1049: the TVs whose integration ProOS can send a channel number to (today: the Samsung driver's own
    channel command), with their names — offered as Used By. Read from the registry, never named by hand."""
    out = []
    try:
        names = {}
        for st in (_client.all_states() or []):
            names[st.get("entity_id")] = (st.get("attributes") or {}).get("friendly_name") or st.get("entity_id")
        for e in (_client.entity_registry() or []):
            eid = e.get("entity_id") or ""
            if eid.startswith("media_player.") and e.get("platform") == "samsungtv_smart" and not e.get("disabled_by"):
                out.append({"entity_id": eid, "name": names.get(eid, eid), "platform": "samsungtv_smart",
                            "list": _channels.list_for_device(eid) if _channels else None})
    except Exception:                                            # noqa: BLE001
        pass
    return out


_FAVS_FOLDED = {"done": False}


def _fold_old_favourites():
    """Once: the old house-wide favourites file becomes part of each room's App Shortcuts (register 1045)."""
    if _FAVS_FOLDED["done"] or not (_appfavs and _shortcuts):
        return None
    _FAVS_FOLDED["done"] = True
    old = _appfavs.legacy()
    if not old:
        return None
    res = _shortcuts.fold_legacy(old, lambda area, f: _shortcut_from_device({"app": f["app"], "target": f["device"]}))
    if not res["failed"]:
        _appfavs.retire_legacy()
    else:
        print("[ProOS] favourites fold: %d added, %d could not be built (kept in the old file): %s"
              % (len(res["added"]), len(res["failed"]), res["failed"]), flush=True)
    return res


def _dash_ping(kind, data=""):
    """Lightweight named ping to every connected dashboard over the SAME SSE
    queue as publish versions (spec 2 Aug: a favourite added/removed on one
    panel took up to the 30s poll to appear elsewhere — the live wire already
    exists, so change events ride it and the poll becomes the fallback).
    Ints stay 'refresh' events; (kind, data) tuples become named events."""
    with _dash_lock:
        targets = list(_dash_clients.values())
    for c in targets:
        try:
            c["q"].put_nowait((str(kind), str(data)))
        except Exception:                                        # noqa: BLE001
            pass
    # REGISTER 1046: Pro listens on the live bus, not the dashboards' queue — so a room's apps changed on any dashboard
    # (or in Pro) are said there too, and Pro's App Shortcuts card re-reads that room at once (Dave 28 Oct: "pro needs a
    # full close app and open to show").
    if str(kind) in ("appfavs", "channels") and _journal_mod is not None:
        try:
            _journal_mod.publish({"kind": "shortcuts" if str(kind) == "appfavs" else "channels", "area": str(data), "ts": time.time()})
        except Exception:                                        # noqa: BLE001
            pass


def _dash_ack(device, version, name=None):
    with _dash_lock:
        c = _dash_get(device, name)
        try:
            c["version"] = int(version)
        except Exception:
            pass
        c["last_seen"] = time.time()

def _dash_snapshot():
    now = time.time()
    with _dash_lock:
        v = _dash_pub_version
        out = [{"device": d, "name": c["name"], "version": c["version"],
                "acked": c["version"] == v, "online": (now - c["last_seen"]) < 45,
                # age lets Pro say "seen 4m ago" instead of just "offline",
                # which is the difference between a diagnosis and a dead end
                "seen_ago": int(now - c["last_seen"])}
               for d, c in _dash_clients.items()]
        # a screen that has never connected is a different problem from one
        # that connected and dropped — keep the count so Pro can tell them apart
        ever = _dash_seen_ever
        for d in [d for d, c in _dash_clients.items() if now - c["last_seen"] > 600]:
            _dash_clients.pop(d, None)
    return {"version": v, "clients": out, "seen_ever": ever,
            "core_time": int(now)}
_monitor: Monitor | None = None
_watcher: Watcher | None = None
_music: MusicLayer | None = None
_unifi_layer = None  # proos.unifi.UnifiLayer — native Protect integration owner
_ma: "MaCommissioner | None" = None
_ma_tap = None       # proos.ma_tap.MaTap — the Developer's event recorder
_ha_mcp = None       # proos.ha_mcp.HaMcp — the mirror's toolset for Assist
_ha_mcp_at = 0.0     # last failed discovery (cooldown, no hammering)
# REGISTER 1252 — THE MIRROR SAYS WHETHER IT IS THERE (Dave, 8 Nov: Assist "far from being able to fix an issue … it
# wanted to send to installer"). Measured on his box: both fix jobs asked for the platform's tools 3–4 times and got none
# — Assist itself, asked to load them, listed no ha_ tool at all. Why lived only in a print to Core's log. Now it is kept,
# served (/assist/mirror) and handed to Assist, so it says the true blocker instead of "loaded".
_ha_mcp_state = {"connected": False, "why": "not tried yet", "at": 0.0, "tools": 0, "read_only": 0}
_client = None
_door_installed: dict = {}                          # what the boot install reported (reg 351)


def _mcp_client():
    """The HA MCP mirror for Assist (Dave, 16 Aug 2026: "our Assist
    should be using the HA MCP, same as you"). Discovered lazily from
    the Supervisor's own add-on records and remembered; a failed
    discovery retries on a 5-minute cooldown; Assist without the mirror
    is simply Assist as before (fail-open)."""
    global _ha_mcp, _ha_mcp_at
    if _ha_mcp is not None:
        return _ha_mcp
    now = time.time()
    if now - _ha_mcp_at < 300:
        return None
    _ha_mcp_at = now
    try:
        from proos import ha_mcp as _hm
        _ha_mcp = _hm.discover(lambda p: _sv("GET", p))
        _ha_mcp.tools()
        _c = _ha_mcp.census or {}
        # THE BOX STATES WHAT IT WAS TOLD (B step 1, 18 Aug 2026). The tier
        # line rides the server's own annotations, so the counts of what it
        # actually publishes are the evidence for where that line falls —
        # printed, never assumed. destructive_stated = 0 means the server
        # vouches for nothing, and installers keep reads only.
        print("  assist · HA MCP mirror connected (%d tools · read-only "
              "stated on %d, marked read-only %d · destructiveness stated "
              "on %d, safe acts %d)"
              % (_c.get("tools", 0), _c.get("read_only_stated", 0),
                 _c.get("read_only", 0), _c.get("destructive_stated", 0),
                 _c.get("safe_acts", 0)), flush=True)
        if not _c.get("read_only_stated"):
            print("  assist · the MCP server states NO readOnly hints — "
                  "every mirror tool is treated as an act (fail closed)",
                  flush=True)
        if not _c.get("destructive_stated"):
            print("  assist · the MCP server states NO destructive hints — "
                  "installer/tech keep READS ONLY; no allow-list is "
                  "invented here", flush=True)
        _ha_mcp_state.update(connected=bool(_c.get("tools")), at=now, tools=int(_c.get("tools") or 0),
                             read_only=int(_c.get("read_only") or 0),
                             why="" if _c.get("tools") else "the platform's MCP server answered but listed no tools")
        if _c.get("tools"):
            _ha_mcp_state["down_since"] = None
    except Exception as e:                                       # noqa: BLE001
        print("  assist · HA MCP mirror not available: %s" % e, flush=True)
        _ha_mcp = None
        _ha_mcp_state.update(connected=False, at=now, tools=0, read_only=0, why=str(e)[:400])
        if not _ha_mcp_state.get("down_since"):
            _ha_mcp_state["down_since"] = now
    try:
        if _assist is not None:
            _assist.MIRROR_STATE = dict(_ha_mcp_state)
    except Exception:                                            # noqa: BLE001
        pass
    return _ha_mcp


# ── ASSIST SPEAKS IN THE ROOM (Dave, 16 Aug 2026: "if using assist I
# could type my questions and it could respond through the audio in the
# room that I am in — and disable it in the room settings if not
# required"). The room context already rides every chat turn
# (assistWhere); this gives the reply a voice through the room's
# COMMITTED speaker, using the box's OWN speech engine — a reading
# (first tts.* entity), never a hardcoded engine name. Every no is
# SAID with its reason, and the claim is SENT, never "played"
# (commanded-state law).
_TTS_TTL = 600           # engine reading refresh; a new engine appears
                         # within this window
_SPEAK_CAP = 1000        # chars spoken before the safety stop (see _speak_trim)
_SPEAK_SLACK = 200       # a reply only just over is spoken WHOLE rather than
                         # announced as cut for the sake of a few words
_SPEAK_LEAD_MIN = 200    # a lead paragraph shorter than this is not an answer
                         # on its own, so the sentence rule handles it instead
_SPEAK_TAIL = " — the rest is on screen."
_tts_cache = {"ts": 0.0, "engine": None}


def _speak_plain(msg):
    """WHAT A SPEAKER IS GIVEN IS SPEECH, NEVER MARKDOWN (register 970uu).

    Dave, 24 Oct 08:32, the Office's new room microphone: "replys but says asterix asterix its pronuncing these".
    The screens render **bold** and strip it before THEY speak (dashboard _speakPlain); the box's own spoken road —
    a room's speaker answering a room microphone — handed the answer to the speech engine as written, so the voice
    read the stars aloud. The same whitelist as the dashboard's: code fences, inline code, bold/italic markers,
    heading hashes and list bullets come off; the words stay."""
    s = str(msg or "")
    s = re.sub(r"```[\s\S]*?```", " ", s)
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_]+)__", r"\1", s)
    s = re.sub(r"(^|[\s(])\*([^*\n]+)\*", r"\1\2", s)
    s = re.sub(r"(?m)^\s*#+\s*", "", s)
    s = re.sub(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+", "", s)
    s = s.replace("**", "").replace("*", "")
    return re.sub(r"[ \t]+", " ", s).strip()


def _speak_trim(msg):
    """WHAT THE HOME SAYS OUT LOUD, AND WHERE IT STOPS.

    Register 483. Dave: "quite often on a long response it stops mid way and
    says rest is on screen." Two faults, and knowledge/speaking.md names the
    first one itself -- it tells Assist that "a question gets a proper,
    helpful answer at natural length", and the speech path then guillotined
    that answer at 400 characters, IN THE MIDDLE OF A SENTENCE.

    Returns (spoken, cut).
      1. within the ceiling PLUS SLACK -> spoken whole, nothing announced. A
         reply only just over is not worth interrupting a person for.
      2. otherwise, if the LEAD PARAGRAPH is a real answer on its own and
         fits, that is what is said. Assist leads with the answer and follows
         with detail; detail is what a screen is for.
      3. otherwise the last SENTENCE END before the ceiling. A spoken answer
         never stops mid-sentence.
      4. and only when there is no sentence end to stop at does it fall back
         to a word boundary, exactly as it always did.
    """
    msg = _speak_plain(msg)          # 970uu: speech, never markdown — every spoken road passes here
    room = _SPEAK_CAP + _SPEAK_SLACK
    if len(msg) <= room:
        return msg, False
    lead = msg.split("\n\n", 1)[0].strip()
    if _SPEAK_LEAD_MIN <= len(lead) <= room and len(lead) < len(msg):
        return lead + _SPEAK_TAIL, True
    head = msg[:_SPEAK_CAP]
    at = max(head.rfind(e) for e in (". ", "! ", "? ", ".\n", "!\n", "?\n",
                                     '." ', '!" ', '?" '))
    if at > _SPEAK_CAP // 3:
        return head[:at + 1].strip() + _SPEAK_TAIL, True
    return head.rsplit(" ", 1)[0] + _SPEAK_TAIL, True


# THE PRODUCT'S VOICE IS A CHOICE, NOT AN ACCIDENT (Dave, 16 Aug 2026:
# "I would want to select a default voice for ProOS" — measured the same
# hour: TWO speech engines on his box, and Core grabbed whichever
# enumerated first). The installer's chosen engine + voice persist here;
# the engines themselves are READ from the box and a chosen engine the
# box no longer has falls back to first-found — and /voice/status SAYS
# the fallback happened.
_VOICE_PATH = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"),
                           "voice.json")

# ── THE PROOS VOICE (register 514, 19 Sep 2026) ─────────────────────────────
# Dave, after months of hearing a voice nobody chose: "Josh has a personality, a
# british voice... I don't plan on any dropdown for a voice, it will be preset."
#
# WHAT WAS ACTUALLY WRONG, read from his own box's /voice/status before a line
# was written:  engine tts.home_assistant_cloud, chosen_missing false, and
#
#     "voice": null,  "language": null
#
# The engine was right all along. NOTHING HAD EVER BEEN CHOSEN, so the cloud
# spoke with its own default -- an Australian female -- and that is the voice
# this product has had since the day it first spoke. Not a fallback to a bad
# engine, not a lost setting: an empty one, and nothing in the product was
# capable of noticing, because "no voice chosen" was a silent, valid state.
#
# So the product names its own voice, the way it names its blue. en-GB is not
# decoration: this box's voice list comes back en-AU (the box's own language),
# and register 345 proved a voice is applied ONLY when the call names its
# language too. Ryan is British. The two travel together or he does not speak.
PROOS_VOICE_ENGINE = "tts.home_assistant_cloud"
PROOS_VOICE = "RyanNeural||chat"       # British male, conversational, not newsreader
PROOS_VOICE_LANG = "en-GB"
# LOCAL BRITISH FIRST, RYAN WHEN THE CLOUD IS THERE (register 933). Dave, 9 Oct
# (register 729, answer 5): "local British first, Ryan fallback". Only the Ryan
# half had been built: on the G-Flip, with no cloud, Core took the first engine
# it found -- Google Translate -- and Dave heard it on 18 Oct ("its not the voice
# I was using on the home unit"). He chose the local voice that morning from
# three played through the Office speaker: Piper's Northern English Male. Our
# own voice, the same local and cloud, is a later decision (Dave, 18 Oct).
PROOS_LOCAL_VOICE_ENGINE = "tts.piper"
PROOS_LOCAL_VOICE = "en_GB-northern_english_male-medium"
PROOS_LOCAL_VOICE_LANG = "en_GB"
PROOS_VOICES = ((PROOS_LOCAL_VOICE_ENGINE, PROOS_LOCAL_VOICE, PROOS_LOCAL_VOICE_LANG),
                (PROOS_VOICE_ENGINE, PROOS_VOICE, PROOS_VOICE_LANG))
# A free translation engine is never the product's voice, on any box, chosen or not.
NEVER_SPEAKS = ("tts.google_translate",)


def _speakable(engines):
    return [e for e in (engines or []) if not str(e).startswith(NEVER_SPEAKS)]


def _connect_engine():
    """The ProOS Voice engine from ProOS Connect (register 969u) — or None until Connect has approved this box,
    the voice is set up there, and the platform has the engine."""
    try:
        from proos import connectvoice as _cvm
        return _cvm.engine()
    except Exception:                                            # noqa: BLE001
        return None


def _voice_load():
    try:
        with open(_VOICE_PATH, encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:                                            # noqa: BLE001
        return {}


def _voice_save(s):
    with open(_VOICE_PATH, "w", encoding="utf-8") as fh:
        json.dump(s, fh)
    return s


def _tts_engines():
    """Every speech engine on the box (tts.* entities), cached on the TTL
    so a speak never pays a full-state read per turn. A failed read
    serves the last known answer rather than inventing one."""
    now = time.time()
    if now - _tts_cache["ts"] < _TTS_TTL and _tts_cache.get("engines"):
        return _tts_cache["engines"]
    try:
        engines = [str(s.get("entity_id"))
                   for s in (_all_states(_client) or [])
                   if str(s.get("entity_id") or "").startswith("tts.")]
    except Exception:                                            # noqa: BLE001
        return _tts_cache.get("engines") or []
    _tts_cache.update({"ts": now, "engines": engines})
    return engines


def _tts_engine():
    """The engine that SPEAKS: the installer's chosen engine when the box
    still has it, else the first found (the old behaviour, kept as the
    honest fallback — reported by /voice/status, never silent)."""
    engines = _speakable(_tts_engines())        # register 933: Google Translate never
    # THE ONE PROOS VOICE (register 969u, Dave 21 Oct: "lock in one voice as our ProOS voice not jumping
    # around"). Once ProOS Connect has approved this box and the platform has the ProOS Voice engine, Ryan is
    # the voice — before any saved choice, before the local voice. Until then the order below is unchanged.
    _cv = _connect_engine()
    if _cv and _cv not in engines:
        # 969u addendum, seen on the G-Flip 21 Oct 11:54: the platform had just added tts.proos_voice but Core's
        # engine list was up to ten minutes old, so Piper kept speaking after Dave approved the box. A ProOS voice
        # the list has not seen yet is a reason to read the list again, once.
        _tts_cache["ts"] = 0.0
        engines = _speakable(_tts_engines())
    if _cv and _cv in engines:
        return _cv
    chosen = _voice_load().get("engine")
    if chosen and chosen in engines:
        return chosen
    # THE PRODUCT'S OWN ENGINES BEFORE WHATEVER ENUMERATED FIRST -- the local
    # voice, then the cloud's Ryan (register 933). Anything else is still the
    # last resort, and /voice/status still says so.
    for _pe, _pv, _pl in PROOS_VOICES:
        if _pe in engines:
            return _pe
    return engines[0] if engines else None


def _tts_voices(eng):
    """The engine's voices, read from the ENGINE ITSELF — its own voices
    API, probed across the box's language and the common English locales.
    Returns (voices, language, why): the language is the one the voices
    were REPORTED for, and it travels with a chosen voice (register 345)."""
    if not eng:
        return [], None, "no speech engine on the box"
    langs = []
    try:
        _l = (_client._req("GET", "/api/config") or {}).get("language")
        if _l:
            langs.append(_l)
    except Exception:                                            # noqa: BLE001
        pass
    for _l2 in ("en-AU", "en-US", "en-GB", "en"):
        if _l2 not in langs:
            langs.append(_l2)
    last = None
    for _l2 in langs:
        try:
            _res = _ws_call("tts/engine/voices", engine_id=eng, language=_l2) or {}
            _vv = _res.get("voices") or []
            if _vv:
                return _vv, _l2, None
        except Exception as _e:                                  # noqa: BLE001
            last = str(_e)[:150]
    return [], None, ("the engine lists no voices" + ((" — " + last) if last else ""))


def _voice_choice():
    """The product's voice as it must be SPOKEN: (engine, voice, language).

    6 Sep 2026 (register 345), proven on Dave's box with four test
    sentences through the Office Sonos: the engine applies a voice ONLY
    when the call also names the voice's language; a voice sent alone is
    ignored and the engine's default speaks. Core had sent the voice alone
    since 16 Aug, so "Darren" was Annette every time. The language is
    saved with the choice; a record from before this (voice, no language)
    is healed here by reading the engine — once — and saved back."""
    vs = _voice_load()
    eng = _tts_engine()
    if eng and eng == _connect_engine():          # register 969u: Ryan, named with his language
        from proos import connectvoice as _cvm
        return eng, _cvm.VOICE_NAME, _cvm.VOICE_LANG
    voice = vs.get("voice")
    if not (voice and vs.get("engine") == eng):
        # NOTHING CHOSEN IS NO LONGER SILENCE. This returned (engine, None,
        # None) and the engine's own default spoke -- which is the whole defect
        # register 514 exists for. The product has a voice; when its engine is
        # the one speaking, that is the voice, and no site has to have been set
        # up correctly for a ProOS to sound like a ProOS.
        for _pe, _pv, _pl in PROOS_VOICES:      # register 933: the local voice or Ryan
            if eng == _pe:
                return eng, _pv, _pl
        return eng, None, None
    lang = vs.get("language")
    if not lang:
        _vv, lang, _why = _tts_voices(eng)
        if lang and any((v.get("voice_id") or v.get("id")) == voice for v in _vv if isinstance(v, dict)):
            vs["language"] = lang
            try:
                _voice_save(vs)
            except Exception:                                    # noqa: BLE001
                pass
        else:
            return eng, None, None      # a voice the engine does not offer is no choice
    return eng, voice, lang


def _assist_room_rec(aid):
    try:
        for key, rec in ((project.load() or {}).get("areas") or {}).items():
            if rec and (key == aid or rec.get("area_id") == aid):
                return rec
    except Exception:                                            # noqa: BLE001
        pass
    return None


def _assist_speak(where, reply, whole=True):
    """Speak the reply in the caller's room, or say exactly why not. Said WHOLE (register 1290, Dave 10 Nov 21:09:
    "Everything in full everywhere"); whole=False keeps the old safety-stop trim for any caller that asks for it."""
    out = {"sent": False}
    aid = (where or {}).get("area_id")
    if not aid:
        out["why"] = "no room context"
        return out
    if not str(reply or "").strip():
        out["why"] = "nothing to say"
        return out
    rec = _assist_room_rec(aid)
    if not rec or not rec.get("committed"):
        out["why"] = "room not commissioned"
        return out
    if rec.get("assist_voice") is False:
        out["why"] = "voice replies are off for this room"
        return out
    spk = next((e for e in (rec.get("audio") or []) if e), None)
    if not spk:
        out["why"] = "no saved speaker in this room"
        return out
    eng = _tts_engine()
    if not eng:
        out["why"] = "no speech engine on the box"
        return out
    msg, _was_cut = (_speak_plain(reply), False) if whole else _speak_trim(reply)
    if _was_cut:
        out["cut"] = True
    data = {"media_player_entity_id": spk, "message": msg}
    # The chosen DEFAULT VOICE rides the call WITH ITS LANGUAGE — only with
    # its own engine (a voice belongs to the engine that offers it; sending
    # it to a fallback engine would be an invented capability). Without the
    # language the engine ignores the voice (register 345, proven on the box).
    _eng, _voice, _lang = _voice_choice()
    if _voice and _lang:
        data["options"] = {"voice": _voice}
        data["language"] = _lang
        out["voice"] = _voice
        out["language"] = _lang
    # THE ROOM'S VOICE VOLUME (registers 970xx, 970zz): the commissioned room's audio endpoint (spk, above — the
    # record's committed "audio", never a TV or streamer) speaks at the room's level, by what the speaker reports it
    # can do: announce (extra.volume; music untouched) · swap (set, speak, put back) · none (its own level, said).
    _vol, _how, _before = None, None, None
    try:
        from proos import roommic as _rmic
        _vol = _rmic.voice_volume(rec)
        if _vol:
            _plat = next((e.get("platform") for e in (_client.entity_registry() or [])
                          if e.get("entity_id") == spk), None)
            _st = (_client.snapshot([spk]) or {}).get(spk) or {}
            _how = _rmic.method_for(_plat, (_st.get("attributes") or {}).get("supported_features"))
            if _how == "swap":
                _before = (_st.get("attributes") or {}).get("volume_level")
            elif _how is None:
                out["volume_ignored"] = "this speaker cannot set a volume — it speaks at its own level"
                _vol = None
    except Exception:                                            # noqa: BLE001
        _vol, _how = None, None
    try:
        if _vol and _how == "announce":
            _client.call_service("media_player", "play_media", spk, {
                "media_content_id": _rmic.tts_media_id(eng, msg, data.get("language"), data.get("options")),
                "media_content_type": "music", "announce": True, "extra": {"volume": _vol}})
            out["volume"], out["volume_how"] = _vol, "announce"
        elif _vol and _how == "swap":
            _audio_s = None
            try:
                _ct, _au, _ = _glass_voice_audio(reply)            # the same words, voice and engine — measured
                _audio_s = _rmic.audio_seconds(_ct, _au)
            except Exception:                                    # noqa: BLE001
                _audio_s = None
            _client.call_service("media_player", "volume_set", spk, {"volume_level": _vol / 100.0})
            _client.call_service("tts", "speak", eng, data)
            out["volume"], out["volume_how"] = _vol, "swap"
            _after = _rmic.restore_after_s(_audio_s, len(msg.split()))

            def _vol_of(e):
                try:
                    return ((((_client.snapshot([e]) or {}).get(e) or {}).get("attributes") or {})
                            .get("volume_level"))
                except Exception:                                # noqa: BLE001
                    return None

            def _restore():
                res = _rmic.restore_volume(
                    _vol_of, lambda e, v: _client.call_service("media_player", "volume_set", e, {"volume_level": v}),
                    spk, _before, _vol / 100.0, _after)
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit(aid, "voice_volume_restore", res)
                    except Exception:                            # noqa: BLE001
                        pass
            threading.Thread(target=_restore, daemon=True).start()
        else:
            _client.call_service("tts", "speak", eng, data)
    except Exception as e:                                       # noqa: BLE001
        out["why"] = str(e)[:200]
        if _how == "swap" and isinstance(_before, (int, float)):  # never leave a speaker at the voice level
            try:
                _client.call_service("media_player", "volume_set", spk, {"volume_level": _before})
            except Exception:                                    # noqa: BLE001
                pass
        return out
    # STAGE 2a (register 256): the room in the reply is the home's live
    # name; the record's copy only when the registry cannot be read.
    try:
        _an = {a.get("area_id"): a.get("name")
               for a in (_client.area_registry() or [])}
    except Exception:                                            # noqa: BLE001
        _an = {}
    out.update({"sent": True, "via": spk, "engine": eng,
                "room": _an.get(aid) or rec.get("name") or aid})
    return out


def _room_voice_volume_view(rec):
    """The room's voice volume, and how its audio endpoint reaches it (registers 970xx, 970zz). A room that is not
    commissioned, or has no audio endpoint, has none."""
    from proos import roommic as _rmic
    spk = _rmic.audio_endpoint(rec)
    how = None
    if spk:
        try:
            plat = next((e.get("platform") for e in (_client.entity_registry() or [])
                         if e.get("entity_id") == spk), None)
            st = (_client.snapshot([spk]) or {}).get(spk) or {}
            how = _rmic.method_for(plat, (st.get("attributes") or {}).get("supported_features"))
        except Exception:                                        # noqa: BLE001
            how = None
    return {"voice_volume": _rmic.voice_volume(rec), "voice_volume_set": "voice_volume" in (rec or {}),
            "voice_volume_default": _rmic.VOLUME_DEFAULT, "voice_endpoint": spk,
            "voice_volume_how": how, "voice_volume_ok": bool(spk) and how is not None,
            "committed": bool((rec or {}).get("committed"))}


def _mic_reopen(speaker, mic, where, spoke=None):
    """A question went out through the room speaker: open the room mic again once the speaker has finished
    (register 970vv; proos/roommic.py says why and how). Runs on its own thread; journals what it saw."""
    from proos import roommic as _rmic
    try:
        _rmic.ensure_silence(os.path.join(_HA_CONFIG_DIR, "www"))
    except Exception:                                            # noqa: BLE001
        pass

    def _state(eid):
        try:
            return str(((_client.snapshot([eid]) or {}).get(eid) or {}).get("state") or "")
        except Exception:                                        # noqa: BLE001
            return ""

    def _start(m):
        _client.call_service("assist_satellite", "start_conversation", m,
                             {"start_media_id": _rmic.SILENCE_URL, "preannounce": False})

    res = _rmic.reopen(_state, _start, mic, until=(spoke or {}).get("until"))
    res["speaker"] = speaker
    for _k in ("say_s", "audio_s"):
        if (spoke or {}).get(_k) is not None:
            res[_k] = spoke[_k]
    if _journal_mod is not None:
        try:
            _journal_mod.emit((where or {}).get("area_id") or "site", "mic_reopen", res)
        except Exception:                                        # noqa: BLE001
            pass
    return res


# ── THE VOICE IS MADE WHILE THE ANSWER IS STILL BEING WRITTEN (register 487) ─
# Dave: "it does something then voice comes like 10 seconds later saying what it
# did." Four hops ran AFTER the whole turn had finished: the page posted the
# text, Core asked the engine to render a file, Core downloaded it, the page
# played it. Now Core starts the render the moment it knows the answer's first
# sentence -- which, on the direct path, is the moment it acts -- and this holds
# the result until the page asks for it a heartbeat later.
#
# SMALL AND SHORT-LIVED ON PURPOSE. It is a head start, not a store: a handful
# of entries, a couple of minutes, and the words are gone. A miss is simply the
# old behaviour, so nothing here can make an answer fail -- only arrive later.
_SPEAK_TTL = 180
_SPEAK_KEEP = 8
_speak_cache = {}                 # text -> (ts, ctype, bytes, out)
_speak_inflight = {}              # text -> threading.Event
_speak_lock = threading.Lock()


def _speak_sweep(now):
    dead = [k for k, v in _speak_cache.items() if now - v[0] > _SPEAK_TTL]
    for k in dead:
        _speak_cache.pop(k, None)
    while len(_speak_cache) > _SPEAK_KEEP:
        _speak_cache.pop(min(_speak_cache, key=lambda k: _speak_cache[k][0]), None)


def _speak_render(text):
    """Make the audio and keep it. Never raises: a head start that failed is
    the old path, not a broken answer."""
    ev = None
    try:
        ctype, data, out = _glass_voice_audio(text)
    except Exception:                                            # noqa: BLE001
        ctype, data, out = None, None, {}
    with _speak_lock:
        _speak_cache[text] = (time.time(), ctype, data, out)
        _speak_sweep(time.time())
        ev = _speak_inflight.pop(text, None)
    if ev:
        ev.set()


def _speak_prerender(text):
    """Start it, in the background, and return at once. Called by Assist the
    instant it knows what it is going to say."""
    t = str(text or "").strip()
    if not t:
        return
    with _speak_lock:
        if t in _speak_cache or t in _speak_inflight:
            return                     # already made, or already being made
        _speak_inflight[t] = threading.Event()
    threading.Thread(target=_speak_render, args=(t,), daemon=True).start()


def _speak_take(text, wait=6.0):
    """The audio for this sentence: from the head start if there is one, or by
    making it now. Returns (ctype, bytes, early, out) or raises ConnectionError.

    `out` is the engine/voice/language testimony the journal has recorded since
    register 346 -- it rides through the cache, because a head start must not
    cost the record."""
    t = str(text or "").strip()
    with _speak_lock:
        hit = _speak_cache.get(t)
        ev = _speak_inflight.get(t)
    if hit is None and ev is not None:
        ev.wait(wait)                  # it is already being made -- do not make it twice
        with _speak_lock:
            hit = _speak_cache.get(t)
    if hit is not None:
        _ts, ctype, data, out = hit
        if data:
            return ctype, data, True, out
        # A head start that FAILED is not an answer. Fall through and let the
        # real call fail with its own reason, so the page is told the truth.
        with _speak_lock:
            _speak_cache.pop(t, None)
    ctype, data, out = _glass_voice_audio(t)
    return ctype, data, False, out


# HAND ASSIST THE HOME'S VOICE. Core cannot be imported by assist.py (assist.py
# is imported by Core), so the renderer goes the other way: Assist is given the
# one function it needs and knows nothing else about speech. If the module is
# not loaded, nothing is handed over and every turn is exactly what it was.
if _assist is not None and hasattr(_assist, "set_prerender"):
    _assist.set_prerender(_speak_prerender)


def _glass_voice_audio(text, whole=True):   # 1290: whole by default
    """THE HOME'S VOICE FOR A SCREEN (register 346). The same engine, voice
    and language the room speaker uses (_voice_choice) make the audio for a
    phone or panel: the platform's own tts_get_url makes the file, Core
    fetches it and hands the bytes to the page. Returns (ctype, bytes, out)
    or raises ConnectionError with a plain sentence. Nothing is invented: no
    engine → no audio, said."""
    eng, voice, lang = _voice_choice()
    if not eng:
        raise ConnectionError("no speech engine on the box")
    msg = str(text or "").strip()
    if not msg:
        raise ConnectionError("nothing to say")
    msg, cut = (_speak_plain(msg), False) if whole else _speak_trim(msg)
    body = {"engine_id": eng, "message": msg}
    if voice and lang:
        body["language"] = lang
        body["options"] = {"voice": voice}
    try:
        got = _client._req("POST", "/api/tts_get_url", body) or {}
    except Exception as e:                                       # noqa: BLE001
        raise ConnectionError("the home's voice engine refused: %s" % str(e)[:160])
    path = got.get("path") or ""
    if not path:
        raise ConnectionError("the home's voice engine made no audio")
    req = urllib.request.Request(_cfg["base_url"] + path, method="GET")
    req.add_header("Authorization", "Bearer " + _cfg["token"])
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            ctype = resp.headers.get("Content-Type") or "audio/mpeg"
            data = resp.read()
    except Exception as e:                                       # noqa: BLE001
        raise ConnectionError("the home's voice audio could not be fetched: %s" % str(e)[:160])
    if not data:
        raise ConnectionError("the home's voice engine made no audio")
    return ctype, data, {"engine": eng, "voice": voice, "language": lang,
                         "cut": cut, "words": len(msg.split())}


def _assist_journal_turn(user, res):
    """CORE stamps every Assist turn that used tools into the service
    journal (16 Aug 2026 — Dave: "how do I know it's checking?"). The
    glass used to POST this record after the fact, so it existed only if
    the Pro app remembered to write it and said only the acts; now the
    box's own record carries reads AND acts, attributed to the verified
    caller, targets in DATA so the glass speaks names (register 118).
    A turn that used no tools journals nothing — silence is not work."""
    try:
        trace = (res or {}).get("trace") or []
        if not trace or _journal_mod is None:
            return
        reads, acts = [], []
        for t in trace:
            rec = {"tool": t.get("tool")}
            if t.get("target"):
                rec["target"] = t.get("target")
            if t.get("error"):
                rec["error"] = True
            (acts if t.get("kind") == "act" else reads).append(rec)
        _journal_mod.emit("service", "assist_turn", {
            "by": (user or {}).get("name") or (user or {}).get("id") or "?",
            "reads": reads, "acts": acts})
    except Exception:                                            # noqa: BLE001
        pass                         # the record must never break the reply
    _outcome_watch(user, (res or {}).get("actions") or [], (res or {}).get("heard") or "")   # register 1179
_ha_stream = None    # Stage 1: the live HA event stream (proos.ha_stream)
_cfg: dict | None = None


def _ws_call(msg_type, **fields):
    """Adapter: run one HA websocket command over Core's supervisor
    connection. Passed into provision/users so they stay decoupled.

    THE CHOKE POINT FOR REGISTRY WRITES (19 Aug 2026, register 242).
    Assist, project and provision all rename, create and delete registry
    entries through this one adapter. The platform WILL announce each of
    them on the event stream, but a caller reading in the same millisecond
    would be handed the list from before its own write. Bumping here makes
    our own change invalidate our own cache immediately, without waiting to
    be told about it. A /list is a READ and must not bump — it would defeat
    the whole thing on the very sweep it is meant to spare.
    """
    from proos.ha_ws import ws_command
    if "_registry/" in msg_type and not msg_type.endswith("/list"):
        try:
            from proos.live_ha import registry_written
            registry_written()
        except Exception:                                        # noqa: BLE001
            pass
    return ws_command(_cfg["base_url"], _cfg["token"], msg_type, **fields)


def _platform_get_bytes(path):
    """(content type, bytes) of one of the platform's own HTTP views, e.g. its signed
    Protect thumbnail proxy, fetched with Core's own platform connection (register 696)."""
    req = urllib.request.Request(_cfg["base_url"] + path, method="GET")
    req.add_header("Authorization", "Bearer " + _cfg["token"])
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.headers.get("Content-Type") or "image/jpeg", resp.read()


# ── A ROOM PHOTO MADE TO FIT A SCREEN (register 969w) ────────────────────────────────────────────────────────────
# Measured through ProOS Connect, 21 Oct 13:24: one visit sent Dave's phone 55 MB, most of it room photos at full size
# (2.5–2.9 MB each, the same one up to five times). The platform keeps the photo; Core shrinks it with libjpeg-turbo
# (the same tool the camera pictures use, register 696) and keeps a handful in memory. Nothing is stored on disk.
_PHOTO_PATH = re.compile(r"^photo/([0-9a-f]{32})$")
_WEATHER_STD = {}                 # 970a: the last weather pass (proos/weatherstd.py)

def _pictures_in_use(first):
    """REGISTER 1745 — the pictures this home's rooms and scenes already wear, for a picture editor's opening row
    (scenephotos.in_use). No reading is an empty list, never an error."""
    try:
        if not _scenephotos:
            return []
        try:
            areas = _client.area_registry() or []
        except Exception:                                        # noqa: BLE001
            areas = []
        return _scenephotos.in_use(areas, _scenephotos.load(), first)
    except Exception:                                            # noqa: BLE001
        return []


_PHOTO_KEEP = 160                 # plumbing: photos kept in memory. 1624: both apps now ask at home too, in four sizes
                                  # (320 · 640 · 1280 · whole); 13 photos on Dave's box is 52 — 40 churned. About 18 MB at the most.
_photo_cache = {}                 # (image id, long side) -> (ts, content type, bytes)
_photo_lock = threading.Lock()


def _room_photo(image_id, long_side):
    """(content type, bytes) — the platform's uploaded image, its long side brought down to about long_side."""
    key = (image_id, long_side)
    with _photo_lock:
        hit = _photo_cache.get(key)
    if hit:
        return hit[1], hit[2]
    ctype, raw = _platform_get_bytes("/api/image/serve/%s/original" % image_id)
    data = raw
    try:
        from proos import protectmedia as _pm
        if "jpeg" in (ctype or "").lower() or raw[:2] == b"\xff\xd8":
            data = _pm.shrink(raw, keep=long_side, above=long_side + 200)
            ctype = "image/jpeg"
        else:
            # Read on the G-Flip through Connect, 21 Oct 13:50: the room photos are PNG, 1536 × 1024, 2.7 MB each — the
            # weight is the format, not the size. ffmpeg (already in Core's image for camera Talk, register 700) makes a
            # JPEG that fits; without it, or on any failure, the photo goes as it is.
            data, ctype = _photo_as_jpeg(raw, long_side) or (raw, ctype)
    except Exception:                                            # noqa: BLE001
        data = raw
    with _photo_lock:
        _photo_cache[key] = (time.time(), ctype, data)
        while len(_photo_cache) > _PHOTO_KEEP:
            _photo_cache.pop(min(_photo_cache, key=lambda k: _photo_cache[k][0]), None)
    return ctype, data


def _photo_as_jpeg(raw, long_side):
    """(jpeg bytes, "image/jpeg") — any picture ffmpeg can read, its long side no bigger than long_side — or None."""
    import shutil as _sh
    import subprocess
    ff = _sh.which("ffmpeg")
    if not ff or not raw:
        return None
    try:
        scale = ("scale='if(gt(iw,ih),min(%d,iw),-2)':'if(gt(iw,ih),-2,min(%d,ih))'" % (long_side, long_side))
        out = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-vf", scale,
                              "-q:v", "4", "-frames:v", "1", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                             input=raw, capture_output=True, timeout=20, check=True).stdout
        return (out, "image/jpeg") if out and out[:2] == b"\xff\xd8" and len(out) < len(raw) else None
    except Exception:                                            # noqa: BLE001
        return None


def _reload_entry(entry_id):
    """Reload a config entry via HA's REST endpoint -- the proven path (the same
    one the app's Reload button uses). The WS 'config_entries/reload' command is
    not reliably available to Core over its connection."""
    try:
        _client._req("POST", "/api/config/config_entries/entry/%s/reload" % entry_id)
        print("[watcher] recovery: reloaded entry %s" % entry_id, flush=True)
        return True
    except Exception as e:
        print("[watcher] recovery reload failed for %s: %s" % (entry_id, e), flush=True)
        return False


def _remove_native_integration(domain):
    """Installer 'remove & re-add': delete every HA config entry for a domain.
    Runs on Core's Supervisor token, so an installer with no Home Assistant
    access can reset a certified integration straight from the ProOS panel.
    Returns the list of removed entry_ids."""
    # REGISTER 448: the WebSocket call (live_ha.config_entries), not the REST
    # index that answers a Supervisor-token caller with an empty list — so
    # "remove & re-add" removed nothing and reported success. The removal is
    # READ BACK: an entry still listed afterwards is reported, not counted.
    try:
        entries = _client.config_entries(domain) or []
    except Exception as e:
        raise RuntimeError("could not list config entries: %s" % e)
    removed, still = [], []
    for e in entries:
        if e.get("domain") == domain:
            eid = e.get("entry_id")
            _client._req("DELETE", "/api/config/config_entries/entry/%s" % eid)
            removed.append(eid)
    if removed:
        try:
            after = {e.get("entry_id") for e in (_client.config_entries(domain) or [])}
        except Exception:  # noqa: BLE001
            after = set()
        still = [e for e in removed if e in after]
        if still:
            raise RuntimeError("removed %d, but the platform still lists: %s"
                               % (len(removed) - len(still), ", ".join(still)))
    return removed


def _entity_to_entry(entity):
    """Resolve entity_id -> config_entry_id via HA's registries (the same loader
    discover_watches uses -- REST-backed, works from Core)."""
    try:
        from proos import netmap
        _e, _d, entities = netmap.load_registries(_HA_STORAGE_DIR, _client)
        for e in entities:
            if e.get("entity_id") == entity:
                return e.get("config_entry_id")
    except Exception as e:
        print("[watcher] entity->entry resolve failed for %s: %s" % (entity, e), flush=True)
    return None


_RECOVERY_CFG_PATH = os.environ.get("PROOS_RECOVERY_CFG", "/data/recovery_config.json")


def _unifi_poe_ports():
    """UniFi PoE port control switches from the entity registry (switch.<sw>_port_<n>, platform
    'unifi'), each with an enabled flag. HA registers these DISABLED by default; ProOS enables
    the one a device needs on demand so the installer never touches Home Assistant."""
    out = []
    try:
        for e in (_client.entity_registry() or []):
            eid = e.get("entity_id") or ""
            if e.get("platform") == "unifi" and eid.startswith("switch.") and "_port_" in eid:
                out.append({"entity_id": eid,
                            "name": e.get("name") or e.get("original_name") or eid,
                            "enabled": not e.get("disabled_by")})
    except Exception as _e:
        print("[unifi] poe port list failed: %s" % _e, flush=True)
    out.sort(key=lambda x: x["entity_id"])
    return out

def _recovery_cfg_read():
    """Installer-assigned recovery overrides {entity: {method, plug, off_time, tier}}."""
    try:
        with open(_RECOVERY_CFG_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def _recovery_cfg_write(d):
    tmp = _RECOVERY_CFG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, _RECOVERY_CFG_PATH)


def _power_cycle(entity, rec):
    """Watcher recovery action (SMART-PLUG): cut the device's power at its plug,
    wait, then restore it. For faults a config-entry reload can't fix -- e.g. a
    Samsung TV whose connection server wedges (ms.channel.unauthorized) until the
    TV is physically rebooted. Uses homeassistant.turn_off/on so the plug can be a
    switch, light, or any switchable entity.

    REGISTER 446: the most physical act in the product was the least confirmed
    — "done" the moment the platform accepted the call. Now the plug is READ
    BACK after each half: off must read off before the wait starts, on must
    read on before this returns True. A half that does not read back is not
    True, and the log says which half and what the plug read."""
    plug = (rec or {}).get("plug")
    if not plug:
        print("[watcher] recovery: power_cycle for %s has no plug configured" % entity, flush=True)
        return False
    off_time = max(5, min(int((rec or {}).get("off_time", 25)), 120))
    return _cycle(entity, plug, "homeassistant", off_time, "power")


def _poe_cycle(entity, rec):
    """Watcher recovery action (UniFi PoE): cut power to the device's PoE switch PORT, wait,
    then restore it -- a hard reboot for a PoE-powered device (AP, camera, a streamer on a PoE
    splitter) with no smart plug. Targets the UniFi PoE port switch entity
    (switch.<switch>_port_<n>_poe). Shorter default off-time than a mains plug: a few seconds
    with no power forces the device to reboot when the port comes back. Read back both
    halves (register 446), as _power_cycle."""
    sw = (rec or {}).get("poe_switch") or (rec or {}).get("plug")
    if not sw:
        print("[watcher] recovery: poe_cycle for %s has no PoE switch configured" % entity, flush=True)
        return False
    off_time = max(3, min(int((rec or {}).get("off_time", 8)), 60))
    return _cycle(entity, sw, "switch", off_time, "PoE")


def _cycle(entity, target, domain, off_time, word):
    """Cut, read back off, wait, restore, read back on. True only when both
    halves were read back from the platform."""
    from proos import readback as _rb
    try:
        _client.call_service(domain, "turn_off", target)
        rb = _rb.confirm(_client, target, _rb.state_is("off"))
        print("[watcher] recovery: %s off for %s via %s (%ds) — %s" % (
            word, entity, target, off_time,
            "read back off" if rb["confirmed"] else
            ("NOT read back: plug reads %s" % rb.get("state") if rb["confirmed"] is False
             else rb.get("note"))), flush=True)
        if not rb["confirmed"]:
            return False
        time.sleep(off_time)
        _client.call_service(domain, "turn_on", target)
        rb = _rb.confirm(_client, target, _rb.state_is("on"))
        print("[watcher] recovery: %s restored for %s via %s — %s" % (
            word, entity, target,
            "read back on" if rb["confirmed"] else
            ("NOT read back: plug reads %s" % rb.get("state") if rb["confirmed"] is False
             else rb.get("note"))), flush=True)
        return bool(rb["confirmed"])
    except Exception as e:  # noqa: BLE001
        print("[watcher] recovery: %s_cycle failed for %s: %s" % (word.lower(), entity, e), flush=True)
        return False


def _reload_integration(entity, action, rec=None):
    """Watcher recovery executor. Dispatches on the action string:
      reload_integration -- restart the wedged config entry (never touches the device).
      power_cycle        -- cut and restore the device's smart plug (for faults a
                            reload can't fix; needs a plug assigned via pro.html)."""
    if action == "power_cycle":
        return _power_cycle(entity, rec or {})
    if action == "poe_cycle":
        return _poe_cycle(entity, rec or {})
    if action == "assist":
        # REGISTER 450 (Dave, 14 Sep 2026): Fix and auto-heal HAND THE FAULT
        # TO ASSIST — no scripted ladder. True only when the device itself
        # read back alive after Assist's turn.
        # REGISTER 1164: the watcher's AUTOMATIC hand-over — once per device per day (Fix in Pro is not this path).
        if not _health_auto_on():                                # register 1335: paused in Pro
            print("[watcher] recovery: %s — automatic hand-over to Assist is paused in Pro; left on Health" % entity,
                  flush=True)
            return False
        if not _autofix_mod.allowed(entity):
            print("[watcher] recovery: %s was already handed to Assist automatically in the last 24 h — "
                  "left on Health for the installer (Fix in Pro still hands it over)" % entity, flush=True)
            return False
        return bool(_hand_to_assist(entity).get("recovered"))
    if action != "reload_integration":
        return False
    entry_id = _entity_to_entry(entity)
    if not entry_id:
        print("[watcher] recovery: no config entry for %s" % entity, flush=True)
        return False
    if not _reload_entry(entry_id):
        return False
    # REGISTER 450: a reload is "done" only when the DEVICE reads back alive —
    # the reload call returning is not the device coming back (13 Sep: dozens
    # of "reloaded entry" lines, every one followed by nothing).
    from proos import readback as _rb
    rb = _rb.confirm(_client, entity, lambda r: str(r.get("state") or "").lower()
                     not in ("unavailable", "unknown", ""), wait=30)
    print("[watcher] recovery: reload of %s — %s" % (
        entity, _rb.words(rb, "device back")), flush=True)
    return bool(rb.get("confirmed"))
def _one_answer(rep, home_only=False):
    """REGISTER 689 (Dave, 6 Oct 2026): "can the incident cards for everything … it even
    says 1 Open Alarm then you go to it and it says all is okay". The header is the
    WATCHER'S OWN answer — each watched device's state, read from the platform — and
    ProOS's incident list no longer overrides it with an alarm count. (This replaces the
    5 Oct "one Health answer" fold, register 680.) Incidents are still written to the
    Master Log as they happen; `open_alarms` stays in the payload for any reader that
    asks, and is shown nowhere."""
    rep = dict(rep or {})
    try:
        incs = _healthmon_mod.incidents() if _healthmon_mod is not None else None
        if incs is not None and home_only:
            incs = _healthmon_mod.for_audience(incs, _healthmon_mod.AUD_HOME)
    except Exception:                                            # noqa: BLE001
        incs = None
    rep["open_alarms"] = None if incs is None else len(incs)
    # REGISTER 926 item 5: an ACKNOWLEDGED card is still a fault, listed and counted, but it no longer asks for
    # attention — the headline counts only what nobody has acknowledged, and names the acknowledged ones separately.
    acked = [] if incs is None else [i for i in incs if isinstance(i, dict) and i.get("acknowledged")]
    if incs is not None:
        incs = [i for i in incs if not (isinstance(i, dict) and i.get("acknowledged"))]
    # REGISTER 897 (seen on the box 16 Oct; Dave 12:31 "A"): Pro's Home now lists these same incidents under Needs
    # Attention (stage 3, the approved catalogue), and the headline above them read "All Systems Normal" over a critical
    # card. 689's complaint was the header and the page disagreeing; so is this. The header now says what the page lists:
    # a calm watcher with open incidents is "1 Thing Needs Attention" / "N Things Need Attention", the watcher's own
    # words kept as `watcher_headline`. A device fault the watcher reads still leads in its own words.
    hero = dict(rep.get("hero") or {})
    # REGISTER 914 (Dave 17 Oct: "card advises … need attention but then you click on it and everything reads normal"):
    # the hero NAMES what it counts — each open incident's own title — so the card can say them and Pro can send the
    # tap to the page that lists them. Empty when nothing is open; absent when the incident list could not be read.
    if hero and incs is not None:
        hero["things"] = [str(i.get("title")) for i in incs if isinstance(i, dict) and i.get("title")]
        hero["acknowledged"] = [str(i.get("title")) for i in acked if i.get("title")]
        rep["hero"] = hero
    if acked and not incs and hero and hero.get("tone") in ("calm", None):
        # nothing new to look at, but the house is not "normal": it carries faults someone has acknowledged
        hero["watcher_headline"] = hero.get("headline")
        hero["headline"] = ("1 Acknowledged Fault" if len(acked) == 1 else "%d Acknowledged Faults" % len(acked))
        hero["sub"] = "Seen: " + " · ".join(hero["acknowledged"])
        hero["tone"] = "noticing"
        rep["hero"] = hero
        if rep.get("summary") == "All Systems Normal":
            rep["summary"] = hero["headline"]
    if incs and hero and hero.get("tone") in ("calm", None):
        hero["watcher_headline"] = hero.get("headline")
        hero["headline"] = ("1 Thing Needs Attention" if len(incs) == 1
                            else "%d Things Need Attention" % len(incs))
        hero["tone"] = "attention"
        rep["hero"] = hero
        if rep.get("summary") == "All Systems Normal":
            rep["summary"] = hero["headline"]
    return rep


from proos import autofix as _autofix_mod   # register 1164: the automatic AI hand-over, once per device per day
from proos import outcome as _outcome_mod   # register 1179: the person who asked is told how it turned out


def _outcome_rooms():
    """[(area id, name)] — the commissioned rooms, as the room journals and the project name them."""
    try:
        return [(aid, (rec or {}).get("name") or aid)
                for aid, rec in ((project.load() if project else {}) or {}).get("areas", {}).items()]
    except Exception:                                            # noqa: BLE001
        return []


def _outcome_watch(user, acts, words=""):
    """REGISTER 1179: an Assist turn that started something in a room — watch that room's own verdict."""
    try:
        _outcome_mod.watch(user or {}, acts or [], words or "", _outcome_rooms())
    except Exception:                                            # noqa: BLE001
        pass


def _outcome_phones(user_id):
    """The notify services of THIS person's ProOS iPhone/iPad app registrations (the platform's own store, as
    _alert_recipients reads it) — empty when none, never everyone's."""
    try:
        with open(_HA_STORAGE_ENTRIES) as f:
            store = json.load(f)
    except Exception:                                            # noqa: BLE001
        return []
    out = []
    for e in (store.get("data") or {}).get("entries", []) or []:
        d = e.get("data") or {}
        if (e.get("domain") == "mobile_app" and d.get("user_id") == user_id and d.get("device_name")
                and str(d.get("app_id") or "").startswith(_PUSH_APP_PREFIX)):
            out.append("mobile_app_" + _slug_ha(d["device_name"]))
    return sorted(set(out))


_health_handed: set = set()     # register 1180: Health problems already offered to Assist in this run (by id)


def _health_auto_on():
    """REGISTER 1335: Health may hand problems to Assist by itself (Pro › Assist AI switch; on unless switched off)."""
    try:
        return bool(_assist.health_auto()) if (_assist is not None and hasattr(_assist, "health_auto")) else True
    except Exception:                                            # noqa: BLE001
        return True


def _health_to_assist(inc):
    """REGISTER 1180: one Health problem handed to Assist (the 14 Sep road: diagnose and fix as a Developer session
    does), as the engine, in its own session; the reply is journalled where Pro's Master Log shows it."""
    cfg = (_assist.load_config() if (_assist is not None and hasattr(_assist, "load_config")) else {})
    if _assist is None or not (cfg.get("provider") and cfg.get("api_key")):
        print("  [health→assist] Assist is not configured — %s stays on Health" % inc.get("title"), flush=True)
        return None
    try:
        if _healthmon_mod is not None and hasattr(_healthmon_mod, "_mark_healing") and inc.get("id"):
            _healthmon_mod._mark_healing(inc["id"], time.time())       # the card says ProOS is on it (register 347)
    except Exception:                                            # noqa: BLE001
        pass
    print("  [health→assist] handing over: %s" % inc.get("title"), flush=True)
    try:
        res = _assist.chat(_client, _ws_call, project, dict(_ENGINE_USER), _autofix_mod.health_brief(inc),
                           session="engine:health:%s" % (inc.get("id") or _autofix_mod.health_subject(inc)),
                           home_name=_ASSIST_HOME_NAME, ma=_ma, where=None, awareness=_assist_awareness(),
                           mcp=_mcp_client(),
                           on_runner=lambda r: setattr(r, "opened_tools",
                                                       set(getattr(r, "opened_tools", None) or ())
                                                       | {"diagnostics", "platform"}))
    except Exception as e:                                       # noqa: BLE001
        print("  [health→assist] Assist could not take %s: %s" % (inc.get("title"), e), flush=True)
        return None
    try:
        _assist_journal_turn(dict(_ENGINE_USER), res)
    except Exception:                                            # noqa: BLE001
        pass
    reply = str((res or {}).get("reply") or (res or {}).get("error") or "").strip()
    try:
        if _journal_mod is not None:
            _journal_mod.emit(inc.get("slug") or "site", "assist_repair",
                              {"id": inc.get("id"), "kind": inc.get("kind"), "title": inc.get("title"),
                               "subject": inc.get("subject"), "reply": reply[:1200],
                               "acts": [a.get("tool") for a in ((res or {}).get("actions") or [])][:20]})
    except Exception:                                            # noqa: BLE001
        pass
    print("  [health→assist] %s — %s" % (inc.get("title"), reply[:240].replace("\n", " ")), flush=True)
    return res


def _health_assist_loop():
    """REGISTER 1180 — the audit's item 2 (Dave 22:29 "Just go"): every new Health problem that is something broken in
    the running home (autofix.AUTO_KINDS) is handed to Assist automatically, once per subject per day (the 2 Nov rule,
    shared with the watcher's road, so the same device is never handed over twice). Commissioning choices and
    look-and-confirm checks keep their buttons in Pro."""
    time.sleep(60)
    while True:
        try:
            for inc in ((_healthmon_mod.incidents() if _healthmon_mod is not None else []) or []):
                iid = inc.get("id") or "%s:%s" % (inc.get("kind"), inc.get("subject"))
                if inc.get("kind") not in _autofix_mod.AUTO_KINDS or iid in _health_handed:
                    continue
                if not _health_auto_on():                        # register 1335: paused in Pro — not marked handed,
                    continue                                     # so switching it back on offers it then
                _health_handed.add(iid)
                subj = _autofix_mod.health_subject(inc)
                if not _autofix_mod.allowed(subj):
                    print("  [health→assist] %s was already handed to Assist in the last 24 h — left on Health"
                          % (inc.get("title") or subj), flush=True)
                    continue
                threading.Thread(target=_health_to_assist, args=(dict(inc),), name="proos-health-assist",
                                 daemon=True).start()
        except Exception as e:                                   # noqa: BLE001
            print("  [health→assist] check failed: %s" % e, flush=True)
        time.sleep(15)


def _repairs_loop():
    """REGISTER 1326 (plan D18): Health's open faults kept on the platform's Repairs list, through the door."""
    from proos import repairspush as _rp
    pusher = _rp.Pusher()
    time.sleep(45)
    while True:
        try:
            if _healthmon_mod is not None and pusher.tick(_client, _healthmon_mod.incidents() or []):
                print("  [repairs] the platform's Repairs list now matches Health", flush=True)
        except Exception as e:                                   # noqa: BLE001
            print("  [repairs] push failed: %s" % e, flush=True)
        time.sleep(30)


def _outcome_loop():
    """REGISTER 1179: decide the watched requests from the rooms' own records; a failure the conversation did not
    pick up goes to the phone of the person who asked (Dave 22:29 "Just go" — the audit's item 1: their own failed
    request, even though it is a warning)."""
    time.sleep(10)
    while True:
        try:
            done = _outcome_mod.check(lambda rid, since: (_journal_mod.read(rid, limit=200, since=since)
                                                         if _journal_mod is not None else []))
            for p in done:
                try:
                    if _journal_mod is not None:
                        _journal_mod.emit(p["rooms"][0][0], "assist_outcome",
                                          {"result": p["result"], "said": p["said"], "by": p.get("who")})
                except Exception:                                # noqa: BLE001
                    pass
                print("  [outcome] %s for %s: %s" % (p["result"], p.get("who") or "?", p["said"]), flush=True)
            for p in _outcome_mod.due():
                phones = _outcome_phones(p.get("user"))
                for svc in phones:
                    try:
                        _client._req("POST", "/api/services/notify/%s" % svc,
                                     {"title": "ProOS", "message": p["said"]})
                    except Exception:                            # noqa: BLE001
                        continue
                print("  [outcome] told %s's phone (%d device(s)): %s" % (p.get("who") or "?", len(phones), p["said"]),
                      flush=True)
        except Exception as e:                                   # noqa: BLE001
            print("  [outcome] check failed: %s" % e, flush=True)
        time.sleep(5)

_ENGINE_USER = {"id": "proos-engine", "name": "ProOS", "is_owner": True, "tech": True,
                "engine": True}


def _binding_for(entity):
    """(bound_entity, record) — the installer's recovery binding for this
    entity, or for another entity of the SAME platform device. (None, None)."""
    cfg = _recovery_cfg_read() or {}
    if entity in cfg:
        return entity, cfg[entity]
    try:
        reg = _client.entity_registry() or []
        dev = next((e.get("device_id") for e in reg if e.get("entity_id") == entity), None)
        if dev:
            for e in reg:
                if e.get("device_id") == dev and e.get("entity_id") in cfg:
                    return e["entity_id"], cfg[e["entity_id"]]
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _clear_unconfirmed_card(entity):
    if _healthmon_mod is None:
        return
    try:
        for inc in list(_healthmon_mod.incidents() or []):
            if inc.get("kind") == "unconfirmed" and inc.get("subject") == entity:
                _healthmon_mod._clear(inc.get("id"))
    except Exception:                                            # noqa: BLE001
        pass


def _journal_confirm(entity, answer, who, detail):
    try:
        from proos import journal as _j
        _j.emit("site", "device_confirm", {"entity": entity, "answer": answer, "by": who,
                                           "detail": detail})
    except Exception:                                            # noqa: BLE001
        pass
    print("  [confirm] %s: %s (by %s) — %s" % (entity, answer, who, detail), flush=True)


def _confirm_run(entity, answer, who):
    """PLAN A3. 'test': with the person's consent, send the device ONE command (the
    platform's own turn_on for its domain) and read its own answer back — its switch
    port gaining a link, or its state leaving the one it was stuck in — then put it
    back as it was. An answer means it is there: its no-link reading in that state is
    recorded as normal for THIS device. No answer — or 'not_working' — hands it to
    Assist (or, with Assist off, the installer's bound recovery), which reads back."""
    rt_item = None
    try:
        rt_item = next((i for i in (_watcher.report() or {}).get("items") or []
                        if i.get("entity") == entity), None)
    except Exception:                                            # noqa: BLE001
        rt_item = None
    before = ((rt_item or {}).get("unconfirmed") or {}).get("state") or (rt_item or {}).get("state")
    answered = False
    if answer == "test":
        dom = entity.split(".", 1)[0]
        try:
            _client.call_service(dom, "turn_on", entity)
        except Exception as e:                                   # noqa: BLE001
            print("  [confirm] %s: turn_on failed: %s" % (entity, e), flush=True)
        from proos import readback as _rb
        deadline = time.time() + float(getattr(_rb, "WAIT_BOOT", 60)) + _PORT_TTL
        while time.time() < deadline and not answered:
            time.sleep(3)
            try:
                port = _watcher._port_of(entity) or {}
                st = (_client.snapshot([entity]).get(entity) or {}).get("state")
            except Exception:                                    # noqa: BLE001
                port, st = {}, None
            if port.get("link") is True or (st and before and st != before
                                            and st not in ("unavailable", "unknown")):
                answered = True
        if answered:
            _watcher.confirm_answer(entity, "normal")
            _clear_unconfirmed_card(entity)
            try:
                if before in ("off", "standby"):
                    _client.call_service(dom, "turn_off", entity)    # put it back as it was
            except Exception:                                    # noqa: BLE001
                pass
            _journal_confirm(entity, "test", who, "it answered — it is there; put back to %s" % before)
            return
        _journal_confirm(entity, "test", who, "no answer to turn_on within the boot window")
    res = _hand_to_assist(entity, reason=("it read \"%s\" with no link on its switch port, and %s"
                                         % (before, "did not answer a turn-on command (tested with consent)"
                                            if answer == "test" else "the person in the home confirmed it is not working")))
    _journal_confirm(entity, "handed", who, (res or {}).get("message") or (res or {}).get("reply") or "")


def _hand_to_assist(entity, reason=""):
    """REGISTER 450 (Dave, 14 Sep 2026, after the network-change outage):
    Pro's Fix button and the watcher's auto-heal hand a faulted device to
    ASSIST, which diagnoses and fixes it the way a Developer session with
    the platform's MCP does — reads what was tried and what it read back,
    the device's physical path, and acts through the platform's own
    controls, reading back. No ladder, no scenario: the same brain, the same
    tools, the same doctrine as the chat in Pro. The turn runs as the
    engine (owner/tech tier, so every door a Developer has is open), in its
    own session per device, and is stamped into the journal like any turn.
    Returns {"recovered", "reply", "actions", "trace", "message"}."""
    # THE INSTALLER'S BOUND POWER PATH, FOUND BY DEVICE (plan item 7): the
    # binding is saved against the entity the installer picked in Pro, which is
    # often not the entity the watcher watches (the media player vs the remote
    # of ONE Apple TV) — the platform device joins them.
    bound_eid, bound = _binding_for(entity)
    cfg = (_assist.load_config() if (_assist is not None and hasattr(_assist, "load_config")) else {})
    if _assist is None or not (cfg.get("provider") and cfg.get("api_key")):
        # THE HOME WORKS WITH ASSIST SWITCHED OFF (Pro Assist definition, 17 Sep:
        # "the home works with Assist switched off, unreachable, or unpaid").
        # Without Assist, ProOS runs the ONE act the installer bound in Pro for
        # this device (a plug or PoE cycle), else the platform's own integration
        # reload — read back either way — and says so. Not a ladder: one act,
        # chosen by the installer, under the watcher's tier/cooldown/max guards.
        method = (bound or {}).get("method") or "reload_integration"
        ok = bool(_reload_integration(bound_eid or entity, method, bound or {}))
        from proos import readback as _rb
        rb = _rb.confirm(_client, entity, lambda r: str(r.get("state") or "").lower()
                         not in ("unavailable", "unknown", ""),
                         wait=_rb.WAIT_BOOT if method != "reload_integration" else None)
        recovered = bool(rb.get("confirmed")) or ok
        words = ("%s (Pro Assist is not configured, so ProOS ran the recovery the installer "
                 "bound for it: %s) — %s" % (entity, method.replace("_", " "),
                                             "the device reads back alive" if recovered
                                             else "the device still does not report"))
        print("  [recovery] %s" % words, flush=True)
        try:
            from proos import journal as _j
            _j.emit("site", "repair", {"entity": entity, "method": method, "bound": bound_eid,
                                       "recovered": recovered, "by": "installer binding"})
        except Exception:  # noqa: BLE001
            pass
        return {"recovered": recovered, "reply": None, "message": words, "read_back": rb,
                "method": method}
    name, verdict, area = entity, None, None
    since = None
    try:
        if _watcher is not None:
            for it in (_watcher.report().get("items") or []):
                if it.get("entity") == entity:
                    name = it.get("name") or entity
                    verdict = it.get("verdict")
                    area = it.get("area")
                    since = it.get("since")
                    break
    except Exception:  # noqa: BLE001
        pass
    binding_words = (("The installer bound its power path in Pro: %s via %s (device_recover runs "
                      "it, reading back)." % ((bound or {}).get("method", "").replace("_", " "),
                                              (bound or {}).get("plug") or (bound or {}).get("poe_switch") or bound_eid))
                     if bound else "No power path is bound for it in Pro.")
    text = ("A device is faulted and needs fixing: %s (%s)%s. The awareness verdict is %s%s%s. %s "
            "Diagnose it as you would for a pro: read what has already been tried on it and what "
            "each attempt read back (recovery_history), its live state and witness (device_liveness), "
            "its physical path (device_port), and the platform's own word on its integration and "
            "log (ha_get_integration, ha_get_logs). Then act — through the platform's own controls "
            "(device_recover; ha_call_service, including a button.press the integration offers), "
            "reading back after each act — until it reports again or you have established why it "
            "cannot. Report in plain words what you found, what you did, and what each act read back. "
            "Do not repeat a fix that read back as changing nothing."
            % (name, entity, (" in %s" % area) if area else "", verdict or "unknown",
               (" since %s" % since) if since else "",
               (" — %s" % reason) if reason else "", binding_words))
    try:
        res = _assist.chat(_client, _ws_call, project, dict(_ENGINE_USER), text,
                           session="engine:%s" % entity, home_name=_ASSIST_HOME_NAME,
                           ma=_ma, where=None, awareness=_assist_awareness(), mcp=_mcp_client(),
                           # an engine turn starts with the diagnostic and platform
                           # sets OPEN (G-43): the brief names those tools, and a
                           # first round spent asking for them is a round wasted
                           on_runner=lambda r: setattr(r, "opened_tools",
                                                       set(getattr(r, "opened_tools", None) or ())
                                                       | {"diagnostics", "platform"}))
    except Exception as e:  # noqa: BLE001
        print("  [recovery] Assist could not take %s: %s" % (entity, e), flush=True)
        return {"recovered": False, "reply": None, "message": "Assist could not run: %s" % e}
    try:
        _assist_journal_turn(dict(_ENGINE_USER), res)
    except Exception:  # noqa: BLE001
        pass
    from proos import readback as _rb
    rb = _rb.confirm(_client, entity, lambda r: str(r.get("state") or "").lower()
                     not in ("unavailable", "unknown", ""), wait=10)
    recovered = bool(rb.get("confirmed"))
    reply = res.get("reply") or res.get("error") or ""
    print("  [recovery] Assist took %s — %s; device %s" % (
        entity, "recovered" if recovered else "not recovered",
        _rb.words(rb, "read back")), flush=True)
    return {"recovered": recovered, "reply": reply, "actions": res.get("actions"),
            "trace": res.get("trace"), "message": reply,
            "read_back": rb}


# Centralised service-token registry. New integrations mint/store/rotate through
# this; Music Assistant keeps its existing /data files until we migrate it.
_creds = CredentialStore()
_unifinet = _unifinet_mod.UniFiNetClient(_creds)


def _strip_platform_copies():
    """REGISTER 439, once per boot. The credential store used to hold, beside
    ProOS's own tokens, the UniFi controller's host / username / password and
    the Protect console's — facts the integrations own. They are read from
    the platform's entries now; whatever a previous build wrote here is
    dropped so nothing can fall back to a stale copy."""
    keys = ("host", "port", "username", "password", "verify_ssl")
    out = []
    try:
        if _creds.strip("unifi_protect", keys):
            out.append("unifi_protect")
        # the Network entry never held a token of its own — only the copy
        if _creds.meta("unifi_network") and not _creds.get("unifi_network"):
            _creds.delete("unifi_network")
            out.append("unifi_network")
        elif _creds.strip("unifi_network", keys):
            out.append("unifi_network")
    except Exception as e:  # noqa: BLE001
        print(f"  creds · strip skipped: {e}", flush=True)
    if out:
        print(f"  creds · platform copies dropped (register 439): {', '.join(out)}", flush=True)
    return out


_strip_platform_copies()

# OAuth relay jobs, keyed by session_id: {status, auth_url, entries, error, ts}.
# status: 'starting' -> 'waiting' (URL ready, popup open) -> 'done' | 'error'.
_OAUTH_JOBS: dict = {}
_OAUTH_LOCK = threading.Lock()
_OAUTH_TTL = 300


def _oauth_reap():
    now = time.time()
    with _OAUTH_LOCK:
        for sid in [s for s, j in _OAUTH_JOBS.items() if now - j.get("ts", now) > _OAUTH_TTL]:
            _OAUTH_JOBS.pop(sid, None)


def _oauth_run(domain: str, session_id: str, action: str = "auth", values: dict | None = None):
    """Background worker: drive the MA OAuth flow to completion, recording the
    auth URL (as soon as MA emits it) and the final entries (or error)."""
    def _on_url(url):
        with _OAUTH_LOCK:
            j = _OAUTH_JOBS.get(session_id)
            if j is not None:
                j["auth_url"] = url
                j["status"] = "waiting"
                j["ts"] = time.time()
    try:
        entries = _ma.run_provider_auth(domain, session_id, _on_url, action=action, values=values)
        with _OAUTH_LOCK:
            j = _OAUTH_JOBS.get(session_id)
            if j is not None:
                j["entries"] = entries
                j["status"] = "done"
                j["ts"] = time.time()
    except Exception as e:
        with _OAUTH_LOCK:
            j = _OAUTH_JOBS.get(session_id)
            if j is not None:
                j["error"] = str(e)
                j["status"] = "error"
                j["ts"] = time.time()


# Apple Music sign-in is driven through MA's OWN native config-flow auth
# action (CONF_ACTION_AUTH) via the generic provider OAuth relay — the same
# path Spotify uses and exactly what native MA does. No custom ProOS MusicKit
# page (the earlier https/dev-token attempts were removed: MA's page works on
# LAN http, confirmed live).




def resolve_area_id(key: str):
    """The platform's area id for a key that may be an id or, at the door, a
    name typed or spoken by a person (register 441: names are INPUT, resolved
    once here; every key below this line is an id). None when the platform
    knows no such area."""
    key = str(key or "").strip()
    if not key:
        return None
    try:
        areas = _client.area_registry() or []
    except Exception:                                            # noqa: BLE001
        areas = []
    for a in areas:
        if a.get("area_id") == key:
            return key
    low = key.lower()
    for a in areas:
        if str(a.get("name") or "").strip().lower() == low:
            return a.get("area_id")
    return None


def get_controller(area) -> RoomController:
    """One controller per AREA ID (register 441). A name at the door is
    resolved to its id first, so a room reached by name and by id is ONE
    room; an unknown key raises rather than building a controller for a
    room that does not exist."""
    aid = resolve_area_id(area)
    if not aid:
        raise KeyError("no such room: %s" % area)
    if aid not in _controllers:
        reach = (_cfg or {}).get("reachability", {})
        _controllers[aid] = RoomController(_client, aid, reachability=reach)
    return _controllers[aid]


_FLAGS_PATH = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "assist_flags.json")


def _flags_load():
    try:
        with open(_FLAGS_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _flags_save(rows):
    try:
        os.makedirs(os.path.dirname(_FLAGS_PATH), exist_ok=True)
        tmp = _FLAGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(rows[-200:], fh, indent=1)
        os.replace(tmp, _FLAGS_PATH)
    except Exception:
        pass


def _flag_add(rec):
    """An issue the assistant (or a homeowner through it) is escalating to the
    Pro — with the diagnosis attached, so the installer arrives knowing the
    story instead of starting from 'customer says TV broken'."""
    rows = _flags_load()
    rec = dict(rec or {})
    rec["id"] = "flag_%d" % int(time.time() * 1000)
    rec["time"] = time.strftime("%Y-%m-%d %H:%M")
    rec["resolved"] = False
    rows.append(rec)
    _flags_save(rows)
    print("  [assist] flagged for pro: %s" % rec.get("summary"), flush=True)
    return rec



def _commit_project(body, overwrite=False):
    """SAVE ROOM, ONE DOOR (5 Sep 2026, register 323). This was the body of
    POST /project; it is a function so that Assist's room_member act (the
    same edit an installer makes in Pro, made in conversation) saves through
    EXACTLY the path Pro saves through — re-key, duplicate guard, twin
    fold, anchors, save, backgrounds, label mirror, activity generation,
    controller refresh — never a second, lesser save. Returns
    (http_status, result_dict)."""
    _proj_body = dict(body or {})
    # STAGE 1 (23 Aug 2026, register 254): committing
    # re-reads the home before it writes. A committed room
    # whose stored identity no longer exists is re-keyed to
    # where its members actually live, so a re-commit CLEARS
    # a record-side drift instead of re-posting it — the
    # fault behind six identical Commits and one immortal
    # incident on Dave's Master Log. STAGE 1b (register 255):
    # it runs BEFORE the duplicate check, so a retired ghost
    # never counts as a second room — the cleaned project is
    # what gets judged. Fail-open: an unreadable registry
    # only skips the refresh.
    _rekeyed = []
    try:
        from proos import netmap as _nmp
        _, _devs, _ents2 = _nmp.load_registries(client=_client)
        _rekeyed = project.reconcile_area_ids(
            _proj_body, _client.area_registry(),
            _ents2, _devs)
        if _rekeyed:
            print("[project] commit re-keyed rooms: %r"
                  % _rekeyed)
    except Exception:                            # noqa: BLE001
        pass
    # A12 (3 Aug): an entity committed to two rooms poisons
    # every consumer's attribution — refuse the save and NAME
    # the rooms so the installer fixes it, never a silent
    # accept that rots awareness.
    _dups = project.duplicate_members(_proj_body)
    if _dups:
        return 409, ({
            "error": "device saved in more than one room",
            "duplicates": _dups})
    # ONE BOX SEEN TWICE (register 315): a saved room never
    # keeps the folded half of a device as a member — it is
    # dropped here, named in the reply, and the mirror below
    # takes its labels off the box. Facts from the live
    # registries; no facts, no fold.
    _folded = {}
    for _aid, _rec in (_proj_body.get("areas") or {}).items():
        if isinstance(_rec, dict) and _rec.get("committed"):
            _t = project.heal_twins(_client, _rec)
            if _t:
                _folded[_rec.get("name") or _aid] = _t
    if _folded:
        print("[project] commit folded one-device-seen-twice "
              "members: %r" % _folded, flush=True)
    # A SOURCE WITHOUT AN INPUT CANNOT BE SAVED (register 325). Dave: "it
    # needs to not be possible." Judged AFTER the twin fold, so a folded
    # half is never the reason; refused like a duplicate — with the room
    # and the device named, so Pro says which, and Assist's room_member
    # gets the same honest answer.
    _noin = project.sources_without_input(_proj_body)
    if _noin:
        return 409, {"error": "a source has no input assigned",
                     "no_input": _noin}
    # Matrix #12: anchor every committed member to its registry
    # identity (platform, unique_id) at save time, so a later
    # re-pair that renames entities can be repaired mechanically
    # on rescan instead of rotting the record. Fail-open: an
    # unreadable registry just skips the refresh.
    try:
        _reg = _client.entity_registry()
        for _rec in (_proj_body.get("areas") or {}).values():
            if isinstance(_rec, dict) and _rec.get("committed"):
                _a = project.capture_anchors(_rec, _reg)
                if _a:
                    _rec["anchors"] = _a
    except Exception:
        pass
    saved = project.save(_proj_body)
    res = {"project": saved, "rekeyed": _rekeyed,
           "folded": _folded}
    # Lock shipped backgrounds in at commit: one writer, so
    # Pro, the dashboard and the generate-count all read the
    # SAME image from the area registry instead of three
    # surfaces inventing three defaults (found post-reset,
    # 1 Aug). An existing picture is never overwritten.
    try:
        if _roomart is not None:
            from proos.ha_ws import ws_command as _wsc
            _areas = _client.area_registry()
            _need = _roomart.pictures_needed(_areas, saved)
            for _aid, _url in _need.items():
                # fields go as KWARGS — a positional dict
                # lands in `timeout` (shipped broken in
                # 1.0.272; caught by the live log, not the
                # bench: the pure picker was benched, the
                # three lines of wiring were not)
                _wsc(_client.base_url, _client._token,
                     "config/area_registry/update",
                     area_id=_aid, picture=_url)
            if _need:
                res["backgrounds"] = _need
                print("  [roomart] locked backgrounds: %s"
                      % list(_need), flush=True)
    except Exception as _e:              # noqa: BLE001
        print("  [roomart] background lock failed: %s" % _e,
              flush=True)
    try:
        res["mirror"] = project.mirror(_client, saved)
    except Exception as e:
        res["mirror"] = {"ok": False, "error": str(e)}
    # Generate each committed room's one-touch activities (create-if-absent;
    # installer-edited scripts are protected by the generator's hash).
    ow = bool(overwrite)
    try:
        res["activities"] = project.generate_committed(_client, saved, overwrite=ow)
    except Exception as e:
        res["activities"] = {"error": str(e)}
    # REGISTER 733: every activity just generated gets its own instant sentences
    # ("watch apple tv in the bedroom") in the platform's own sentence triggers.
    try:
        res["voice_activities"] = project.voice_activities(_client, saved)
    except Exception as e:
        res["voice_activities"] = {"ok": False, "error": str(e)}
    # REGISTER 853: and every app the room's devices carry ("open netflix in the bedroom").
    try:
        from proos import voiceapps as _vapps
        res["voice_apps"] = _vapps.voice_apps(_client, saved)
    except Exception as e:
        res["voice_apps"] = {"ok": False, "error": str(e)}
    # REGISTER 855: and every room speaker's favourites and own playlists ("play bec's top 100 in the office").
    try:
        res["voice_favourites"] = _voice_favs_write(saved)
    except Exception as e:
        res["voice_favourites"] = {"ok": False, "error": str(e)}
    # REGISTER 894: and every scene's and activity's own trigger phrases ("movie time").
    try:
        from proos import voicephrases as _vph
        res["voice_phrases"] = _vph.voice_phrases(_client)
    except Exception as e:
        res["voice_phrases"] = {"ok": False, "error": str(e)}
    # Reflect the just-committed config in the cached controllers so the
    # dashboard's activity list + verdicts update on its next poll (they
    # build from the committed record). Done ONCE here, not per read.
    for _c in list(_controllers.values()):
        try:
            _c.refresh()
        except Exception:
            pass
    res["state_version"] = _bump_state()
    return 200, res

def _assist_confirm(entity, answer, who):
    """Assist's door to plan A3 — the same path as the card's buttons."""
    if _watcher is None:
        return {"error": "device watch is not running"}
    if answer == "normal":
        got = _watcher.confirm_answer(entity, "normal")
        _clear_unconfirmed_card(entity)
        _journal_confirm(entity, "normal", who, got)
        return {"ok": True, "recorded": got}
    threading.Thread(target=_confirm_run, args=(entity, answer, who), daemon=True,
                     name="proos-confirm").start()
    return {"ok": True, "running": answer,
            "next": "the result lands on the Health card and in recovery_history; read it back before telling the person"}


def _assist_awareness():
    """The awareness layer, packaged as callables for ProAssist's tools.

    This is the bridge that makes the assistant a Pro who has LOOKED rather
    than one who guesses: the same watcher verdicts, room health checks and
    recovery executor the dashboards and auto-recovery use, handed to chat as
    tools. Every callable is the existing implementation — nothing is
    duplicated, so chat-driven answers can never drift from what Pro shows."""
    def _watchers():
        return _watcher.report() if _watcher else None

    def _monitor_all():
        return _monitor.all() if _monitor else {}

    def _room_health(area_id):
        # An area id (or, at the door, a name) — get_controller resolves it
        # to the one controller for that id (register 441).
        return check_room(get_controller(area_id)).to_dict()

    def _audit_events():
        path = getattr(_watcher, "audit_path", "/data/watcher_audit.log") if _watcher else "/data/watcher_audit.log"
        out = []
        try:
            with open(path, encoding="utf-8") as fh:
                for ln in fh.readlines()[-150:]:
                    p = ln.rstrip("\n").split("\t")
                    if len(p) >= 3:
                        out.append({"time": p[0], "entity": p[1], "event": p[2],
                                    "detail": p[3] if len(p) > 3 else ""})
        except Exception:
            pass
        out.reverse()
        return out

    def _recover(entity):
        # Assist's own door: the installer's assigned cycle when one is set,
        # else the integration reload — READ BACK (register 450); "ok" is
        # the device reporting again, never the call returning.
        rec = _recovery_cfg_read().get(entity) or {}
        method = rec.get("method") or "reload_integration"
        ok = bool(_reload_integration(entity, method, rec))
        try:
            if _watcher:
                _watcher._audit(entity, "recover",
                                ("%s:ok" % method) if ok else ("%s:failed" % method))
        except Exception:
            pass
        return {"ok": ok, "target": entity, "method": method,
                "message": (("%s — the device read back alive" % method.replace("_", " "))
                            if ok else "%s ran; the device still does not report — "
                            "look at its physical path (device_port) before anything else"
                            % method.replace("_", " "))}

    # THE SAVED ROOM, READABLE AND FIXABLE FROM THE CONVERSATION (5 Sep
    # 2026, register 323). Dave: "assist needs to be able to fix these
    # issues." Health's card named a source saved without an input (320);
    # Assist could read the card and could not act on it — it had no tool
    # to see a saved room and none to change one — so it reached for the
    # platform. These are the two tools, and they use ProOS's own doors:
    # the project record, and _commit_project (the SAME save Pro runs).
    def _names_for(eids):
        try:
            out = {}
            for st_ in (_all_states(_client) or []):
                e = st_.get("entity_id")
                if e in eids:
                    out[e] = ((st_.get("attributes") or {}).get("friendly_name")) or e
            return out
        except Exception:                                        # noqa: BLE001
            return {}

    def _resolve_area(key):
        """(area_id, name) from an id OR a name."""
        try:
            for a in (_client.area_registry() or []):
                if a.get("area_id") == key or str(a.get("name") or "").lower() == str(key or "").lower():
                    return a.get("area_id"), a.get("name") or key
        except Exception:                                        # noqa: BLE001
            pass
        return key, key

    def _room_record(area_id):
        aid, name = _resolve_area(area_id)
        proj = project.load()
        rec = project._resolve_rec(proj, aid)      # by id only (register 441)
        if not rec:
            return {"error": "no saved room for %s" % name, "room": name, "committed": False}
        inputs = rec.get("inputs") if isinstance(rec.get("inputs"), dict) else {}
        sw = rec.get("avswitch") if isinstance(rec.get("avswitch"), dict) else {}
        sw_in = sw.get("inputs") if isinstance(sw.get("inputs"), dict) else {}
        members = project._member_eids(rec)
        names = _names_for(set(members) | set((rec.get("folded") or {}).keys()))
        def _nm(e):
            return names.get(e) or (((rec.get("meta") or {}).get(e) or {}).get("name")) or (e or "")   # never invented (reg 440)
        display = rec.get("display")
        sources = []
        for e in (rec.get("sources") or []):
            e = e.get("entity") if isinstance(e, dict) else e
            via = "display" if inputs.get(e) else ("avswitch" if sw_in.get(e) else None)
            sources.append({"entity_id": e, "name": _nm(e),
                            "input": inputs.get(e) or sw_in.get(e) or None,
                            "input_via": via,
                            "is_display": e == display,
                            "problem": None if (via or e == display) else "no input assigned"})
        prov = []
        try:
            from proos import healthmon as _hm
            acts = getattr(get_controller(aid), "activities", None) or {}
            states = _all_states(_client) or []
            snap = {x.get("entity_id"): {"state": x.get("state"), "attributes": x.get("attributes") or {}} for x in states}
            ni, un = _hm.provisional_reasons(rec, acts, snap)
            for e, n in ni:
                prov.append({"source": n, "entity_id": e, "reason": "no input assigned",
                             "fix": "room_member: set its input, or remove it from the room"})
            for k in un:
                prov.append({"activity": k, "reason": "unexplained", "fix": "recommit the room in Pro"})
        except Exception:                                        # noqa: BLE001
            pass
        return {"room": name, "area_id": aid, "committed": bool(rec.get("committed")),
                "kind": rec.get("kind"),
                "display": ({"entity_id": display, "name": _nm(display),
                             "also_a_source": display in (rec.get("sources") or []),
                             "input": inputs.get(display)} if display else None),
                "sources": sources,
                "audio": [{"entity_id": e, "name": _nm(e)} for e in (rec.get("audio") or [])],
                "tv_audio": ({"entity_id": rec.get("tvaudio"), "name": _nm(rec.get("tvaudio"))} if rec.get("tvaudio") else None),
                "av_switch": ({"entity_id": sw.get("entity"), "name": _nm(sw.get("entity")),
                               "inputs": {_nm(k): v for k, v in sw_in.items()}} if sw.get("entity") else None),
                "seen_twice": [{"entity_id": k, "name": _nm(k), "kept": v, "kept_name": _nm(v)}
                               for k, v in (rec.get("folded") or {}).items()],
                "provisional": prov,
                "note": "Names are for speech; entity_ids are for room_member only."}

    def _room_chain(area_id):
        # REGISTER 1751 (step 1 of 1750) — the room as built, and how each part is known, in one reading
        # (proos/roomchain.py): the saved room + its own activities + the live states. Decides nothing.
        aid, name = _resolve_area(area_id)
        rec = project._resolve_rec(project.load(), aid)      # by id only (register 441)
        if not rec:
            return {"error": "no saved room for %s" % name, "room": name, "area_id": aid}
        from proos import roomchain as _rchain
        try:
            acts = getattr(get_controller(aid), "activities", None) or {}
        except Exception:                                        # noqa: BLE001
            acts = {}
        snap = {x.get("entity_id"): {"state": x.get("state"), "attributes": x.get("attributes") or {}}
                for x in (_all_states(_client) or []) if isinstance(x, dict) and x.get("entity_id")}
        said = snap.get("sensor.proos_activity_%s" % aid) or {}
        out = _rchain.chain(rec, snap, acts, dict(said.get("attributes") or {}))
        out["room"], out["area_id"] = name, aid
        if "error" not in out:
            out["now"]["room_reads"] = said.get("state")
            out["now"]["because"] = (said.get("attributes") or {}).get("verified_by")
        return out

    def _room_member(area_id, entity_id, action, value=None):
        aid, name = _resolve_area(area_id)
        proj = project.load()
        rec = project._resolve_rec(proj, aid)      # by id only (register 441)
        if not rec:
            return {"error": "no saved room for %s" % name}
        eid = str(entity_id or "").strip()
        if not eid or "." not in eid:
            return {"error": "entity_id required"}
        if eid == rec.get("display") and action == "remove":
            return {"error": "the display is not removed from here — open the room in Pro"}
        sw = rec.get("avswitch") if isinstance(rec.get("avswitch"), dict) else None
        did = None
        if action == "remove":
            # the same member strip Save Room's twin fold uses (every list,
            # both input maps, the slots) — then the fold note it leaves is
            # taken off, because this was a person's choice, not a twin
            dropped = project.drop_twins(rec, {eid: None})
            if isinstance(rec.get("folded"), dict):
                rec["folded"].pop(eid, None)
            if not dropped:
                return {"error": "%s is not a member of %s" % (eid, name)}
            did = "removed from the room"
        elif action == "set_input":
            v = str(value or "").strip()
            if not v:
                return {"error": "an input name is required"}
            if eid not in (rec.get("sources") or []):
                return {"error": "%s is not a source in %s" % (eid, name)}
            if sw and sw.get("entity"):
                sw.setdefault("inputs", {})[eid] = v
                did = "AV-switch input set to %s" % v
            else:
                rec.setdefault("inputs", {})[eid] = v
                did = "display input set to %s" % v
        else:
            return {"error": "action must be remove or set_input"}
        rec["committed"] = True
        st, res = _commit_project(proj, overwrite=True)
        if st != 200:
            return {"error": res.get("error") or "save refused", "detail": res}
        return {"ok": True, "room": name, "entity_id": eid, "did": did,
                "folded": res.get("folded"), "activities": res.get("activities")}

    def _incident_fix(iid, action_kind=None):
        if _healthmon_mod is None:
            return {"error": "Health is not running"}
        return _healthmon_mod.resolve_action(_client, str(iid or ""), action_kind)

    def _port_facts(entity):
        # REGISTER 450 handed Assist the physical path as readings; 1021 said there were none (no controller tables
        # since 691). REGISTER 1222: ProOS reads them again through its own console sign-in (1215/1219) — the device's
        # port from the live map, the controller's own client history, or where ProOS last saw it, said as such.
        return _device_port_facts(entity)

    def _port_act_for(entity, action):
        """REGISTER 1222 — switch_port: act on the port this device is plugged into, through _port_act (the platform's
        own control, guarded, read back). The port comes from _device_port_facts — never from the caller."""
        f = _device_port_facts(entity)
        if not f.get("port"):
            return {"ok": False, "why": f.get("note") or "the device's port is not known"}
        out = _port_act(f.get("switch_mac"), f.get("port"), action)
        out["switch"], out["port"] = f.get("switch"), f.get("port")
        return out

    def _enable_control(entity):
        from proos import readback as _rb
        _client.enable_entity(entity)
        rb = _rb.confirm(_client, entity, lambda r: True, wait=20)
        return {"ok": True, "entity_id": entity, "reporting": bool(rb.get("confirmed")),
                "state": rb.get("state")}

    def _port_guard_for(entity):
        """Why a switch-port control must not be switched off (or pressed), or None.

        REGISTER 1021 — FAILS CLOSED; REGISTER 1221 — READS THE MAP. Since 691 the controller's tables were never
        filled, so this refused every PoE port off. With ProOS's own console sign-in (1215) the port map is read again
        (1219), so the answer is the map's: a port that is the switch's uplink, feeds other gear, carries more than one
        device or carries this box is refused with that reason (register 450's guard); a port ProOS cannot read is
        still refused. It now guards all three of the platform's port controls — Port N (port-), PoE (poe-) and
        Power-Cycle (power_cycle-) — because 1221 switches the first two on in the platform (Dave: "1.yes", 5 Nov).
        The installer's own bound PoE-cycle recovery (a port he chose by hand in Pro) is not routed through here."""
        try:
            ents = _client.entity_registry() or []
        except Exception:  # noqa: BLE001
            ents = None
        e = next((x for x in (ents or []) if x.get("entity_id") == entity), None)
        if e is None and ents is None and ("poe" not in str(entity).lower() and "port" not in str(entity).lower()):
            return None                  # registry unreadable: refuse only what looks like a port control
        if e is None and ents is not None:
            return None                  # not a registered entity at all — not a switch port
        if e is not None:
            kind, mac, idx = _port_control_of(e)
            if kind is None:
                return None
            return _port_lock(mac, idx)
        return ("ProOS cannot read what this switch port carries, so it will not switch it off — it could be "
                "feeding other equipment or this box")

    return {"watchers": _watchers, "monitor": _monitor_all,
            "room_health": _room_health, "audit": _audit_events,
            "recover": _recover, "flag": _flag_add,
            "room_record": _room_record, "room_member": _room_member, "room_chain": _room_chain,
            "incident_fix": _incident_fix,
            "port": _port_facts, "enable_control": _enable_control, "port_act": _port_act_for,
            "port_guard": _port_guard_for, "confirm": _assist_confirm}


_PORT_KINDS = ("power_cycle", "poe", "port")       # the platform's unifi port controls, by unique-id prefix


def _port_control_of(e):
    """(kind, switch mac, port) for one of the platform's unifi port controls, else (None, None, None)."""
    if not e or e.get("platform") != "unifi":
        return None, None, None
    uid = str(e.get("unique_id") or "").lower()
    for k in _PORT_KINDS:
        if uid.startswith(k + "-"):
            rest = uid[len(k) + 1:]
            mac, _, idx = rest.rpartition("_")
            try:
                return k, mac, int(idx)
            except ValueError:
                return None, None, None
    return None, None, None


def _enable_port_controls():
    """REGISTER 1221 — switch ON the platform's own Port N and PoE controls (they ship disabled by the integration;
    Dave, 5 Nov: "1.yes"). One writer for the route and for 1255's set-up again (a new connection brings them back
    disabled, so his yes is applied again). (enabled ids, failed)."""
    done, failed = [], []
    ents = _client.entity_registry() or []
    for e in ents:
        kind, _m, _i = _port_control_of(e)
        if kind in ("port", "poe") and str(e.get("entity_id") or "").startswith("switch.") and e.get("disabled_by"):
            try:
                _client.enable_entity(e["entity_id"])
                done.append(e["entity_id"])
            except Exception as ex:                              # noqa: BLE001
                failed.append({"entity_id": e["entity_id"], "why": str(ex)[:120]})
    return done, failed


_unilink_state = {"at": None, "last": None, "state": None}       # register 1255: the card's link, last read
_rt_last_heard = {}                                               # register 1256: the last Talk Live words kept, per person


def _talklive_ask(uinfo, where, args, heard):
    """REGISTER MIC-2054f/h — the live voice's ask_assist, answered by a typed Assist turn (the same chat(), the whole
    of Assist, every rule) in this person's own Talk Live session, so a follow-up lands in the same conversation; a yes
    reaches Assist only if the person said it (handover_text). The answer goes back as plain speech."""
    from proos import realtime as _rt
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except Exception:                                        # noqa: BLE001
            args = {}
    _req, _why = _rt.handover_text(_assist, (args or {}).get("request"), heard)
    _req = _req or ""
    _t0 = time.time()
    if _why:
        out = {"error": _why}
    else:
        try:
            _r = _assist.chat(_client, _ws_call, project, uinfo, _req,
                              session="talklive-%s" % (uinfo.get("id") or "anon"),
                              home_name=globals().get("_ASSIST_HOME_NAME") or "", ma=_ma, where=where,
                              awareness=_assist_awareness(), mcp=_mcp_client()) or {}
            out = ({"reply": _speak_plain(_r["reply"])} if _r.get("reply")
                   else {"error": str(_r.get("error") or "Assist gave no answer")[:300]})
        except Exception as e:                                   # noqa: BLE001
            out = {"error": "Assist could not answer: %s" % str(e)[:200]}
    out["_ms"] = int((time.time() - _t0) * 1000)
    print("  [assist] REALTIME ask_assist(%s) → %s in %s ms" % (_req[:80], "error" if out.get("error")
          else "answered", out["_ms"]), flush=True)
    return out


def _talklive_question_audio(text):
    """MIC-2054k: the question in the home's own voice as 24 kHz 16-bit mono PCM — what the app's microphone sends.
    The platform's TTS takes preferred_format / preferred_sample_rate / preferred_sample_channels in its options and
    transcodes with FFmpeg when the engine cannot (home-assistant.io/integrations/tts, read 20 Dec)."""
    import struct as _st
    eng, voice, lang = _voice_choice()
    if not eng:
        raise ConnectionError("no speech engine on the box")
    body = {"engine_id": eng, "message": str(text or ""),
            "options": {"preferred_format": "wav", "preferred_sample_rate": 24000, "preferred_sample_channels": 1}}
    if voice and lang:
        body["language"] = lang
        body["options"]["voice"] = voice
    got = _client._req("POST", "/api/tts_get_url", body) or {}
    if not got.get("path"):
        raise ConnectionError("the home's voice engine made no audio")
    req = urllib.request.Request(_cfg["base_url"] + got["path"], method="GET")
    req.add_header("Authorization", "Bearer " + _cfg["token"])
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = resp.read()
    if data[:4] != b"RIFF":
        raise ConnectionError("the home's voice did not give WAV audio")
    rate, chans, bits, pos, pcm = 0, 0, 0, 12, b""
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], _st.unpack("<I", data[pos + 4:pos + 8])[0]
        if cid == b"fmt ":
            chans, rate = _st.unpack("<HI", data[pos + 10:pos + 16])
            bits = _st.unpack("<H", data[pos + 22:pos + 24])[0]
        elif cid == b"data":
            pcm = data[pos + 8:pos + 8 + size]
            break
        pos += 8 + size + (size & 1)
    if bits != 16 or not rate or not pcm:
        raise ConnectionError("the home's voice gave %s-bit %s Hz audio" % (bits, rate))
    samples = _st.unpack("<%dh" % (len(pcm) // 2), pcm[:len(pcm) // 2 * 2])
    if chans > 1:
        samples = samples[::chans]
    if rate != 24000:                                            # the engine ignored the rate: resampled here, linearly
        n = int(len(samples) * 24000 / rate)
        samples = [samples[min(len(samples) - 1, int(i * rate / 24000))] for i in range(n)]
    return _st.pack("<%dh" % len(samples), *samples)


_TALKLIVE_TEST_BUTTON = "input_button.proos_talk_live_test"
_talklive_test_lock = threading.Lock()


def _talklive_test(area_id="office"):
    """REGISTER MIC-2054j (Dave 20:31: "you do all the testing"). Talk Live run on the box by Core itself, as the owner,
    in a room: Core's own session, the live voice, the same tool route and the same Assist hand-off the app uses.
    Read-only questions; every timing to the log ("[assist] TALK LIVE TEST")."""
    if not _talklive_test_lock.acquire(blocking=False):
        print("  [assist] TALK LIVE TEST: one is already running", flush=True)
        return
    try:
        from proos import realtime as _rt
        owner = next((u for u in (users.list_users(_ws_call) if users else []) if u.get("is_owner")), None)
        if not (owner and _assist):
            print("  [assist] TALK LIVE TEST: no owner or no Assist — not run", flush=True)
            return
        uinfo = {"id": owner.get("id"), "name": owner.get("name"), "is_admin": True, "is_owner": True,
                 "tech": bool(users.is_tech(owner.get("id")))}
        where = {}
        for a in (_client.area_registry() or []):
            if a.get("area_id") == area_id:
                where = {"area_id": area_id, "confidence": "certain", "area_name": a.get("name") or area_id}
                _c = _assist._room_contents(_client, project, area_id)
                if _c is not None:
                    where["contents"] = _c
        cfg = _assist.load_config()
        rnr = _assist.ToolRunner(_client, _ws_call, project, uinfo, ma=_ma, awareness=_assist_awareness(),
                                 mcp=_mcp_client())
        t0 = time.time()
        opened = _rt.new_session(_assist, cfg, rnr, uinfo, globals().get("_ASSIST_HOME_NAME") or "", where)
        print("  [assist] TALK LIVE TEST: session from Connect in %d ms (%s)"
              % ((time.time() - t0) * 1000, opened.get("engine") or opened.get("error")), flush=True)
        allowed = _rt.allowed_names(_assist, rnr)

        def _call(name, arguments, heard):
            if name == "ask_assist":
                return _talklive_ask(uinfo, where, arguments, heard)
            rnr.consent_ok = False                               # the test asks nothing that needs a yes
            return _rt.run_tool(rnr, name or "", arguments or {}, allowed=allowed, assist_mod=_assist, cfg=cfg)

        res = _rt.selftest(opened, _call, log=lambda line: print(line, flush=True))
        ok_n = sum(1 for r in res if r.get("said") and not r.get("error"))
        print("  [assist] TALK LIVE TEST: done — %d of %d answered" % (ok_n, len(res)), flush=True)
        # MIC-2054k: the hearing and the speaking — the home's voice says each question as 24 kHz audio (the platform's
        # TTS preferred-format options, FFmpeg transcoding where the engine cannot), streamed into a fresh live session
        # with the app's own turn detection; the answer's first sentence is made by the home's voice as /assist/speak does.
        opened2 = _rt.new_session(_assist, cfg, rnr, uinfo, globals().get("_ASSIST_HOME_NAME") or "", where)

        def _speak_time(text):
            t1 = time.time()
            _glass_voice_audio(text)
            return time.time() - t1

        vres = _rt.selftest_voice(opened2, _call, _talklive_question_audio, _speak_time,
                                  log=lambda line: print(line, flush=True))
        snd = [r["first_sound_s"] for r in vres if r.get("first_sound_s") is not None]
        print("  [assist] TALK LIVE VOICE TEST: done — %d of %d spoken back; first sound %s s after you stop"
              % (len(snd), len(vres), ", ".join(str(x) for x in snd) or "never"), flush=True)
        # MIC-2054l (Dave 21:55: "Inworld streaming voice"): the same questions with the service's own streaming voice
        opened3 = _rt.new_session(_assist, cfg, rnr, uinfo, globals().get("_ASSIST_HOME_NAME") or "", where,
                                  voice="provider")
        sres = _rt.selftest_voice(opened3, _call, _talklive_question_audio, _speak_time,
                                  log=lambda line: print(line, flush=True))
        snd = [r["first_sound_s"] for r in sres if r.get("first_sound_s") is not None]
        print("  [assist] TALK LIVE VOICE TEST (streaming voice): done — first sound %s s after you stop"
              % (", ".join(str(x) for x in snd) or "never"), flush=True)
        # MIC-2054q: talk-over — a long answer talked over by a second question, on a fresh streaming-voice session
        opened4 = _rt.new_session(_assist, cfg, rnr, uinfo, globals().get("_ASSIST_HOME_NAME") or "", where,
                                  voice="provider")
        _rt.selftest_cut_in(opened4, _call, _talklive_question_audio, log=lambda line: print(line, flush=True))
    except Exception as e:                                       # noqa: BLE001
        print("  [assist] TALK LIVE TEST failed: %s" % str(e)[:300], flush=True)
    finally:
        _talklive_test_lock.release()


def _unifi_link(replace=False, app=None):
    """REGISTER 1255/1256 — THE PLATFORM'S UNIFI CONNECTIONS COME FROM THE ONE UNIFI CARD (proos/unilink.py). `app`
    None = every app the console runs (Network, Protect), never replacing; `app` + `replace` = the installer's press for
    that one. After a Network replace the port controls Dave switched on (1221) are switched on again."""
    from proos import unilink as _ul
    if app is None:
        outs = {a: _unifi_link_one(False, a) for a in _ul.APPS}
        done = all(o.get("done") or str(o.get("skipped", "")).startswith("this console does not run") for o in outs.values())
        return {"done": done, "apps": outs,
                "skipped": next((o["skipped"] for o in outs.values() if str(o.get("skipped", "")).startswith("the UniFi card has no sign-in")), None)}
    return _unifi_link_one(replace, app)


def _unifi_link_one(replace, app):
    from proos import uniconsole as _uc, unilink as _ul
    try:
        from proos import platform_entries as _pe
        ph = _pe.host_of("unifi") or _pe.host_of("unifiprotect") or None
    except Exception:                                            # noqa: BLE001
        ph = None
    if not _creds.get(_uc.SVC_LOGIN):
        out = {"done": False, "skipped": "the UniFi card has no sign-in — nothing to do"}
        _unilink_state.update(at=time.time(), last=out)
        return out
    _uc.adopt_host(_creds, ph)
    h, _f = _uc.host(_creds, ph)
    apps = _uc.apps(_creds, h) if h else []
    req = lambda m, p, b=None: _client._req(m, p, b)             # noqa: E731
    try:
        out = _ul.ensure(_creds, req, _ws_call, apps, ph, replace=replace, app=app)
    except Exception as e:                                       # noqa: BLE001
        out = {"done": False, "error": str(e)[:200]}
    if replace and out.get("ok") and app == "network":
        for _i in range(9):                                      # the platform builds the new connection's controls
            time.sleep(10)
            try:
                if any(_port_control_of(e)[0] in ("port", "poe") for e in (_client.entity_registry() or [])):
                    break
            except Exception:                                    # noqa: BLE001
                pass
        try:
            done, failed = _enable_port_controls()
            out["port_controls_enabled"], out["port_controls_failed"] = len(done), len(failed)
        except Exception as e:                                   # noqa: BLE001
            out["port_controls_error"] = str(e)[:160]
    try:
        _unilink_state.update(at=time.time(), last=out, state=_ul.state(_creds, _ws_call, apps, app))
    except Exception:                                            # noqa: BLE001
        _unilink_state.update(at=time.time(), last=out)
    return out


def _port_map_now():
    """REGISTER 1219/1221: the live port map — (switches, why-not). Read fresh from the controller through ProOS's
    own console sign-in and joined to the platform's port controls. One reader for the Ports page, the switching
    route and the guard."""
    from proos import uniconsole as _uc, unifinet as _un
    try:
        from proos import platform_entries as _pe
        ph = _pe.host_of("unifi") or _pe.host_of("unifiprotect") or None
    except Exception:                                            # noqa: BLE001
        ph = None
    devs, why = _uc.get_json(_creds, ph, "/proxy/network/api/s/default/stat/device")
    if devs is None:
        return None, why, None
    cls, why2 = _uc.get_json(_creds, ph, "/proxy/network/api/s/default/stat/sta")
    try:
        ents = [e for e in (_client.entity_registry() or []) if e.get("platform") == "unifi"]
    except Exception:                                            # noqa: BLE001
        ents = []
    sw = _un.port_map((devs or {}).get("data") or [], ((cls or {}).get("data") if cls is not None else None),
                      ents, _box_ips())
    if cls is not None:
        _un.remember(sw)                 # register 1222: where each wired device was seen, with the time (never raises)
    return sw, None, (None if cls is not None else (why2 or "the client table was not read"))


def _client_history():
    """REGISTER 1222: the controller's own record of clients that are NOT online now (the ones a switched-off port
    takes away). Read only when a device is not in the live map; tolerant of which of its two doors answers."""
    from proos import uniconsole as _uc
    try:
        from proos import platform_entries as _pe
        ph = _pe.host_of("unifi") or _pe.host_of("unifiprotect") or None
    except Exception:                                            # noqa: BLE001
        ph = None
    for path in ("/proxy/network/v2/api/site/default/clients/history?withinHours=168&onlyNonBlocked=true",
                 "/proxy/network/api/s/default/stat/alluser?within=168"):
        d, _why = _uc.get_json(_creds, ph, path)
        rows = d if isinstance(d, list) else ((d or {}).get("data") if isinstance(d, dict) else None)
        if isinstance(rows, list) and rows:
            return rows
    return []


def _device_ids(entity):
    """(MACs, addresses) the platform holds for an entity's device: its device's network connections and any address
    the entity itself reports. What the platform says — nothing derived from names."""
    macs, ips = [], []
    try:
        ent = next((e for e in (_client.entity_registry() or []) if e.get("entity_id") == entity), None)
        did = ent.get("device_id") if ent else None
        if did:
            for d in (_client.device_registry() or []):
                if d.get("id") == did:
                    for pair in (d.get("connections") or []):
                        if isinstance(pair, (list, tuple)) and len(pair) > 1 and str(pair[0]).lower() in ("mac", "network_mac"):
                            macs.append(str(pair[1]).lower())
    except Exception:                                            # noqa: BLE001
        pass
    try:
        st = (_client.snapshot([entity]) or {}).get(entity) or {}
        a = st.get("attributes") or {}
        for k in ("ip", "ip_address", "host"):
            if a.get(k):
                ips.append(str(a[k]))
        if a.get("mac"):
            macs.append(str(a["mac"]).lower())
    except Exception:                                            # noqa: BLE001
        pass
    return macs, ips


def _device_port_facts(entity):
    """REGISTER 1222 — Assist's device_port: where this device is plugged in and what that port says NOW, from the
    live port map; when the device is not in it (a switched-off port takes it away), from the controller's own client
    history, else from where ProOS last saw it — said with its source and time. Never a guess."""
    import time as _t
    macs, ips = _device_ids(entity)
    if not macs and not ips:
        return {"entity_id": entity, "port": None,
                "note": "the platform holds no network address for this device, so its switch port cannot be found"}
    sw, why, why2 = _port_map_now()
    if sw is None:
        return {"entity_id": entity, "port": None, "note": "the switch port map could not be read: %s" % why}
    from proos import unifinet as _un
    s = p = how = None
    for m in (macs or [None]):
        s, p, how = _un.locate(sw, m, (ips or [None])[0])
        if p:
            break
    if not p:
        hist = _client_history()
        for m in (macs or [None]):
            s, p, how = _un.locate(sw, m, (ips or [None])[0], history=hist)
            if p:
                break
    if not p:
        return {"entity_id": entity, "port": None, "device_macs": macs,
                "note": "this device is not on any switch port ProOS can see (it may be wireless, or was never seen "
                        "while online); the controller keeps no port for it"}
    seen = how.get("seen")
    src = {"live": "the switch reports it on this port now",
           "controller": "not online now — the controller's own record says it was last on this port",
           "seen": "not online now — ProOS last saw it on this port"}[how["source"]]
    if seen:
        try:
            src += " (%s)" % _t.strftime("%d %b %H:%M", _t.localtime(float(seen)))
        except Exception:                                        # noqa: BLE001
            pass
    lock = p.get("lock") or (None if p.get("known") else "what this port carries is not known")
    return {"entity_id": entity, "device_macs": macs, "source": how["source"], "how_known": src,
            "switch": s.get("name"), "switch_mac": s.get("mac"), "switch_online": s.get("online"),
            "port": p.get("idx"), "port_switched_on": p.get("enabled"), "link": p.get("link"),
            "speed_mbps": p.get("speed"), "poe": p.get("poe"),
            "carries_now": [c.get("name") for c in p.get("carries") or []],
            "may_switch_off": lock is None, "lock": lock,
            "controls": {k: (v or {}).get("entity_id") and {"entity_id": v["entity_id"], "enabled": v.get("enabled")}
                         for k, v in (p.get("controls") or {}).items()},
            "to_act": "switch_port with this entity_id — it asks the person first"}


def _find_port(switches, mac, idx):
    m = str(mac or "").lower()
    for s in (switches or []):
        if s.get("mac") == m:
            for p in s.get("ports") or []:
                if p.get("idx") == idx:
                    return s, p
    return None, None


def _port_lock(mac, idx):
    """Why this switch port must not be switched off or power-cycled, or None when it may be. FAILS CLOSED: a map
    that cannot be read, a port not in it, or a port whose carriage is not known is refused."""
    try:
        sw, why, _ = _port_map_now()
    except Exception as e:                                       # noqa: BLE001
        sw, why = None, str(e)[:120]
    if sw is None:
        return "ProOS cannot read the switch's port map right now (%s), so it will not switch this port off" % (why or "no answer")
    s, p = _find_port(sw, mac, idx)
    if p is None:
        return "the controller does not report port %s on that switch" % idx
    if p.get("lock"):
        return p["lock"]
    if not p.get("known"):
        return "ProOS cannot read what port %s carries, so it will not switch it off" % idx
    return None


_PORT_ACTIONS = {
    # action: (control kind, service domain, service, guarded, what the map must then say)
    "port_off": ("port", "switch", "turn_off", True, lambda p: p.get("enabled") is False),
    "port_on": ("port", "switch", "turn_on", False, lambda p: p.get("enabled") is True),
    "poe_off": ("poe", "switch", "turn_off", True, lambda p: bool(p.get("poe")) and (p["poe"].get("mode") == "off" or not p["poe"].get("watts"))),
    "poe_on": ("poe", "switch", "turn_on", False, lambda p: bool(p.get("poe")) and p["poe"].get("mode") not in (None, "off")),
    "power_cycle": ("power_cycle", "button", "press", True, None),
}


def _port_act(mac, idx, action):
    """REGISTER 1221 — act on one switch port through the PLATFORM's own control, then read the port back.
    Turning off and power-cycling are refused on a locked or unreadable port (_port_lock, fails closed); turning on
    is always allowed. The answer says what the controller reports afterwards — "done" only when the map shows it."""
    import time as _t
    spec = _PORT_ACTIONS.get(action)
    if not spec:
        return {"ok": False, "why": "unknown action"}
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return {"ok": False, "why": "no port number"}
    kind, dom, svc, guarded, want = spec
    sw, why, _ = _port_map_now()
    if sw is None:
        return {"ok": False, "why": "the port map could not be read: %s" % why}
    s, p = _find_port(sw, mac, idx)
    if p is None:
        return {"ok": False, "why": "the controller does not report that port"}
    if guarded:
        lock = _port_lock(mac, idx)
        if lock:
            return {"ok": False, "refused": True, "why": "refused: " + lock}
    c = (p.get("controls") or {}).get(kind)
    if not c:
        return {"ok": False, "why": "the platform offers no %s control for this port" % kind.replace("_", "-")}
    if not c.get("enabled"):
        return {"ok": False, "why": "the platform's %s control for this port is switched off — switch on the platform's port controls first" % kind.replace("_", "-")}
    try:
        _client.call_service(dom, svc, c["entity_id"])
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "why": "the platform refused: %s" % str(e)[:160]}
    if want is None:
        return {"ok": True, "confirmed": None, "said": "pressed — the controller does not report a power-cycle as a state",
                "entity_id": c["entity_id"]}
    for _ in range(8):
        _t.sleep(2)
        sw2, _w, _x = _port_map_now()
        _s2, p2 = _find_port(sw2, mac, idx)
        if p2 is not None and want(p2):
            return {"ok": True, "confirmed": True, "port": p2, "entity_id": c["entity_id"]}
    return {"ok": True, "confirmed": False, "entity_id": c["entity_id"],
            "said": "the platform took the command but the controller did not report the change within 16 seconds"}


def _box_ips():
    """The platform host's own addresses (Supervisor network/info) — so no
    caller ever switches off the port the box itself hangs off. Best effort."""
    out = []
    try:
        info = _sv("GET", "/network/info") or {}
        for itf in ((info.get("data") or info).get("interfaces") or []):
            for a in ((itf.get("ipv4") or {}).get("address") or []):
                out.append(str(a).split("/")[0])
    except Exception:  # noqa: BLE001
        pass
    return out


def ensure_witness_evidence(reason=""):
    """Turn the certified network provider's traffic sensors back on, then bind
    every uncovered source — ProOS repairing its own evidence (register 147).

    Dave, 14 Aug 2026: "I said the UniFi is supposed to be auto enabled for
    Allow bandwidth sensors." A factory reset drops that option (prepare.py has
    said so in writing since 4 Aug), which zeroes every traffic sensor, which
    unbinds every witness. This runs where that damage happens — boot, factory
    reset, and post-commission refresh — so the installer never meets the
    consequence at all. Never raises; a failure is journalled and the honest
    Health card stays up.
    """
    if _netev_mod is None or _client is None:
        return {"ok": False, "did": "unavailable"}
    out = {}
    try:
        from proos import prepare as _prep_mod
        out = _netev_mod.ensure_traffic_sensors(_client, _prep_mod) or {}
        if out.get("did") == "enabled":
            print("  [witness] enabled %s traffic sensors (%s)"
                  % (out.get("provider"), reason or "startup"), flush=True)
            time.sleep(3)          # let the reloaded entry publish its sensors
        b = _netev_mod.autobind(_client, project)
        out["bound"] = b.get("bound") or {}
        out["uncovered"] = b.get("uncovered") or []
        if out["bound"] and _journal_mod is not None:
            _journal_mod.emit("site", "self_heal",
                              {"action": "witness_autobind",
                               "count": len(out["bound"]),
                               "reason": reason or "startup"})
            print("  [witness] bound %d source(s) automatically"
                  % len(out["bound"]), flush=True)
    except Exception as e:                                       # noqa: BLE001
        print("  [witness] self-heal failed: %s" % e, flush=True)
        out = {"ok": False, "did": "error", "why": str(e)}
    # NEVER SILENT (register 148). The first cut printed only on success, so a
    # self-heal that found no provider — the exact thing that happened on Dave's
    # box — said nothing at all, and the log gave no way to tell "nothing to do"
    # from "could not". A repair that reports nothing is the fault class this
    # product exists to kill.
    print("  [witness] self-heal (%s): %s%s"
          % (reason or "startup", out.get("did") or "?",
             (" — " + out["why"]) if out.get("why") else ""), flush=True)
    return out


# ── THE PHYSICAL PORT READING (Dave's law, 16 Aug 2026) ─────────────────────
# "This entire product is based on building a toolbox of PHYSICAL tools…
#  NOTHING is virtual — so if built this way, nothing can physically give
#  incorrect information."
#
# The controller is the thing the cables plug into. It knows, per port, whether
# there is link, whether the port is enabled, and whether PoE watts are
# actually flowing. That is present-tense electrical state — the opposite of a
# class fact about what a kind of device probably does when it is off.
#
# Cached for _PORT_TTL so the 5-second watch loop never becomes a controller
# poll. Fails to None at every layer: no controller, no credentials, an
# unknown device or a wireless one all mean "ProOS cannot see the port", which
# is a different answer from "the port is down" and must never be confused
# with it.
# STAGE 7 BUILD 1 (16 Aug 2026, Dave's switch-test ruling): 15s, was 60.
# His stopwatch run showed Pro trailing native HA by minutes on a dead
# switch, and this cache was the first of the added delays — the
# controller had already spoken and ProOS sat on the reading for up to a
# minute. One controller poll per 15s is nothing for a local UniFi.
_PORT_TTL = 15.0
# REGISTER 1021 (26 Oct 2026, audit 1013 step 5): the switch-port reader is GONE. Since register 691 ProOS does not
# sign in to the UniFi controller, and the platform does not say which switch port a device is plugged into, so
# these readers had returned None on their first line for three weeks while ~90 lines below each still read as live:
# the controller-table cache, the remembered-port store (device_ports.json) and the port lookups. They are deleted.
# What is left says so honestly: no port reading, no physical-toolbox sentence. The watcher's and monitor's
# port-aware verdicts (the switch test's "no network path", "sources disagree -> ask") are DORMANT, not deleted —
# they embody Dave's rulings (16 Aug, 3 Oct) and wait for a platform source of port readings; with no source they
# are never reached (port_fn / PORTS_FN are not wired).


# ── ACTIVITY RECORDER (Stage 7 build 2, 16 Aug 2026 — Dave's ruling) ─────────
# "Shouldn't the Master Log be the same as native activity?" — for everything
# ProOS is responsible for, yes. The stream already hears every transition;
# this writes the ones in scope (watched devices + committed AV members) into
# the journal as `activity` rows — name, room, from → to — so the Master Log
# and room pages read like the platform's own activity without an installer
# ever leaving Pro. Tech/installer scope by construction (only these rows are
# recorded); the Developer everything-view reads the platform's own logbook
# and is a separate build. The rows carry ProOS words only.
_act_last: dict = {}          # entity -> last recorded state
_act_scope: dict = {"ts": 0.0, "map": {}}   # entity -> (name, room_slug)
_ACT_SCOPE_TTL = 60.0         # scope rebuild cadence (plumbing, not a claim)


def _platform_name(eid):
    """What the platform calls an entity — its live friendly_name — or the
    entity id itself. Never a name invented from the id (register 440): the
    Master Log used to show names the platform never produced."""
    try:
        st = globals().get("_ha_stream")
        if st is not None:
            rec = (st.snapshot([eid]) or {}).get(eid) or {}
            if not rec.get("missing"):
                fn = (rec.get("attributes") or {}).get("friendly_name")
                if fn:
                    return str(fn)
    except Exception:                                            # noqa: BLE001
        pass
    return eid


def _activity_scope():
    now = time.time()
    if now - _act_scope["ts"] < _ACT_SCOPE_TTL and _act_scope["map"]:
        return _act_scope["map"]
    m = {}
    # REGISTER 440: the scope is keyed by the room's AREA ID (the watch
    # carries it), never a slug of its name; and an entity's name is what the
    # platform calls it — never invented from its id (see _platform_name).
    try:
        w = globals().get("_watcher")
        for wt in (getattr(w, "watches", None) or []):
            e = wt.get("entity")
            if e:
                m[e] = (wt.get("name") or _platform_name(e),
                        wt.get("area_id") or "site")
    except Exception:                                            # noqa: BLE001
        pass
    try:
        proj = project.load() or {}
        for key, rec in (proj.get("areas") or {}).items():
            if not (rec and rec.get("committed")):
                continue
            slug = rec.get("area_id") or key
            for e in project._area_members(rec):
                if e and e not in m:
                    nm = ((rec.get("meta") or {}).get(e) or {}).get("name")
                    m[e] = (nm or _platform_name(e), slug)
    except Exception:                                            # noqa: BLE001
        pass
    # REGISTER 1028 (Dave, 27 Oct: device activity for EVERY room device, not just the watched ones — "reporting in our
    # logs what is in the platform's logs"): every enabled entity of a device assigned to a room (the entity's own area
    # first, else its device's), named as the platform names it, in that room. Continuous sensors are left out in
    # _activity_record exactly as the platform's own activity log leaves them out.
    try:
        c = globals().get("_client")
        if c is not None:
            devs = {d.get("id"): d for d in (c.device_registry() or [])}
            for e in (c.entity_registry() or []):
                eid = e.get("entity_id")
                if not eid or eid in m or e.get("disabled_by"):
                    continue
                aid = e.get("area_id") or (devs.get(e.get("device_id")) or {}).get("area_id")
                if aid:
                    m[eid] = (_platform_name(eid), aid)
    except Exception:                                            # noqa: BLE001
        pass
    _act_scope.update({"ts": now, "map": m})
    return m


def _activity_seed():
    """REGISTER 1028a — measured on the box after 1.0.1156: the first change of every device after a Core restart was
    dropped as a "first sighting" (the front door camera's person detection, 12:16), because the recorder did not yet
    know what came before. The live stream holds every state; seeding the recorder from it the moment it starts means the
    first real change after a restart is recorded, as the platform's own activity log records it."""
    s = globals().get("_ha_stream")
    if s is None:
        return 0
    scope = _activity_scope()
    snap = s.snapshot(list(scope)) or {}
    n = 0
    for eid, rec in snap.items():
        if eid not in _act_last and not (rec or {}).get("missing") and (rec or {}).get("state") is not None:
            _act_last[eid] = rec.get("state")
            n += 1
    return n


def _activity_record(eid):
    """One journal `activity` row per real transition of an in-scope entity.
    First sight seeds silently (the boot snapshot is not news); repeats and
    out-of-scope entities write nothing."""
    scope = _activity_scope()
    ent = scope.get(eid)
    if not ent:
        return
    s = globals().get("_ha_stream")
    if s is None:
        return
    try:
        _rec = (s.snapshot([eid]) or {}).get(eid) or {}
        new = _rec.get("state")
    except Exception:                                            # noqa: BLE001
        return
    # REGISTER 1028: the platform's own activity-log rule — a sensor reporting a continuous reading (it carries a unit or
    # a state class) is not an activity; the platform's log leaves it out, so ProOS's does too.
    _att = _rec.get("attributes") or {}
    if eid.startswith("sensor.") and (_att.get("unit_of_measurement") or _att.get("state_class")):
        return
    old = _act_last.get(eid)
    _act_last[eid] = new
    if old is None or old == new or new is None:
        return
    if _journal_mod is not None:
        name, slug = ent
        _journal_mod.emit(slug, "activity",
                          {"entity": eid, "name": name,
                           "from": old, "to": new})


def _controller_gear():
    """REGISTER 691 (Dave, 6 Oct 2026: "Just do what the platform does why rebuild it").
    The network gear — each switch and access point and whether it is online — read from
    the PLATFORM'S OWN UniFi Network integration: its device trackers for the controller's
    devices (unique id = the device's MAC; home = online, not_home = offline, anything
    else = unknown). ProOS no longer signs in to the controller itself. None when the
    home has no network integration or it lists no gear: the caller claims nothing."""
    try:
        reg = _client.entity_registry() or []
        st = {x.get("entity_id"): x for x in (_all_states(_client) or [])}
    except Exception:                                            # noqa: BLE001
        return None
    try:
        devname = {d.get("id"): (d.get("name_by_user") or d.get("name")) for d in (_client.device_registry() or [])}
    except Exception:                                            # noqa: BLE001
        devname = {}
    gear = {}
    _loaded = None          # 926l: the UniFi entries' states, read once and only if a tracker is a restored placeholder
    for e in reg:
        eid = e.get("entity_id") or ""
        uid = str(e.get("unique_id") or "")
        if e.get("platform") != "unifi" or not eid.startswith("device_tracker."):
            continue
        if uid.startswith("default-") or uid.count(":") != 5:
            continue                       # a client of the network, not its gear
        s_ = st.get(eid) or {}
        state = s_.get("state")
        # REGISTER 926l (Dave, 17 Oct 19:10: "I have removed the US 24 PoE 250W from the controller and done a reload and
        # incident is still there"). Read on the box: after the reload the tracker reads "unavailable" with the platform's
        # own `restored: true` — the mark for an entity NO integration is providing, written from the registry (the UniFi
        # integration does not purge a deleted device's entities) — while the UniFi entry reads "loaded". A reload's own
        # one-second blip carries the same mark, but then the entry is not loaded. So: restored while its integration is
        # loaded = the controller no longer lists it — not gear, no card (Dave's ruling: deleted from the controller → no
        # incident). Restored while the integration is reloading = unknown, as before. The entries are read only when a
        # tracker carries the mark, never on every sweep.
        if (s_.get("attributes") or {}).get("restored"):
            if _loaded is None:
                try:
                    _loaded = {x.get("entry_id"): x.get("state") for x in (_client.config_entries("unifi") or [])}
                except Exception:                                # noqa: BLE001
                    _loaded = {}
            if _loaded.get(e.get("config_entry_id")) == "loaded":
                continue
        online = True if state == "home" else (False if state == "not_home" else None)
        # REGISTER 899 (seen on the box 16 Oct, Dave 13:25 "fix the switches name"): the UniFi integration names its
        # tracker after the device, so the platform's friendly name is the device name twice ("Bedroom - TV Bedroom - TV").
        # The gear is named once: the installer's own name for the entity, else the device's name, else the tracker's.
        name = e.get("name") or devname.get(e.get("device_id")) or e.get("original_name") \
            or (s_.get("attributes") or {}).get("friendly_name") or uid
        gear[uid.lower()] = {"name": name, "type": "", "online": online, "entity": eid}
    return gear or None


def _gear_history(entity):
    """REGISTER 926 item 4: one gear tracker's recorder history, oldest first, as [(epoch, state), ...] — whatever the
    box keeps (asked from 30 days back). None when the recorder can't be read: the gear card then says it could not
    read how long, never a number of its own."""
    # 926g: the platform's history answers ONE DAY from the start unless an end is given (read on the box: 30 days back
    # with no end → [] ; with end_time=now → every row). The end is always now.
    _now = datetime.datetime.now(datetime.timezone.utc)
    start = (_now - datetime.timedelta(days=30)).isoformat()
    path = ("/api/history/period/%s?filter_entity_id=%s&end_time=%s&minimal_response&no_attributes"
            % (quote(start), quote(entity, safe="._"), quote(_now.isoformat())))
    try:
        data = _client._req("GET", path)
    except Exception:                                            # noqa: BLE001
        return None
    if not isinstance(data, list):
        return None
    rows = []
    for series in data:
        for r in (series or []):
            lc = (r or {}).get("last_changed") or (r or {}).get("last_updated")
            try:
                rows.append((datetime.datetime.fromisoformat(str(lc).replace("Z", "+00:00")).timestamp(), r.get("state")))
            except Exception:                                    # noqa: BLE001
                continue
    rows.sort()
    return rows


def _network_integration_present():
    """691: does this home have a UniFi Network integration at all? The platform's own
    entries, read every call."""
    try:
        return any(x.get("domain") == "unifi" for x in (_client.config_entries() or []))
    except Exception:                                            # noqa: BLE001
        return True    # can't tell → the gear check keeps its honest blind card


def _device_port_reading(entity):
    """No switch-port reading exists (691: the platform does not report ports per device). Always None."""
    return None


def _physical_status():
    """691: switch-port readings came from ProOS's own controller sign-in, which is gone. Nothing to fix, so no
    sentence: surfaces show nothing rather than an instruction that cannot be followed."""
    return {"available": False, "why": "", "not_provided": True}


def apply_auto_reachability():
    """Derive a device-IP reachability map from HA's own registries and merge it
    UNDER the installer's manual `reachability` config (manual always wins), then
    hand the merged map to the Watcher and every RoomController. This is what
    makes the two-signal awareness automatic: add a device to HA, and its second
    signal appears with no ProOS configuration. Safe if netmap/stores are absent
    -- it just leaves the manual map untouched. Runs at boot and on
    POST /reachability/refresh (e.g. after commissioning a new device)."""
    if _cfg is None:
        return {"auto": 0, "manual": 0, "total": 0}
    # REGISTER 1327 (13 Nov 2026): an EMPTY manual layer stays empty. `_reach_manual or reachability` read an empty
    # manual layer ({} is falsy) as "not yet remembered" and took the whole PREVIOUS MERGED map as manual — so the
    # first re-derivation after Core started froze whatever the map held then (73 entries, before the UniFi trackers
    # were read) as the installer's own settings, and "manual always wins" kept 27 devices off their UniFi tracker
    # for good: Health leaned on the retired copies' dead Connection sensors (read on Dave's box, 13 Nov 06:40).
    manual = dict(_cfg["_reach_manual"] if "_reach_manual" in _cfg else (_cfg.get("reachability") or {}))
    auto = {}
    if netmap is not None:
        try:
            auto = netmap.harvest(client=_client)
        except Exception as e:
            print(f"  reachability · auto-harvest failed ({e}); manual only", flush=True)
        # Overlay UniFi client trackers as the AUTHORITATIVE second-signal (home/not_home),
        # joined by IP. The controller's presence beats a TCP probe, so it takes precedence
        # over the ip-probe spec; a manual override still wins over everything (merged below).
        try:
            _tr = netmap.harvest_unifi_trackers(_client, auto)
            if _tr:
                auto = {**auto, **_tr}
                print(f"  reachability · {len(_tr)} device(s) matched to a UniFi client tracker", flush=True)
        except Exception as e:
            print(f"  reachability · UniFi tracker harvest failed ({e})", flush=True)
    merged = {**auto, **manual}                 # manual overrides auto per entity
    _cfg["reachability"] = merged
    _cfg["_reach_manual"] = manual              # remember the pure manual layer
    _cfg["_reach_auto"] = auto                  # ...and the auto layer, for /reachability
    if _watcher is not None:
        _watcher.reach_map = merged
    for c in _controllers.values():
        try:
            c.reachability = merged
        except Exception:
            pass
    # REGISTER 448: only a platform sensor is a witness; an address alone is
    # single-signal and the count says so — no probe stands in for a witness.
    # REGISTER 455 (14 Sep 2026): and the count is taken over WHAT THE WATCHER
    # ACTUALLY USES. This line counted the config map alone, so the witnesses
    # discovery binds to the watch itself — a device's own connection sensor —
    # were invisible to it: Health said "5 confirmed two ways" (true) while
    # this line said "0 with a platform witness" (this map's truth, not the
    # product's). One question, one answer; the map's own totals stay, named
    # as the map's.
    from proos import reachability as _rmod
    _rows = _watcher.reach_specs() if _watcher is not None else [
        {"entity": e, "witness": _rmod.is_witness(sp), "source": "config"}
        for e, sp in merged.items()]
    _wit = sum(1 for r in _rows if r["witness"])
    _own = sum(1 for r in _rows if r["witness"] and r.get("source") == "device")
    _ownp = (", %d bound to the device itself" % _own) if _own else ""
    print(f"  reachability · {len(auto)} auto + {len(manual)} manual = "
          f"{len(merged)} configured; watching {len(_rows)} "
          f"device{'' if len(_rows)==1 else 's'}: {_wit} with a platform "
          f"witness (tracker/ping/connection{_ownp}), "
          f"{len(_rows) - _wit} address only (single-signal)",
          flush=True)
    return {"auto": len(auto), "manual": len(manual), "total": len(merged)}


# ── Factory reset ───────────────────────────────────────────────────────────
# "Reset this home" restores a clean Home Assistant Core state from a partial
# backup shipped in the image (named below). HA Core only: the OS and this add-on
# are left untouched, so nothing has to be reinstalled. A recovery point of the
# CURRENT home is taken first; both backups live in /backups (outside /config),
# so they survive the restore and an accidental reset is always recoverable.
# Needs hassio_api + hassio_role:manager in config.yaml.
BASELINE_NAME = "proos-baseline"
SUPERVISOR = "http://supervisor"

# The certified ProOS Music add-on — the white-label re-skin of the Music
# Assistant server, published from Dave's repo (b333b432). Core owns the
# integration that bridges it into HA; this slug drives the Supervisor
# running/stopped/install checks. (The upstream community add-on was
# d5369777_music_assistant; we now ship our own pinned wrapper.)
MA_ADDON_SLUG = "b333b432_proos_music"
# Store repository the ProOS Music add-on ships from — registered on demand so a
# fresh installer box can install it without the installer touching the HA store UI.
MA_ADDON_REPO = "https://github.com/daveneill/proos-addons"

# White-label: every backup ProOS creates is encrypted with this key, so a
# downloaded .tar can't be opened to inspect dashboards/config/automations
# (only backup.json metadata stays readable) and restore only works through
# ProOS. Override per-fleet via the add-on's masked `backup_password` option.
BACKUP_PASSWORD = "PrOoS-bk-9Fq2xT7m"


def _enc(payload):
    """Add the encryption password to a create-backup payload."""
    if BACKUP_PASSWORD:
        payload = dict(payload)
        payload["password"] = BACKUP_PASSWORD
    return payload


class _DualStackServer(ThreadingHTTPServer):
    """REGISTER 947 — Core answers on IPv6 as well as IPv4. Dave, 18 Oct: http://proos.local/pro "dropped the connection"
    in Safari while the same page by the box's number (192.168.8.120) opened. A name on the home network is found by
    multicast DNS, which gives the box's IPv6 address too, and Safari connects over IPv6 first; the Supervisor publishes
    an add-on's ports on IPv6 and hands those connections to the add-on's own IPv6 address — where Core, bound to IPv4
    only (0.0.0.0), was not listening, so the connection was taken and dropped. Chrome reached it over IPv4. One socket
    for both (IPV6_V6ONLY off) — the standard way a server answers by name on any browser."""
    address_family = socket.AF_INET6

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except Exception:  # noqa: BLE001
            pass
        super().server_bind()


def _proos_server(port, handler):
    """Core's listener on `port`: IPv6 and IPv4 together; IPv4 alone only where the box has no IPv6 at all."""
    try:
        return _DualStackServer(("::", port), handler)
    except OSError as e:
        if e.errno in (48, 98):          # the port is taken — the caller says so; never hidden behind a fallback
            raise
        return ThreadingHTTPServer(("0.0.0.0", port), handler)


def _sv(method, path, payload=None, timeout=120):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(SUPERVISOR + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + os.environ.get("SUPERVISOR_TOKEN", ""))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode()
    d = json.loads(raw) if raw else {}
    if d.get("result") != "ok":
        raise RuntimeError(f"supervisor {path}: {d}")
    return d.get("data", {})


def _music_filters(path):
    """Query string -> engine args for the Music Mirror reads. Scalars ride to
    the engine as it expects: limit/offset as ints, favorite as a bool, the rest
    as strings — one value per key. The command name is fixed by the route, so
    passing the caller's filters straight through cannot change WHICH command
    runs (Stage 1: mirror the engine, guard the surface)."""
    out = {}
    for k, v in parse_qs(urlparse(path).query).items():
        val = v[0] if v else ""
        if k in ("limit", "offset"):
            try:
                out[k] = int(val)
            except (TypeError, ValueError):
                continue
        elif k in ("favorite", "favourite", "in_library"):
            out[k] = val.lower() in ("1", "true", "yes")
        else:
            out[k] = val
    return out


def _music_log_tail(lines=400):
    """Recent ProOS Music add-on log text, or '' off-Supervisor. The logs
    endpoint returns PLAIN TEXT, not the JSON envelope _sv() expects, so it
    gets its own tiny fetch. Read-only, ~once a minute, and never raises:
    healthmon treats a blind check as 'say nothing', never as a fault."""
    if not os.environ.get("SUPERVISOR_TOKEN"):
        return ""
    try:
        req = urllib.request.Request(
            SUPERVISOR + "/addons/%s/logs" % MA_ADDON_SLUG, method="GET")
        req.add_header("Authorization",
                       "Bearer " + os.environ.get("SUPERVISOR_TOKEN", ""))
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode("utf-8", "replace")
        tail = raw.splitlines()[-int(lines):]
        return "\n".join(tail)
    except Exception:                                            # noqa: BLE001
        return ""


def _music_provider_health(provs):
    """Attach each music service's PLAYBACK health to its own row.

    Dave, 13 Aug 2026 (register 127): "even if I go into Music services there
    is no errors". Music Assistant reports no `last_error` for a service whose
    Web-API half still answers, so a revoked STREAMING credential (Spotify
    librespot INVALID_CREDENTIALS) left the row looking perfectly healthy.
    The evidence is the engine's own log, read through the SAME detector the
    Health card uses — healthmon.provider_stream_faults — so the row and the
    card cannot hold two opinions about one service. Additive and fail-open:
    no healthmon, no log or no fault leaves every row exactly as MA sent it."""
    try:
        faults = _healthmon_mod.provider_stream_faults(_music_log_tail())
    except Exception:                                            # noqa: BLE001
        return provs
    if not faults:
        return provs

    def _norm(s):
        return re.sub(r"[^a-z0-9]", "", str(s or "").lower())

    by_key = {_norm(k): (k, v) for k, v in faults.items()}
    for p in provs or []:
        if not isinstance(p, dict):
            continue
        hit = by_key.get(_norm(p.get("name"))) or by_key.get(
            _norm(p.get("domain")))
        if not hit:
            continue
        prov, f = hit
        w = _healthmon_mod.provider_fault_words(prov, f.get("at"))
        p["health"] = {"state": "stream_refused", "headline": w["headline"],
                       "note": w["note"], "fix_here": w["fix_here"],
                       "at": f.get("at"), "evidence": f.get("line")}
    return provs


def _music_restart():
    """Restart the ProOS Music add-on — the repair for a wedged engine
    (healthmon check #8). Raises on failure so the caller reports honestly."""
    _sv("POST", "/addons/%s/restart" % MA_ADDON_SLUG, timeout=300)
    return True


def _addon_state(slug):
    """Supervisor add-on state ('started'/'stopped'/...), or 'unknown' off add-on."""
    if not os.environ.get("SUPERVISOR_TOKEN"):
        return "unknown"
    try:
        return _sv("GET", f"/addons/{slug}/info").get("state", "unknown")
    except Exception:
        return "unknown"


# The four stores ProOS keeps ABOUT MA now have ONE definition, in
# proos/mastore.py — which also owns forget(), the unlink that did not exist
# until register 134 (Dave: "when we add or remove it, is it really removing
# everything?" — it was not).
# REGISTER 439: Core keeps NO record of where ProOS Music is. The platform's
# own music_assistant entry holds the url (and, when the flow stored one, the
# token); the Supervisor's discovery message is the token's source of truth.
# Both are read on every use. What survives between calls is a memory in this
# PROCESS only — which host:port last answered the handshake for the token in
# hand — so the healthy path costs no probe; a restart re-derives it from the
# platform, and a changed token or a failed call throws it away. There is no
# ma_conn.json any more.
_MA_WHERE = {"token": None, "host": None, "port": None}
_MA_WHERE_LOCK = threading.Lock()
from proos import reach as _reach_mod          # noqa: E402
_MA_REACH = _reach_mod.Backoff("ProOS Music")   # register 437: a silent Music never holds a call


def _ma_where():
    """(url, token) the platform itself uses for ProOS Music — its entry first,
    the Supervisor discovery message filling in what the entry lacks.
    REGISTER 761 (music design stage 6 — ProOS Music is optional, off by default): with no
    entry, ProOS Music is simply not added. The platform's entry is the link (the 13 Sep
    mirror ruling), so with no entry the Supervisor's discovery is not asked — read on Dave's
    box, that ask was refused (HTTP 401) and logged, with "no entry yet", every time anything
    looked: a home without ProOS Music must not be told, over and over, that it is missing."""
    try:
        st = _ma_token_from_storage()
    except Exception:  # noqa: BLE001
        st = None
    if st and not st[1]:
        disc = _ma_from_discovery()
        if disc:
            st = (st[0] or disc[0], st[1] or disc[1])
    return st


def _load_ma_conn():
    """(host, port, token) for the platform's own Music link, or None when the
    platform has no link. Proves host:port once per token, in memory."""
    st = _ma_where()
    if not st:
        return None
    url, token = st
    with _MA_WHERE_LOCK:
        if _MA_WHERE["host"] and _MA_WHERE["token"] == token:
            return (_MA_WHERE["host"], _MA_WHERE["port"], token)
    try:
        _MA_REACH.check()
    except _reach_mod.Unreachable:
        return None
    found = _ma_validate_and_persist(token, url)
    if found:
        _MA_REACH.ok()
    else:
        _MA_REACH.failed("no reachable host accepted the platform's token")
    return found


def _save_ma_conn(host, port, token):
    """Remember, in this process only, which host:port answered for the token."""
    with _MA_WHERE_LOCK:
        _MA_WHERE.update({"token": token, "host": host, "port": int(port) if port else port})


def _forget_ma_conn():
    """A call to Music failed: the memory is no longer proven. Next use re-derives."""
    with _MA_WHERE_LOCK:
        _MA_WHERE.update({"token": None, "host": None, "port": None})


# Admin token: MA gates provider config WRITES (config/providers/save) behind an
# admin user. Core's discovery/HA-integration token authenticates as the system
# user (read + OAuth only), so saves are refused. The installer pastes a
# long-lived token from MA's User Management once; Core then authenticates as
# that admin for all MA commands. Stored apart from the read conn so it can be
# rotated/cleared independently.
_MA_ADMIN_FILE = mastore.path("ma_admin.json")


def _load_ma_admin_token():
    try:
        with open(_MA_ADMIN_FILE) as f:
            t = (json.load(f) or {}).get("token")
        return t or None
    except Exception:
        return None


def _save_ma_admin_token(token):
    with open(_MA_ADMIN_FILE, "w") as f:
        json.dump({"token": token}, f)


def _clear_ma_admin_token():
    try:
        os.remove(_MA_ADMIN_FILE)
    except FileNotFoundError:
        pass


def _ma_validate_admin_token(token):
    """Confirm MA accepts the token on the reachable host/port, then persist it.
    A clean connect proves the token authenticates; admin-role is confirmed in
    practice by the save that follows."""
    base = _load_ma_conn()
    if not base:
        _ma_conn()  # establish the read conn (host/port) first
        base = _load_ma_conn()
    if not base:
        return False
    h, p, _ = base
    try:
        with MaClient(h, p, token, timeout=5):
            pass
        _save_ma_admin_token(token)
        return True
    except Exception:
        return False


# REGISTER 445 (13 Sep 2026, Build E): the "admin user" identity that Core
# presented as X-Remote-User-* headers on the engine's ingress listener is
# gone with the channel. ma_admin.json holds one thing — the admin token an
# installer pasted from the engine's own User Management, ProOS's own
# credential — and a "user" object a previous build wrote is dropped at boot.


def _strip_ma_admin_user():
    try:
        with open(_MA_ADMIN_FILE) as f:
            data = json.load(f) or {}
    except Exception:  # noqa: BLE001
        return False
    if "user" not in data:
        return False
    data.pop("user", None)
    if data.get("token"):
        with open(_MA_ADMIN_FILE, "w") as f:
            json.dump(data, f)
    else:
        os.remove(_MA_ADMIN_FILE)
    print("  music · admin-user identity dropped (register 445): the ingress "
          "channel is gone", flush=True)
    return True


_strip_ma_admin_user()


# ── Room-speaker allowlist ────────────────────────────────────────────────
# ProOS curates which MA players are real room speakers (vs the TVs/Macs MA
# auto-discovers). The homeowner dashboard shows only these. Held in ProOS, not
# MA — no admin write to MA needed.
# REGISTER 451: the speaker and genre stores are read and written through
# mastore alone — server.py carried a second copy of each helper (one of
# them called by nothing). One mechanism, one file.
_MA_ADDON_SLUG = "b333b432_proos_music"
_MA_API_PORT = 8095  # MA public API: /ws (WebSocket) + REST
# HA's config dir mounts at /homeassistant on current Supervisor map schemas and
# at /config on legacy interpretation — the SAME resolution _HA_CONFIG_DIR uses.
# Hardcoding /homeassistant here broke every .storage read on boxes where the
# mount is /config: the MA link failed with "config store not visible" even
# though factory reset (which uses _HA_CONFIG_DIR) worked fine on the same box.
_HA_STORAGE_DIR = ("/homeassistant" if os.path.isdir("/homeassistant/.storage")
                   else "/config") + "/.storage"
_HA_STORAGE_ENTRIES = _HA_STORAGE_DIR + "/core.config_entries"


# One reserved, non-existent entity id. Used as the include-list when the
# bridge should expose nothing: an include filter that matches no real entity
# bridges nothing — whereas an *empty* include list makes HA expose EVERYTHING
# (HomeKit's "no filter = all bridgeable" trap). Never name a real entity this.
_HOMEKIT_NONE_SENTINEL = "sensor.proos_homekit_none"
from proos import homekitacc as _hkacc         # noqa: E402 — 970p, devices Apple pairs on their own


def _homekit_wide_open(filt):
    """True if a HomeKit filter has no explicit entity selection — i.e. it
    exposes everything (default domains, or all bridgeable for an empty filter).
    A real installer selection sets include_entities or exclude_entities (the
    sentinel counts as a selection), so those are treated as configured."""
    filt = filt or {}
    return not filt.get("include_entities") and not filt.get("exclude_entities")


def _homekit_brand(name="ProOS", title="ProOS Apple Home", entry_id=None):
    """White-label the HomeKit bridge so Apple Home shows 'ProOS', not the
    auto-generated 'HASS Bridge' name, AND guarantee the opt-in exposure model.
    HA's API can't change a bridge's name (config_entries/update only touches the
    title), so Core rewrites the name in the config-entries store in place; the
    caller then restarts HA so the bridge re-advertises. Do this while the bridge
    is UNPAIRED — renaming after pairing forces a re-pair.

    Exposure clamp: a freshly-created bridge is "wide open" (HA exposes every
    entity in its default domains). ProOS publishes opt-in — nothing until the
    installer enables devices. A *separate* filter write during publish races
    HA's own save of the just-created entry and gets silently reverted (the
    symptom: bridge ends up named ProOS but still exposing everything). So we
    fold the "expose nothing" clamp into THIS write: if the filter has no
    explicit entity selection, set it to the sentinel here, atomically with the
    name, so it lands last and survives the restart. A real selection
    (include_entities/exclude_entities set) is never touched — this won't wipe
    devices an installer has enabled, so it's safe on the rename button too.

    Needs homeassistant_config:rw. Backs up, validates, atomically replaces.
    Returns the number of homekit entries renamed (0 if already branded)."""
    with open(_HA_STORAGE_ENTRIES) as f:
        d = json.load(f)
    entries = d["data"]["entries"]
    total = len(entries)
    renamed = 0
    changed = False
    for e in entries:
        if e.get("domain") != "homekit":
            continue
        if entry_id and e.get("entry_id") != entry_id:
            continue
        if not entry_id and _hkacc.is_accessory_entry(e):
            continue    # 970p: a device's own accessory is never renamed "ProOS" or clamped to the bridge's filter
        data = e.setdefault("data", {})
        if data.get("name") != name:
            data["name"] = name
            renamed += 1
            changed = True
        if e.get("title") != title:
            e["title"] = title
            changed = True
        # Clamp a wide-open bridge to expose nothing, in this same write.
        o = e.setdefault("options", {})
        if _homekit_wide_open(o.get("filter")):
            o["mode"] = o.get("mode", "bridge")
            o["devices"] = o.get("devices", [])
            o["filter"] = {
                "include_domains": [],
                "include_entities": [_HOMEKIT_NONE_SENTINEL],
                "exclude_domains": [],
                "exclude_entities": [],
            }
            changed = True
    if changed:
        try:
            shutil.copy(_HA_STORAGE_ENTRIES, _HA_STORAGE_ENTRIES + ".proosbak")
        except Exception:
            pass
        tmp = _HA_STORAGE_ENTRIES + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        with open(tmp) as f:
            json.load(f)  # re-parse to prove the file is valid before swapping
        assert len(d["data"]["entries"]) == total
        os.replace(tmp, _HA_STORAGE_ENTRIES)
    return {"renamed": renamed, "changed": changed}



# ── Android TV app list ──────────────────────────────────────────────────────
# The Android TV Remote integration keeps each box's launchable apps in its
# config-entry OPTIONS ({"apps": {package_id: {"app_name": ...}}}) and publishes
# them as source_list. Nothing discovers them automatically, so ProOS LEARNS
# them: the media player reports the package id of whatever is open on screen
# (app_id), so opening an app once is proof it's installed and we capture it.
#
# The list MUST be written through the integration's own options flow. Editing
# .storage/core.config_entries directly looks like it works and does nothing:
# HA holds config entries in MEMORY, an entry reload re-reads memory (not the
# file), and HA's next save rewrites the file — the edit silently disappears.
# (The HomeKit filter gets away with a direct write only because it is followed
# by a full HA restart.) So we drive exactly what the "Configure" button does:
#
#   POST /api/config/config_entries/options/flow  {"handler": entry_id} -> "init"
#   POST .../options/flow/<flow_id>  {"apps":"add_new","enable_ime":x}  -> "apps"
#   POST .../options/flow/<flow_id>  {"app_id":pkg,"app_name":name}     -> "init"
#      ... one add (or delete) pass per app, all inside the one flow ...
#   POST .../options/flow/<flow_id>  {"enable_ime": x}                  -> saved
#
# The handler holds the whole app set across the pass and reloads the entry
# itself (OptionsFlowWithReload), so one flow commits every app at once.
_ATV_DOMAINS = ("androidtv_remote", "androidtv")


# REGISTER 442 (Build D). The Android TV integration's config entry holds
# the box's app list in its OPTIONS ({"apps": {package_id: {"app_name": …}}})
# and publishes it as source_list. That entry IS the master list. ProOS's own
# ledger (atv_apps.json, declared "the master list") and its shipped seed
# (atv_seed.json, one box's apps keyed by entry id) are gone: they pushed
# apps back into the platform after an installer deleted them in the
# platform's own dialog, and kept uninstalled apps on the glass forever.
# ProOS still LEARNS — an app seen running is proof it is installed — but it
# teaches the platform's entry through its own options flow and keeps
# nothing of its own.
def _atv_apps_of(entry_id):
    """{package_id: name} the platform's entry holds for this box — its own
    options, read where they live. {} when it holds none."""
    from proos import platform_entries as _pe
    out = {}
    for pkg, v in ((_pe.options(entry_id) or {}).get("apps") or {}).items():
        if not pkg:
            continue
        name = (v or {}).get("app_name") if isinstance(v, dict) else v
        out[str(pkg)] = str(name or pkg)
    return out


def _atv_entry_for(entity_id):
    """(entry_id, applied_apps) for an Android TV media_player, or (None, {}).

    `applied_apps` is what the integration is ACTUALLY publishing right now —
    read from the live entity's source_list, not from .storage. The store file
    is not truth: HA keeps entries in memory and only rewrites the file when
    something changes, so a stale file happily reports apps HA has never had.
    source_list is the same thing the dashboard consumes, so if it isn't there,
    it doesn't exist. Returns {name: True} — names are all the device gives."""
    entry_id = None
    try:
        for e in (_client.entity_registry() or []):
            if e.get("entity_id") == entity_id:
                if e.get("platform") not in _ATV_DOMAINS:
                    return None, {}
                entry_id = e.get("config_entry_id")
                break
    except Exception:
        return None, {}
    if not entry_id:
        return None, {}
    applied = {}
    try:
        st = _client._req("GET", "/api/states/%s" % entity_id) or {}
        for nm in ((st.get("attributes") or {}).get("source_list") or []):
            applied[str(nm)] = True
    except Exception:
        pass
    return entry_id, applied


_ATV_FLOW = "/api/config/config_entries/options/flow"


def _atv_schema_default(form, field, fallback=None):
    """Pull a field's current value out of a returned flow form. The form is
    rendered from the live entry, so its defaults are HA's real values — no need
    to guess them from a file."""
    try:
        for f in (form.get("data_schema") or []):
            if f.get("name") == field:
                return f.get("default", f.get("description", {}).get("suggested_value", fallback))
    except Exception:
        pass
    return fallback


def _atv_flow_apps(entry_id, add, verbose=False):
    """Push {package_id: name} onto an Android TV entry via HA's options flow.

    Adds are idempotent (re-adding an app just rewrites its name), so we always
    send the full desired set rather than a diff — no dependence on any cached
    idea of what's already there. Returns HA's committed options dict so the
    caller can check what actually landed instead of assuming.

    Raises naming the exact step that failed."""
    add = {k: v for k, v in (add or {}).items() if k and "." in k}
    if not add:
        return {}
    start = _client._req("POST", _ATV_FLOW, {"handler": entry_id}) or {}
    fid = start.get("flow_id")
    if not fid:
        raise RuntimeError("The integration did not open an options flow for this device")
    url = "%s/%s" % (_ATV_FLOW, fid)
    # enable_ime is required on every init submit; take HA's live value off the
    # rendered form so we can't flip the installer's setting.
    ime = _atv_schema_default(start, "enable_ime", True)
    ime = True if ime in (None, "") else bool(ime)
    try:
        if start.get("step_id") != "init":
            raise RuntimeError("unexpected first step %r" % start.get("step_id"))
        for pkg, name in add.items():
            s = _client._req("POST", url, {"apps": "add_new", "enable_ime": ime}) or {}
            if s.get("step_id") != "apps":
                raise RuntimeError("add-app form did not open (step=%r errors=%r)"
                                   % (s.get("step_id"), s.get("errors")))
            s = _client._req("POST", url, {"app_id": pkg, "app_name": name,
                                           "app_icon": ""}) or {}
            if s.get("step_id") != "init":
                raise RuntimeError("%s rejected (step=%r errors=%r)"
                                   % (pkg, s.get("step_id"), s.get("errors")))
            if verbose:
                print("  [androidtv]   + %s (%s)" % (name, pkg), flush=True)
        done = _client._req("POST", url, {"enable_ime": ime}) or {}
        if done.get("type") != "create_entry":
            raise RuntimeError("The integration did not save (type=%r errors=%r)"
                               % (done.get("type"), done.get("errors")))
    except Exception:
        try:                                   # never leave a flow half-open
            _client._req("DELETE", url, None)
        except Exception:
            pass
        raise
    return dict(done.get("data") or {})


def _atv_write_apps(entity_id, apps):
    """Teach an Android TV box an app list and CONFIRM it took.

    Confirmation matters: an options flow can report success and still commit
    nothing, so we check what HA committed and then what the entity actually
    publishes. Anything less and a silent no-op looks like a save."""
    entry_id, applied = _atv_entry_for(entity_id)
    if not entry_id:
        return {"error": "that device isn't an Android TV box"}
    want = {}
    for a in (apps or []):
        pkg = str((a or {}).get("id") or "").strip()
        if not pkg or "." not in pkg:
            continue
        want[pkg] = str((a or {}).get("name") or "").strip() or pkg.split(".")[-1].title()
    if not want:
        return {"error": "nothing to save"}
    # THE SAVE IS THE PLATFORM'S (register 442). The entry's options flow is
    # the only door; what it commits is what the box has. A driver that will
    # not hold the list is reported as exactly that — ProOS keeps no copy to
    # pretend otherwise.
    result = {"ok": True, "count": len(want)}
    try:
        committed = _atv_flow_apps(entry_id, want, verbose=True)
    except Exception as e:  # noqa: BLE001
        print("  [androidtv] %s: the integration did not take the app list (%s)"
              % (entity_id, e), flush=True)
        return {"ok": False, "error": "the integration did not take the app list: %s" % e,
                "driver": "failed"}
    saved = dict(committed.get("apps") or {})
    # REGISTER 1063: the platform's options flow no longer returns the saved options in its create_entry reply (seen
    # 29 Oct: type create_entry, no "data") — so an empty reply is NOT "kept nothing". Read the entry back instead:
    # what it now holds is the answer.
    if not saved:
        _t0 = __import__("time")
        for _ in range(5):
            _t0.sleep(1)
            held = _atv_apps_of(entry_id)
            saved = {k: v for k, v in held.items() if k in want}
            if len(saved) >= len(want):
                break
    else:
        saved = {k: v for k, v in saved.items() if k in want}
    if len(saved) < len(want):
        print("  [androidtv] %s: the integration kept %d of %d apps"
              % (entity_id, len(saved), len(want)), flush=True)
        result["ok"] = False
        result["driver"] = "partial"
        result["error"] = ("the integration kept %d of %d apps — the ones it "
                           "holds are the ones the box has" % (len(saved), len(want)))
        result["count"] = len(saved)
        return result
    # Driver accepted it: confirm the entity really publishes them.
    _t2 = __import__("time")
    published = {}
    for _ in range(6):                          # entry reloads; give it a moment
        _t2.sleep(1)
        _e2, published = _atv_entry_for(entity_id)
        if len(published) >= len(want):
            break
    print("  [androidtv] %s: %d apps stored, %d published as source_list"
          % (entity_id, len(want), len(published)), flush=True)
    result["driver"] = "ok" if published else "silent"
    result["published"] = len(published)
    return result


def _homekit_expose(entities, entry_id=None):
    """Set the exact set of entities the HomeKit bridge exposes (opt-in model).

    Writes the EntityFilter directly in the config-entries store rather than
    driving HA's options flow: that flow is multi-step, its entity field only
    accepts HA's own bridgeable allow-list, and it cannot express "expose
    nothing" (an empty include there falls through to expose-everything). A
    direct write is the only reliable way to say "exactly these" or "none".

    `entities` is the complete allow-list. Empty/None => expose NOTHING (we
    substitute the reserved sentinel so the include matches nothing instead of
    everything). Needs homeassistant_config:rw. Backs up, validates, atomically
    swaps; caller restarts HA so the new filter loads. Returns entries updated."""
    ents = [e for e in (entities or []) if isinstance(e, str) and "." in e]
    inc = ents if ents else [_HOMEKIT_NONE_SENTINEL]
    with open(_HA_STORAGE_ENTRIES) as f:
        d = json.load(f)
    entries = d["data"]["entries"]
    total = len(entries)
    updated = 0
    for e in entries:
        if e.get("domain") != "homekit":
            continue
        if entry_id and e.get("entry_id") != entry_id:
            continue
        if not entry_id and _hkacc.is_accessory_entry(e):
            continue    # 970p: the bridge's allow-list is never written over a device's own accessory
        o = e.setdefault("options", {})
        o.setdefault("mode", "bridge")
        o["devices"] = o.get("devices", [])
        o["filter"] = {
            "include_domains": [],
            "include_entities": inc,
            "exclude_domains": [],
            "exclude_entities": [],
        }
        updated += 1
    if updated:
        try:
            shutil.copy(_HA_STORAGE_ENTRIES, _HA_STORAGE_ENTRIES + ".proosbak")
        except Exception:
            pass
        tmp = _HA_STORAGE_ENTRIES + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        with open(tmp) as f:
            json.load(f)  # prove valid JSON before swapping
        assert len(d["data"]["entries"]) == total
        os.replace(tmp, _HA_STORAGE_ENTRIES)
    return updated


def _ma_host_candidates():
    """Reachable hostnames/IPs for the MA add-on, best first. MA runs on the host
    network, so we try its add-on hostname, its reported IP, then the Supervisor
    docker gateway as a fallback."""
    cands = []
    try:
        info = _sv("GET", f"/addons/{_MA_ADDON_SLUG}/info")
        for k in ("hostname", "ip_address"):
            v = info.get(k)
            if v:
                cands.append(v)
    except Exception as e:
        print(f"  MA · could not read add-on info: {e}", flush=True)
    cands.append("172.30.32.1")  # hassio docker gateway (host)
    seen, out = set(), []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


_MA_SAID = {"last": None}


def _ma_say_once(state, line):
    """Log ProOS Music's presence only when it CHANGES (register 761) — absent is a normal state."""
    if _MA_SAID["last"] != state:
        _MA_SAID["last"] = state
        print(line, flush=True)


def _ma_token_from_storage():
    """(url, token) the HA music_assistant integration already stored, or None.
    ProCore reuses HA's own working token (read-only) instead of minting one —
    no MA UI, no credentials, no HA access by the user."""
    try:
        with open(_HA_STORAGE_ENTRIES) as f:
            store = json.load(f)
    except FileNotFoundError:
        print("  MA · HA config store not visible (need homeassistant_config:ro map)",
              flush=True)
        return None
    except Exception as e:
        print(f"  MA · storage read failed: {e}", flush=True)
        return None
    for e in (store.get("data") or {}).get("entries", []) or []:
        if e.get("domain") == "music_assistant":
            _ma_say_once("present", "  MA · ProOS Music is added in this home (platform entry found)")
            d = e.get("data") or {}
            url, tok = d.get("url"), d.get("token")
            # A newer MA server with auth DISABLED stores ONLY the url — no
            # token exists anywhere and none is needed: MaClient.connect only
            # auths when the server demands it (schema >= AUTH_SCHEMA).
            # Requiring a token here made a fresh post-reset link fail with
            # "No Music token" even though MA was up and linked in HA
            # (observed live 2026-07-24). url alone is a valid entry.
            if url:
                return (url, tok or None)
    _ma_say_once("absent", "  MA · ProOS Music is not added in this home (no platform entry) — optional, nothing to do")
    return None


def _ma_from_discovery():
    """(url, token|None) from the SUPERVISOR DISCOVERY message the ProOS Music
    add-on publishes (service 'music_assistant'). This is the token's actual
    source of truth — HA's config entry only mirrors it when the config flow
    version that created the entry stored one. A post-factory-reset entry is
    auto-confirmed from hassio discovery and stores only the url, which is why
    linking must never depend on the entry's data shape (observed live
    2026-07-24: MA up + linked in HA, Core refusing with 'No Music token')."""
    if not os.environ.get("SUPERVISOR_TOKEN"):
        return None
    try:
        rows = (_sv("GET", "/discovery") or {}).get("discovery") or []
        for d in rows:
            if d.get("service") == "music_assistant":
                c = d.get("config") or {}
                host, port = c.get("host"), c.get("port")
                tok = c.get("token") or c.get("auth_token") or None
                if host:
                    return ("http://%s:%s" % (host, port or _MA_API_PORT), tok)
    except Exception as e:  # noqa: BLE001
        print(f"  MA · supervisor discovery read failed: {e}", flush=True)
    return None


def _parse_host_port(url, default_port):
    m = re.match(r"https?://([^:/]+)(?::(\d+))?", url or "")
    if not m:
        return (None, default_port)
    return (m.group(1), int(m.group(2)) if m.group(2) else default_port)


def _ma_validate_and_persist(token, url=None):
    """Find a host:port ProCore can reach MA on with this token, then persist it.
    Connecting auths with the token, so a clean connect proves token+host both.
    Returns (host, port, token) or None."""
    hosts, ports = [], []
    if url:
        h, p = _parse_host_port(url, _MA_API_PORT)
        if h:
            hosts.append(h)
        if p:
            ports.append(p)
    for h in _ma_host_candidates():
        if h not in hosts:
            hosts.append(h)
    for p in (_MA_API_PORT, 8094):
        if p not in ports:
            ports.append(p)
    refused = []
    for h in hosts:
        for p in ports:
            try:
                with MaClient(h, p, token, timeout=4):
                    pass  # connect() sends the auth command and raises on failure
                _save_ma_conn(h, p, token)
                print(f"  MA · token validated on {h}:{p}", flush=True)
                if refused:
                    # Register 445: when the platform's own address was not the
                    # one that answered, say which were tried and why — the
                    # box's log is where this gets confirmed, not assumed.
                    print("  MA · before that, refused: " + "; ".join(refused), flush=True)
                return (h, p, token)
            except Exception as e:  # noqa: BLE001
                refused.append("%s:%s (%s)" % (h, p, str(e)[:80] or type(e).__name__))
                continue
    print("  MA · token found but no reachable host accepted it: " + "; ".join(refused), flush=True)
    return None


def _ma_conn():
    """Connection MA commissioning uses. Persisted conn first; otherwise read the
    token HA already stored for its own integration, validate it against a
    reachable host, and persist. If an admin token has been handed to Core, use
    it (same host/port) so provider writes are permitted. Fully headless after
    the one-time token paste.

    Self-heals a STALE cache: HA rotates the music_assistant integration token on
    re-auth / add-on swap / integration re-add, but our /data/ma_conn.json keeps
    the old one — MA then rejects the auth handshake (error 23) on every call with
    no recovery until someone manually hits /music/connect. So compare the cached
    token against HA's current stored token; if it changed, re-validate + re-persist
    the fresh one before using it (a reachability check only runs when it differs,
    so the healthy path stays a cheap file compare)."""
    # Register 439: the platform's entry (and the Supervisor's discovery) are
    # read on every call by _load_ma_conn; a rotated token simply no longer
    # matches the in-process memory and is proven afresh.
    base = _load_ma_conn()
    if not base:
        return None
    admin = _load_ma_admin_token()
    if admin:
        return (base[0], base[1], admin)
    return base


def reset_prepare():
    """Validate + take a recovery backup. Returns the baseline slug to restore."""
    if not os.environ.get("SUPERVISOR_TOKEN"):
        raise RuntimeError("Reset is only available on the ProOS box")
    backups = _sv("GET", "/backups").get("backups", [])
    baseline = next((b["slug"] for b in backups if b.get("name") == BASELINE_NAME), None)
    if not baseline:
        raise RuntimeError(f"No '{BASELINE_NAME}' backup found — cannot reset")
    ts = time.strftime("%Y%m%d-%H%M%S")
    _sv("POST", "/backups/new/partial",
        _enc({"name": f"pre-reset-{ts}", "homeassistant": True, "compressed": True}))
    return baseline


def reset_restore(baseline):
    """Restore the clean baseline (HA Core only). Core restarts; add-on is untouched."""
    info = _sv("GET", f"/backups/{baseline}/info")
    payload = {"homeassistant": True}
    if info.get("protected") and BACKUP_PASSWORD:
        payload["password"] = BACKUP_PASSWORD
    _sv("POST", f"/backups/{baseline}/restore/partial", payload, timeout=600)
    # The commissioning project is add-on /data — the HA restore doesn't touch it — so
    # clear it here, otherwise it survives the reset stale (rooms/entities are wiped).
    try:
        if project:
            project.clear()
    except Exception:
        pass


# ── Factory reset (to a brand-new install) ───────────────────────────────────
# Unlike reset_restore (which restores the empty-but-ONBOARDED baseline), this
# wipes HA's onboarded state so the box comes back up as a NEW install and
# onboarding re-fires. /homeassistant/www (the ProOS dashboards) and this add-on
# are deliberately KEPT, so pro.html is reachable the instant HA is back and the
# installer walks the full first-run flow (including onboarding). A recovery
# backup is taken first, so an accidental factory reset is still reversible.
_HA_CONFIG_DIR = "/homeassistant" if os.path.isdir("/homeassistant") else "/config"
# Onboarded-state files cleared from .storage — registries, auth, onboarding,
# and HA's own Lovelace. Everything else HA rebuilds fresh on boot.
_FACTORY_WIPE = [
    "onboarding", "auth", "auth_provider.homeassistant", "http.auth",
    "core.config_entries", "core.config_entries.proosbak",
    "core.device_registry", "core.entity_registry",
    "core.restore_state", "lovelace", "lovelace.map",
    "lovelace_dashboards", "lovelace_resources",
    # People + the helper collections that never hold a standard object. (input_text
    # and core.area_registry are handled by _FACTORY_FILTER instead, because they
    # DO hold standard objects we must leave in place — see below.)
    "person",
    "input_boolean", "input_button", "input_datetime", "input_number",
    "input_select", "counter", "timer",
    # Per-project content added since the original spec:
    #   image  — uploaded avatar / room / scene photos (index; files handled below)
    #   cloud  — the previous owner's Nabu Casa login must never survive a reset
    #   zone   — per-project zones (the home location itself lives in core.config)
    "image", "cloud", "zone",
]

# Standard objects are LEFT on a factory reset, not removed-and-regenerated. These
# live in .storage collections that also hold per-project objects, so instead of
# deleting the whole file we filter it: keep the standard entries, drop the rest.
#   - core.area_registry: keep areas labelled dashboard_system (the standing global
#     "Services" room); drop per-project rooms.
#   - input_text: keep the ProOS system helpers (proos_dashboard_* / proos_sys_*);
#     drop per-project text helpers.
DASHBOARD_SYSTEM_LABEL = "dashboard_system"


def _keep_system_area(a):
    return DASHBOARD_SYSTEM_LABEL in (a.get("labels") or [])


def _keep_system_input_text(it):
    oid = str(it.get("id") or "")
    return oid.startswith("proos_dashboard_") or oid.startswith("proos_sys_")


def _purge_nonsystem_areas(ws_call):
    """Belt-and-braces area cleanup, run LIVE over WebSocket once HA is back up after a
    factory reset. Deletes every area that isn't a ProOS system area (the dashboard_system
    label = the standing 'Services' room). The .storage-level area filter can be silently
    defeated — HA re-flushes the area registry from memory if it wasn't fully stopped when
    the file was edited, and a storage-schema change makes the filter a no-op — so the
    authoritative, race-free path is to delete on a RUNNING HA. Devices in a deleted area
    fall back to Unassigned, which is exactly the fresh-box state. Returns removed names."""
    removed = []
    try:
        areas = ws_call("config/area_registry/list") or []
    except Exception:
        return removed
    for a in (areas or []):
        aid = a.get("area_id")
        if not aid or DASHBOARD_SYSTEM_LABEL in (a.get("labels") or []):
            continue
        try:
            ws_call("config/area_registry/delete", area_id=aid)
            removed.append(a.get("name") or aid)
        except Exception:
            pass
    return removed


_FACTORY_FILTER = [
    ("core.area_registry", "areas", _keep_system_area),
    ("input_text", "items", _keep_system_input_text),
]

# Scenes, activities (scripts) and automations are NOT in .storage — HA's config
# editor / ProOS write them to the config-dir !include files. So a .storage-only
# wipe leaves them behind (previous scenes + activities survive a factory reset).
# Emptying them returns the box to a clean commissioned state. We write the
# structure each include expects (scripts = a dict, scenes/automations = a list)
# so HA's !include stays valid on the fresh boot. Kept, not deleted, so the
# include target always exists.
_FACTORY_CONFIG_RESET = {
    "scripts.yaml": "{}\n",
    "scenes.yaml": "[]\n",
    "automations.yaml": "[]\n",
    "known_devices.yaml": "",   # GPS trackers from location reports (device_tracker.see)
}


# Auth-related .storage files. On a TRUE factory reset these are wiped (owner +
# users reset, box re-onboards). For a TEST box, keep_auth skips them so existing
# users + long-lived tokens (e.g. the Home Assistant connector token used for
# verification) survive the reset — everything else is still wiped. Gated by the
# keep_auth arg or PROOS_FACTORY_KEEP_AUTH=1; never set on a shipped box.
_FACTORY_AUTH_FILES = {
    "onboarding", "auth", "auth_provider.homeassistant", "http.auth", "person",
}


def _live_areas():
    """The platform's areas, live, or None when it cannot be asked — the nav
    stores re-key themselves by area id only against a real answer (reg 440)."""
    try:
        return _client.area_registry() or []
    except Exception:  # noqa: BLE001
        return None


def _install_id():
    """Stable per-commission identity, minted on first read and DELETED by
    factory reset (a fresh one is minted on the next read). Served on GET
    /navconfig. The dashboard and Pro compare it against the copy in their
    browser storage and drop their per-home localStorage (widget layouts,
    ignored discoveries, default room) when it changes — which is exactly and
    only the factory-reset boundary. A routine sign-out, reboot, or Core update
    never changes it. This closes the last known reset residue: client devices
    keyed layouts by area slug, and slugs repeat across homes (office is
    "office" in every commission), so the old home's layout resurrected."""
    p = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "install_id")
    try:
        with open(p, encoding="utf-8") as fh:
            v = fh.read().strip()
        if v:
            return v
    except Exception:  # noqa: BLE001 - missing/unreadable → mint below
        pass
    import uuid
    v = uuid.uuid4().hex
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(v)
    except Exception:  # noqa: BLE001 - unwritable data dir: still return a value
        pass
    return v


def factory_reset(clear_proos_data=False, keep_auth=False):
    """Wipe the box to a brand-new install. Safety-backup, stop Core, delete the
    onboarded state from .storage (keeping /www so pro.html survives), optionally
    clear ProOS Core's own credentials/provision, then start Core fresh.

    keep_auth (test only): don't wipe the auth/onboarding/person files, so existing
    logins + tokens survive. The home content is still fully wiped; the box just
    isn't re-onboarded. Off for any shipped reset."""
    if not os.environ.get("SUPERVISOR_TOKEN"):
        raise RuntimeError("Factory reset is only available on the ProOS box")
    keep_auth = bool(keep_auth) or os.environ.get("PROOS_FACTORY_KEEP_AUTH", "0") == "1"
    out = {"ok": True, "wiped": [], "errors": [], "keep_auth": keep_auth}
    ts = time.strftime("%Y%m%d-%H%M%S")
    _sv("POST", "/backups/new/partial",
        _enc({"name": f"pre-factory-{ts}", "homeassistant": True, "compressed": True}),
        timeout=600)
    out["recovery_backup"] = f"pre-factory-{ts}"
    # Blank the commissioning project (add-on /data — not touched by the .storage wipe).
    try:
        if project and project.clear():
            out["wiped"].append("proos_project")
    except Exception as e:  # noqa: BLE001
        out["errors"].append("proos_project: %s" % e)
    # The MUSIC SERVER's own data is a reset-residue class no HA-side wipe
    # reaches: streaming logins (the old home's Spotify refresh token) AND its
    # user table (stale usernames later COLLIDE with the fresh owner's ingress
    # auth — sqlite UNIQUE violation — killing every MA socket "mid-frame";
    # both observed live 2026-07-24). The only complete wipe is REINSTALLING
    # the add-on: uninstall deletes its /data, reinstall starts it factory-
    # fresh and discovery re-publishes. Falls back to removing provider
    # instances over the API if the Supervisor path fails. Best-effort either
    # way — a home without ProOS Music is a no-op.
    try:
        _ma_slug = None
        for _a in (_sv("GET", "/addons") or {}).get("addons", []) or []:
            if str(_a.get("slug", "")).endswith("_proos_music"):
                _ma_slug = _a["slug"]
                break
        if _ma_slug:
            _sv("POST", "/addons/%s/uninstall" % _ma_slug, timeout=300)
            _sv("POST", "/store/addons/%s/install" % _ma_slug, timeout=900)
            try:
                _sv("POST", "/addons/%s/start" % _ma_slug, timeout=300)
            except Exception:  # noqa: BLE001 - may auto-start on boot config
                pass
            out["wiped"].append("proos_music_reinstalled")
    except Exception as e:  # noqa: BLE001
        out["errors"].append("music reinstall: %s" % e)
        try:
            if _ma:
                _mp = _ma.wipe_providers()
                out["music_providers"] = _mp
                if _mp.get("removed"):
                    out["wiped"].append("music_providers")
        except Exception as e2:  # noqa: BLE001
            out["errors"].append("music providers: %s" % e2)
    # Wipe the awareness/recovery activity history too. It lives in the add-on's /data
    # (not .storage), so without this a fresh box shows stale faults from the old home.
    try:
        _audit = getattr(_watcher, "audit_path", "/data/watcher_audit.log") if _watcher else "/data/watcher_audit.log"
        if os.path.exists(_audit):
            os.remove(_audit)
            out["wiped"].append("watcher_audit")
    except Exception as e:  # noqa: BLE001
        out["errors"].append("watcher_audit: %s" % e)
    # The event journal is the OLD home's diary — room names, media titles,
    # every verdict. It survived every reset until today (register 115, Dave:
    # "a factory reset should be clearing all this detail"): a DIRECTORY of
    # .jsonl files, invisible to the /data *.json wipe. The Master Log made
    # the residue visible — dead rooms from months ago in the selector.
    try:
        if _journal_mod is not None:
            _journal_mod.clear()
            out["wiped"].append("journal")
    except Exception as e:  # noqa: BLE001
        out["errors"].append("journal: %s" % e)
    # Open Assist→Pro flags name the old home's devices; same residue class.
    try:
        _fp = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"),
                           "assist_flags.json")
        if os.path.exists(_fp):
            os.remove(_fp)
            out["wiped"].append("assist_flags")
    except Exception as e:  # noqa: BLE001
        out["errors"].append("assist_flags: %s" % e)
    # The Savant bridge switch (register 630) is this site's commissioning —
    # a fresh home has no Savant until its dealer says so, and the feed closes.
    try:
        _fp = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"),
                           "savant.json")
        if os.path.exists(_fp):
            os.remove(_fp)
            out["wiped"].append("savant")
        _savant_stop()
    except Exception as e:  # noqa: BLE001
        out["errors"].append("savant: %s" % e)
    try:
        _sv("POST", "/core/stop", timeout=120)
    except Exception as e:  # noqa: BLE001
        out["errors"].append("core stop: %s" % e)
    storage = os.path.join(_HA_CONFIG_DIR, ".storage")
    for name in _FACTORY_WIPE:
        if keep_auth and name in _FACTORY_AUTH_FILES:
            out.setdefault("kept_for_test", []).append(name)
            continue
        p = os.path.join(storage, name)
        try:
            if os.path.exists(p):
                os.remove(p)
                out["wiped"].append(name)
        except Exception as e:  # noqa: BLE001
            out["errors"].append("%s: %s" % (name, e))
    # Uploaded images (avatars, room and scene photos) are FILES under
    # <config>/image plus the .storage/image index wiped above — all per-project.
    try:
        _img_dir = os.path.join(_HA_CONFIG_DIR, "image")
        if os.path.isdir(_img_dir):
            shutil.rmtree(_img_dir)
            out["wiped"].append("image_files")
    except Exception as e:  # noqa: BLE001
        out["errors"].append("image_files: %s" % e)
    # Filter (don't delete) the collections that hold standard objects: keep the
    # standard entries in place, drop the per-project ones. Standard things are
    # never removed on a reset.
    for name, list_key, keep in _FACTORY_FILTER:
        p = os.path.join(storage, name)
        if not os.path.exists(p):
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                doc = json.load(fh)
            items = ((doc.get("data") or {}).get(list_key))
            if not isinstance(items, list):
                continue
            kept = [it for it in items if keep(it)]
            # Shipped look after every reset: a surviving system area (Home,
            # Services) keeps its identity but LOSES its picture — the Home
            # background survived the 31 Jul reset and read as stale. Uploads
            # are per-project content; the shipped default returns instead.
            if name == "core.area_registry":
                kept = [dict(it, picture=None) if it.get("picture") else it
                        for it in kept]
            removed = len(items) - len(kept)
            doc["data"][list_key] = kept
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            os.replace(tmp, p)
            out.setdefault("filtered", {})[name] = {"kept": len(kept), "removed": removed}
        except Exception as e:  # noqa: BLE001 - on any parse issue leave the file untouched
            out["errors"].append("filter %s: %s" % (name, e))
    # Clear the config-dir !include files (scenes / activities / automations),
    # which live outside .storage and would otherwise survive the wipe.
    for fname, empty in _FACTORY_CONFIG_RESET.items():
        p = os.path.join(_HA_CONFIG_DIR, fname)
        try:
            if os.path.exists(p):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(empty)
                out["wiped"].append(fname)
        except Exception as e:  # noqa: BLE001
            out["errors"].append("%s: %s" % (fname, e))
    # Per-home ProOS data that must die on EVERY factory reset (not only a sold
    # box): the dashboard nav layout/caps belong to the old home, and deleting
    # the install epoch mints a fresh id on the next /navconfig read — the
    # signal that tells every dashboard/Pro browser to drop its per-home
    # localStorage (widget layouts, ignored discoveries). See _install_id.
    _pdata = os.environ.get("PROOS_DATA_DIR", "/data")
    try:
        if _assist:
            _assist.clear_data()
            out["wiped"].append("assist_config")
        if _scenephotos:
            _scenephotos.clear()
        try:                              # register 430: the nightly habits file
            from proos import habits as _habits_mod
            _habits_mod.clear()
        except Exception:                                        # noqa: BLE001
            pass
        try:                              # register 431: what people said to offers
            from proos import suggestions as _sugg_mod
            _sugg_mod.clear()
        except Exception:                                        # noqa: BLE001
            pass
        try:                              # register 1316: what people asked twice, and its automations (ProOS's own)
            from proos import standing as _standing_mod
            _standing_mod.clear(_client)
        except Exception:                                        # noqa: BLE001
            pass
        if _roomdevices:
            _roomdevices.clear()
        if _appfavs:
            _appfavs.clear()
        try:                              # register 1766: the widgets added for all dashboards
            from proos import sharedwidgets as _sharedwidgets
            _sharedwidgets.clear()
        except Exception:                                        # noqa: BLE001
            pass
        try:                              # register 1151: the realtime voice's cost ledger
            from proos import aiusage as _aiusage_mod
            _aiusage_mod.clear()
        except Exception:                                        # noqa: BLE001
            pass
        try:                              # register 1164: which devices were handed to the AI automatically today
            _autofix_mod.clear()
        except Exception:                                        # noqa: BLE001
            pass
        try:                              # register 1222: where ProOS last saw this house's devices on its switches
            from proos import unifinet as _portseen_mod
            _portseen_mod.clear()
        except Exception:                                        # noqa: BLE001
            pass
        try:                              # register 1224: this site's Alarm Manager webhook triggers
            from proos import unifi as _alarmtrig_mod
            _alarmtrig_mod.triggers_clear()
        except Exception:                                        # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        out["errors"].append("assist: %s" % e)
    # RESET RESIDUE (Dave, 4 Aug: "a factory reset is exactly that — the only
    # things remaining were the shipped essentials"). These three are per-SITE
    # state keyed to the OLD home's entities, and they were surviving an
    # untick-the-box reset into the fresh commission:
    #   net_witnesses.json  — the installer-committed traffic-witness map
    #   music_speakers.json — the curated MA room-speaker allowlist
    #   health_state.json   — health/incident state for devices now gone
    # All three are rebuilt by commissioning or by observation, so clearing
    # them costs nothing and makes the unticked reset a true fresh home.
    # EVERY PER-SITE STORE, NOT A FAVOURED FEW (register 143). Dave, 14 Aug,
    # before a rebuild: "make sure non-required items are getting wiped."
    # Fourteen stores survived an UNTICKED reset — including provisioned.json
    # and installer_state.json (a fresh box believing it was already
    # provisioned), tech_users.json (ProOS tech users pointing at HA accounts
    # the wipe had just deleted) and shortcuts/room_order (stale ids from the
    # old build). Each is site work, rebuilt by commissioning or observation,
    # so clearing costs nothing. The nuclear "clear ProOS data" tick was never
    # the answer either: it globs every /data/*.json, destroying the fleet
    # catalog and the recovery pointer with them.
    for _fname in ("net_witnesses.json", "music_speakers.json",
                   "health_state.json",
                   # the product's chosen speech engine + default voice
                   # (register 216) — names tts entities the reset deletes,
                   # so a fresh home chooses afresh
                   "voice.json",
                   # the installer's notes about THIS house (register 226).
                   # The PRODUCT's knowledge ships with the build and lives in
                   # the image, not here; the site's own record is per-install,
                   # exactly like the commissioning record it sits beside.
                   "knowledge_site.json",
                   # where each device was last seen plugged in. Site data, and
                   # it points at entity ids the reset is about to delete —
                   # keeping it would aim the port reading at devices that no
                   # longer exist.
                   "device_ports.json",
                   # the fourteen that used to survive
                   "music_genres.json", "consent.json", "shortcuts.json",
                   # the house's channel lists (register 1049) — site data, like the shortcuts
                   "channel_lists.json",
                   "cast_links.json",             # 1059: which Cast player is which Shield — this home's entity ids
                   "watch_learned.json",          # 970oo: which box went straight to a show — this home's entity ids
                   "account_copies.json",         # 970rr: the box's one-way copies of this home's ProOS accounts
                   "garage_doors.json",           # 974: which pieces make this home's garage doors
                   "room_order.json", "layouts.json", "channels.json", "atv_apps.json",
                   "display_apps.json", "assist_scene_music.json",
                   "appart_brands.json", "appart_hidden.json",
                   "appart_origin.json", "appart_removed.json",
                   "proactive.json", "unifi_curation.json",
                   "tech_users.json", "installer_state.json",
                   "provisioned.json", "terminal_audit.log",
                   # the old home's last full sweep and its schedule (register 663)
                   "sweep_last.json", "sweep_config.json", "sweep_acted.json", "port_history.json", "push_status.json",
                   # the home's music service order, set in Pro (register 896) — this home's services; a reset home chooses afresh
                   "music_order.json",
                   # which of the platform's own fault cards the installer acknowledged (register 1014) — the old home's
                   "platform_faults_ack.json",
                   # when ProOS first saw each platform fault (register 1255) — the old home's faults
                   "platform_faults_seen.json",
                   # each device's notifications switch (register 1022) — the old home's devices
                   "notify_devices.json",
                   # when ProOS last ran the box's own full backup automatically (register 1024)
                   "auto_full_backup.json",
                   # the old home's mirror of the platform's integration log (register 1027)
                   "platform_log.json",
                   # the wall panel's set-up record and the screen login it made (register 940) — the reset deletes the
                   # platform's users, so the login it names is gone; the panel's next pass makes a new one
                   "panel_setup.json", "panel_login.json", "panel_wake.json",
                   # the key to the kiosk screen app's internal door (register 963) — the next pass makes a new one and
                   # gives it to the kiosk
                   "kiosk_rest.json",
                   # the ProOS Remotes this home accepted, and the logins Core made for them (register 969j) — the reset
                   # deletes the platform's users, so every remote shows a new code to be accepted again
                   "remotes.json", "remote_logins.json",
                   # the box's ProOS Connect id and secret (register 969u) — a reset box asks to join afresh and is
                   # approved again on Connect, so a box passed to another home never carries the old approval
                   "connect.json", "connect_policy.json", "tiles_sync.json",
                   # each person's chosen Primary Device (register 1358) — the reset deletes the platform's people
                   "presence.json",
                   # the box's remote-access key pair and Connect's pinned host key (register 969v) — made afresh with
                   # the new Connect id
                   "connect_ssh_ed25519", "connect_ssh_ed25519.pub", "connect_known_hosts",
                   # a network change waiting for Keep (register 969z) — a reset box starts with no change in hand
                   "net_pending.json",
                   # where Core put the home's weather service (register 970a) — a reset box sets it up afresh at the
                   # location its new home is given
                   "weather_std.json",
                   # the installer-pasted Apple Music token (register 759) — like the AI key, placed
                   # per box by the installer; a reset home is set up afresh
                   "apple_music_token.json",
                   # ProOS's own music-service sign-ins (register 778) — the old home's accounts
                   "speaker_links.json",
                   # the address each speaker last answered at with its own id (register 799) — the old home's speakers
                   "speaker_addresses.json",
                   # the box's last platform/OS update and its checks (register 813) — the old home's history
                   "platform_update.json",
                   # each person's own Apple Music sign-in (register 843) — the old home's people
                   "apple_music_people.json"):
        _p = os.path.join(_pdata, _fname)
        try:
            if os.path.exists(_p):
                os.remove(_p)
                out["wiped"].append(_fname)
        except Exception as e:  # noqa: BLE001
            out["errors"].append("%s: %s" % (_fname, e))
    # ma_conn/ma_admin reference users the auth wipe is about to delete —
    # stale identities are exactly what made post-reset saves die mid-frame.
    # /music/connect self-heals the link from HA storage + discovery on the
    # next add, so dropping them costs one tap and removes the residue.
    # (register 439: ma_conn.json no longer exists — the platform's entry is
    # the record; a stale file from an older build is still swept here)
    for _fname in ("navconfig.json", "navcaps.json", "install_id",
                   "ma_conn.json", "ma_admin.json"):
        _p = os.path.join(_pdata, _fname)
        try:
            if os.path.exists(_p):
                os.remove(_p)
                out["wiped"].append("proos_" + _fname)
        except Exception as e:  # noqa: BLE001
            out["errors"].append("%s: %s" % (_fname, e))
    if clear_proos_data:
        import glob as _glob
        data_dir = os.environ.get("PROOS_DATA_DIR", "/data")
        for p in _glob.glob(os.path.join(data_dir, "*.json")):
            try:
                os.remove(p)
            except Exception:  # noqa: BLE001
                pass
        out["proos_data_cleared"] = True
    try:
        _sv("POST", "/core/start", timeout=120)
    except Exception as e:  # noqa: BLE001
        out["errors"].append("core start: %s" % e)
    # HA now comes back FRESH. ProCore itself did not restart, so its boot-time
    # auto_onboard won't fire — drive it here: wait for HA to be ready, then
    # create the Developer owner + Installer on the fresh box, so it never sits
    # at native HA onboarding. Idempotent + best-effort.
    if provision:
        import time as _t
        onboarded = False
        for _ in range(30):  # up to ~2.5 min for HA to come back
            _t.sleep(5)
            try:
                r = provision.auto_onboard(ws_call=_ws_call)
                if r.get("owner_created") or r.get("state") == "done":
                    out["auto_onboard"] = r
                    onboarded = True
                    break
                # 'unknown' → HA not ready yet, keep polling
            except Exception as e:  # noqa: BLE001
                out.setdefault("auto_onboard_errors", []).append(str(e))
        # We wiped the helper store, so regenerate ProOS's required dashboard
        # helpers now (auto_onboard doesn't) — just like a fresh install's boot.
        if onboarded:
            try:
                out["dashboard_helpers"] = provision.ensure_dashboard_helper(_ws_call)
            except Exception as e:  # noqa: BLE001
                out.setdefault("errors", []).append("dashboard helpers: %s" % e)
            # Recreate the standing global 'Services' room too (system default).
            try:
                out["services_area"] = provision.ensure_services_area(_ws_call)
            except Exception as e:  # noqa: BLE001
                out.setdefault("errors", []).append("services area: %s" % e)
            # Force-remove any non-system area LIVE (the .storage filter can be defeated by
            # an HA registry re-flush / schema change). Runs AFTER Services is ensured, so
            # only 'Services' (dashboard_system) survives — the true fresh-box baseline.
            try:
                out["areas_purged"] = _purge_nonsystem_areas(_ws_call)
            except Exception as e:  # noqa: BLE001
                out.setdefault("errors", []).append("area purge: %s" % e)
            # Reset the awareness watcher. ProCore did NOT restart, so the Watcher
            # still holds the old (now-wiped) device watches and would keep faulting
            # on devices that no longer exist — leaving the state aura stuck on red.
            # Re-derive reachability and re-discover the CURRENT watch list; force
            # set_watches even when empty so the old list is always cleared.
            try:
                apply_auto_reachability()
                # A reset drops the provider's bandwidth-sensor option; turn it
                # back on and rebind before the installer ever sees a card.
                ensure_witness_evidence("factory_reset")
                w = discover_watches(client=_client) or []
                if _watcher is not None:
                    _watcher.set_watches(w, allow_empty=True)  # force-clear old watches
                    out["watches"] = len(w)
            except Exception as e:  # noqa: BLE001
                out.setdefault("errors", []).append("watches: %s" % e)
    out["ok"] = not out["errors"]
    return out


# ── Auto-backup scheduler ────────────────────────────────────────────────────
# ProOS owns the schedule (stdlib thread, no Core backup-integration dependency):
# a daily encrypted backup, pruned to a retention count, optionally copied
# off-device (to a /share folder the installer points at a NAS/USB).
def _platform_backup_cfg():
    """The platform's own backup schedule, as Pro's Auto-backup card shows it (register 662)."""
    from proos import platform_backup as _pb
    from proos.ha_ws import ws_command
    return _pb.summarise(ws_command(_client.base_url, _client._token, "backup/config/info", timeout=15) or {})


def _backup_local_agent():
    """The platform's own backup location on this box (969t) — the local agent the platform lists in
    backup/agents/info ("hassio.local" on a ProOS image), never a guessed id. None when it lists none."""
    from proos.ha_ws import ws_command
    try:
        info = ws_command(_client.base_url, _client._token, "backup/agents/info", timeout=15) or {}
    except Exception:                                            # noqa: BLE001
        return None
    ids = [a.get("agent_id") for a in (info.get("agents") or []) if a.get("agent_id")]
    return next((i for i in ids if i in ("hassio.local", "backup.local")), None) \
        or next((i for i in ids if i.endswith(".local")), None)


def _backup_wait_then_sweep(before, trigger):
    """After a backup is asked for: wait (up to 30 min) for the platform to say a newer automatic backup completed
    or the attempt ended, then re-run the sweep so the card reads the truth (969t)."""
    from proos.ha_ws import ws_command
    deadline = time.time() + 1800
    time.sleep(20)
    while time.time() < deadline:
        try:
            cfg = _platform_backup_cfg()
            info = ws_command(_client.base_url, _client._token, "backup/info", timeout=15) or {}
            if cfg.get("last_completed") != before.get("last_completed") or (
                    cfg.get("last_attempted") != before.get("last_attempted") and info.get("state") == "idle"):
                break
        except Exception:                                        # noqa: BLE001
            pass
        time.sleep(15)
    # REGISTER 1023: the box's own Supervisor re-runs its checks (no_current_backup clears there), then the
    # platform's fault list is re-read — the card is cleared by the platform's reading, never by this call.
    try:
        _supervisor_req("POST", "/resolution/healthcheck", None)
        time.sleep(10)
        _platform_faults_read()
    except Exception as e:                                       # noqa: BLE001
        print("  [backup] re-check after the backup failed: %s" % e, flush=True)
    _sweep_run(trigger)


def _backup_include_addons_now(iid):
    """REGISTER 1023: turn on the add-ons (and the database) in the platform's own automatic backup settings, run a
    backup with those settings, and — when the platform says it finished — ask the box's own Supervisor to re-run its
    checks, then re-read the platform's faults and re-run the sweep. The card clears only on those readings."""
    from proos.ha_ws import ws_command
    if not os.environ.get("SUPERVISOR_TOKEN"):
        return {"error": "Backups are only available on the ProOS box"}
    before = _platform_backup_cfg()
    # MEASURED ON THE BOX, 26 Oct 21:21–21:25 (register 1023a): a backup made with the platform's automatic settings
    # — even with all six add-ons, ProOS Core included — is typed "partial" by the Supervisor, and its
    # no_current_backup check stayed raised; applying the Supervisor's OWN suggestion (create_full_backup) made a
    # "full" backup and the issue cleared. So: the daily backups are set to include every add-on (ProOS is then in
    # every one), and the box's own fix is applied when it offers one.
    sug = None
    try:
        _ri = _supervisor_req("GET", "/resolution/info", None) or {}
        _ri = _ri.get("data") or _ri
        sug = next((g for g in (_ri.get("suggestions") or []) if g.get("type") == "create_full_backup"), None)
    except Exception:                                            # noqa: BLE001
        sug = None
    try:
        ws_command(_client.base_url, _client._token, "backup/config/update", timeout=15,
                   create_backup={"include_all_addons": True, "include_database": True})
        if sug:
            threading.Thread(target=lambda: _supervisor_req("POST", "/resolution/suggestion/%s" % sug["uuid"], None),
                             daemon=True, name="proos-full-backup").start()
        else:
            ws_command(_client.base_url, _client._token, "backup/generate_with_automatic_settings", timeout=30)
    except Exception as e:                                       # noqa: BLE001
        return {"error": "The box refused: %s" % e}
    if _journal_mod is not None:
        try:
            _journal_mod.emit("site", "repair", {"incident": iid, "action": "backup_full"})
        except Exception:                                        # noqa: BLE001
            pass
    threading.Thread(target=(_full_backup_wait if sug else _backup_wait_then_sweep),
                     args=((before, "fix") if not sug else ()), daemon=True, name="proos-backup-wait").start()
    return {"ok": True, "did": "sweep_fix",
            "note": "Backups now include ProOS and every add-on — backing up now. The card clears when the box "
                    "says a full backup finished (a few minutes)."}


def _full_backup_wait():
    """After the Supervisor's own full backup is asked for (register 1023a): wait up to 30 min for the Supervisor to
    stop reporting no_current_backup, then re-read the platform's faults and re-run the sweep."""
    deadline = time.time() + 1800
    time.sleep(30)
    while time.time() < deadline:
        try:
            _ri = _supervisor_req("GET", "/resolution/info", None) or {}
            _ri = _ri.get("data") or _ri
            if not any(i.get("type") == "no_current_backup" for i in (_ri.get("issues") or [])):
                break
        except Exception:                                        # noqa: BLE001
            pass
        time.sleep(20)
    try:
        _platform_faults_read()
    except Exception:                                            # noqa: BLE001
        pass
    _sweep_run("fix")


def _sweep_fix(iid, kind):
    """A sweep card's button (969t). Every sweep card has Check Again; the backup card's buttons act through the
    platform's own backup (backup/config/update, backup/generate_with_automatic_settings). The card itself is only
    cleared by the sweep re-reading the box — never by this call returning."""
    from proos import sweep as _sw
    from proos.ha_ws import ws_command
    card = next((c for c in _sw.cards() if c["id"] == iid), None)
    if not card:
        return {"ok": True, "cleared": True, "note": "Already fixed — that check reads right now."}
    act = next((a for a in card.get("actions") or [] if kind in (None, a.get("kind"))), None)
    if not act:
        return {"error": "no such action"}
    k = act["kind"]
    if k == "sweep_recheck":
        threading.Thread(target=_sweep_run, args=("recheck",), daemon=True, name="proos-sweep").start()
        return {"ok": True, "did": "sweep_fix", "note": "Checking again — the card clears in a minute if it reads right."}
    if k == "backup_full":
        return _backup_include_addons_now(iid)
    if k in ("backup_location", "backup_on", "backup_now"):
        if not os.environ.get("SUPERVISOR_TOKEN"):
            return {"error": "Backups are only available on the ProOS box"}
        before = _platform_backup_cfg()
        fields = {}
        if k == "backup_on":
            fields["schedule"] = {"recurrence": "daily"}
        if k in ("backup_location", "backup_on") and not before.get("locations"):
            agent = _backup_local_agent()
            if not agent:
                return {"error": "The box lists no place to save a backup on itself — its storage is not answering."}
            fields["create_backup"] = {"agent_ids": [agent]}
        try:
            if fields:
                ws_command(_client.base_url, _client._token, "backup/config/update", timeout=15, **fields)
            if k in ("backup_location", "backup_now"):
                ws_command(_client.base_url, _client._token, "backup/generate_with_automatic_settings", timeout=30)
        except Exception as e:                                   # noqa: BLE001
            return {"error": "The box refused: %s" % e}
        if _journal_mod is not None:
            try:
                _journal_mod.emit("site", "repair", {"incident": iid, "action": k})
            except Exception:                                    # noqa: BLE001
                pass
        if k == "backup_on":
            threading.Thread(target=_sweep_run, args=("fix",), daemon=True, name="proos-sweep").start()
            return {"ok": True, "did": "sweep_fix", "note": "Daily backups are on — checking again now."}
        threading.Thread(target=_backup_wait_then_sweep, args=(before, "fix"), daemon=True,
                         name="proos-backup-wait").start()
        return {"ok": True, "did": "sweep_fix",
                "note": ("Backups will save on this box. " if k == "backup_location" else "")
                + "Backing up now — the card clears when the box says it finished (a few minutes)."}
    return {"error": "that button isn't something this card can do"}


class _PlatformFaultReaders:
    """The platform's own fault lists (register 1014): config entries (WebSocket config_entries/get), the Repairs
    list (repairs/list_issues, titled from the platform's own translations) and the Supervisor's /resolution/info.
    Every reading is the platform's; ProOS adds nothing to it."""
    def entries(self):
        return _client.config_entries() or []

    def not_watched(self):
        """REGISTER 1544 (Dave 28 Nov 2026: the Wi-Fi lamps set "Not watched" in the Bedroom came up again as "Not
        Connecting"): the integrations whose devices are ALL set Not watched in their rooms. From the room's own switch
        (roomdevices.awareness_excluded) and the platform's own list of which entities each integration made
        (config_entry_id); an integration's settings-and-diagnostics entities are not devices and are not counted."""
        from proos import roomdevices as _rd
        excl = _rd.awareness_excluded()
        if not excl:
            return set()
        by = {}
        for e in _client.entity_registry() or []:
            ce = e.get("config_entry_id")
            if not ce or e.get("disabled_by") or e.get("entity_category") in ("config", "diagnostic"):
                continue
            by.setdefault(ce, []).append(e.get("entity_id"))
        return {ce for ce, ids in by.items() if ids and all(i in excl for i in ids)}

    def repairs(self):
        from proos.ha_ws import ws_command
        res = ws_command(_client.base_url, _client._token, "repairs/list_issues", timeout=15) or {}
        issues = list(res.get("issues") or [])
        doms = sorted({i.get("domain") for i in issues if i.get("domain")})
        tr = {}
        if doms:
            try:
                tr = (ws_command(_client.base_url, _client._token, "frontend/get_translations", timeout=15,
                                 language="en", category="issues", integration=doms) or {}).get("resources") or {}
            except Exception:                                    # noqa: BLE001
                tr = {}
        for i in issues:
            key = "component.%s.issues.%s." % (i.get("domain"), i.get("translation_key") or i.get("issue_id"))
            ph = i.get("translation_placeholders") or {}
            for part in ("title", "description"):
                t = tr.get(key + part)
                if t:
                    for k, v in ph.items():
                        t = t.replace("{%s}" % k, str(v))
                    i[part] = t
        return issues

    def resolution(self):
        if not os.environ.get("SUPERVISOR_TOKEN"):
            return {}
        d = _supervisor_req("GET", "/resolution/info", None) or {}
        d = d.get("data") or d
        try:                                                     # 1342: an app is named by its name, never its slug
            ad = _supervisor_req("GET", "/addons", None) or {}
            d["names"] = {a.get("slug"): a.get("name") for a in ((ad.get("data") or ad).get("addons") or [])
                          if a.get("slug")}
        except Exception:                                        # noqa: BLE001
            d["names"] = {}
        return d


def _platform_faults_read():
    from proos import platformfaults as _pf
    if _client is None:
        return None
    if _pf.LOG is None and _journal_mod is not None:             # 1342: what has no button goes to the Master Log
        _pf.LOG = lambda words: _journal_mod.emit("site", "platform_notice", {"words": words})
    snap = _pf.refresh(_PlatformFaultReaders())
    _pf.prune_acks()
    if snap.get("error"):
        print("  [platform-faults] could not read: %s" % snap["error"], flush=True)
    try:
        _auto_full_backup_maybe(snap)
    except Exception as e:                                       # noqa: BLE001
        print("  [backup] automatic full backup check failed: %s" % e, flush=True)
    return snap


def _auto_full_backup_maybe(snap):
    """REGISTER 1024 (Dave, 27 Oct: option 2): apply the box's own create_full_backup when — and only when — the
    daily backups are healthy and complete (platformfaults.auto_full_backup_due). At most once a day, on disk."""
    from proos import platformfaults as _pf
    if not os.environ.get("SUPERVISOR_TOKEN") or _pf._auto.get("since"):
        return
    res = (snap or {}).get("resolution") or {}
    if not any(i.get("type") == "no_current_backup" for i in (res.get("issues") or [])):
        return
    due, why = _pf.auto_full_backup_due(res, _platform_backup_cfg(), _pf.auto_last_attempt(), time.time())
    if not due:
        if _pf._auto.get("why") != why:      # said once per reason, not every minute
            _pf._auto["why"] = why
            print("  [backup] the box reports no current backup; not acting automatically: %s" % why, flush=True)
        return
    _pf._auto["why"] = None
    sug = next(g for g in (res.get("suggestions") or []) if g.get("type") == "create_full_backup")
    now = time.time()
    _pf.auto_record_attempt(now)
    _pf.set_auto_fixing(now)
    print("  [backup] the box wants its own full backup; the daily backups are healthy — making it now", flush=True)
    if _journal_mod is not None:
        try:
            _journal_mod.emit("site", "auto_full_backup", {"why": why})
        except Exception:                                        # noqa: BLE001
            pass

    def _run():
        try:
            _supervisor_req("POST", "/resolution/suggestion/%s" % sug["uuid"], None)
        except Exception as e:                                   # noqa: BLE001
            print("  [backup] the box refused its own full backup: %s" % e, flush=True)
        _full_backup_wait()
        _pf.set_auto_fixing(None)
        try:
            _platform_faults_read()
        except Exception:                                        # noqa: BLE001
            pass
    threading.Thread(target=_run, daemon=True, name="proos-auto-full-backup").start()


def _platform_log_read():
    """REGISTER 1027: one read of the platform's own system log into ProOS's Master Log (platformlog.py). The room a
    message names is found by identity only: an entity id the platform holds, or a configured integration's own host."""
    from proos import platformlog as _pl
    from proos import platform_entries as _pe
    from proos.ha_ws import ws_command
    if _client is None:
        return None
    rows = ws_command(_client.base_url, _client._token, "system_log/list", timeout=15) or []
    ent_area, host_areas = {}, {}
    try:
        devs = {d.get("id"): d for d in (_client.device_registry() or [])}
        ents = _client.entity_registry() or []
        dev_by_entry = {}
        for d in devs.values():
            for eid in (d.get("config_entries") or []):
                dev_by_entry.setdefault(eid, []).append(d)
        for e in ents:
            a = e.get("area_id") or (devs.get(e.get("device_id")) or {}).get("area_id")
            if e.get("entity_id"):
                ent_area[e["entity_id"]] = a
        for en in _pe._all():
            dd = en.get("data") or {}
            host = dd.get("host") or dd.get("ip_address") or dd.get("ip")
            if host:
                host_areas.setdefault(str(host), set()).update(
                    d.get("area_id") for d in dev_by_entry.get(en.get("entry_id"), []) if d.get("area_id"))
    except Exception:                                            # noqa: BLE001
        pass
    out = _pl.ingest(rows, ent_area=ent_area, host_areas=host_areas)
    # REGISTER 1182 — the audit's item 4 (Dave 3 Nov 08:58 "yes" to 10 an hour): a platform warning whose OWN count rose
    # by autofix.REPEAT_PER_HOUR within the hour goes to Assist like any Health problem — once per message per day.
    try:
        for row in _autofix_mod.repeating(rows):
            inc = _autofix_mod.repeat_incident(row)
            print("  [platform-log] repeating: %s — %s" % (inc["title"], inc["cause"][:200]), flush=True)
            try:
                if _journal_mod is not None:
                    _journal_mod.emit("site", "platform_warning_repeating",
                                      {"title": inc["title"], "cause": inc["cause"], "rose": row.get("rose")})
            except Exception:                                    # noqa: BLE001
                pass
            if _health_auto_on() and _autofix_mod.allowed(inc["subject"]):     # 1335: paused in Pro → stays on Health
                threading.Thread(target=_health_to_assist, args=(inc,), name="proos-log-assist", daemon=True).start()
    except Exception as e:                                       # noqa: BLE001
        print("  [platform-log] repeat check failed: %s" % e, flush=True)
    return out


def _platform_faults_loop():
    from proos import platformfaults as _pf
    time.sleep(30)
    while True:
        try:
            _platform_faults_read()
        except Exception as e:                                   # noqa: BLE001
            print("  [platform-faults] read failed: %s" % e, flush=True)
        try:
            _platform_log_read()                                 # register 1027: the platform's integration log
        except Exception as e:                                   # noqa: BLE001
            print("  [platform-log] read failed: %s" % e, flush=True)
        time.sleep(_pf.READ_EVERY_S)


def _platform_fault_fix(iid, kind):
    """A platform card's button (register 1014). Reload goes through the platform's own reload (the same REST path
    the app's Reload button uses); Check Again re-reads the platform. The card clears only when the platform's next
    reading says the problem is gone — never because this call returned."""
    from proos import platformfaults as _pf
    card = next((c for c in _pf.cards() if c["id"] == iid), None)
    if not card:
        return {"ok": True, "cleared": True, "note": "Already clear — the platform no longer reports it."}
    act = next((a for a in card.get("actions") or [] if kind in (None, a.get("kind"))), None)
    if not act:
        return {"error": "no such action"}
    if act["kind"] == "pf_full_backup":
        return _backup_include_addons_now(iid)
    if act["kind"] == "uni_relink":
        # REGISTER 1255 — Set Up Again from the UniFi card: the installer's press is the consent to replace it
        _dom = next((e.get("domain") for e in (_pf.snapshot().get("entries") or []) if e.get("entry_id") == act.get("entry")), "unifi")
        res = _unifi_link(replace=True, app="protect" if _dom == "unifiprotect" else "network")
        if _journal_mod is not None:
            try:
                _journal_mod.emit("site", "repair", {"incident": iid, "action": "uni_relink", "ok": bool(res.get("ok")),
                                                     "words": res.get("words") or res.get("did") or res.get("error")})
            except Exception:                                    # noqa: BLE001
                pass
        if not res.get("ok"):
            return {"error": res.get("words") or res.get("skipped") or res.get("error") or "not set up"}
    if act["kind"] == "pf_suggest":
        # 1342: the box's own fix for its own issue (a Supervisor resolution suggestion — start or restart an app)
        try:
            _supervisor_req("POST", "/resolution/suggestion/%s" % act["uuid"], None)
            ok = True
        except Exception as e:                                   # noqa: BLE001
            ok, _why = False, str(e)
        if _journal_mod is not None:
            try:
                _journal_mod.emit("site", "repair", {"incident": iid, "action": "pf_suggest", "ok": ok,
                                                     "words": act.get("label")})
            except Exception:                                    # noqa: BLE001
                pass
        if not ok:
            return {"error": "The box refused: %s" % _why}
        time.sleep(8)
    if act["kind"] == "pf_reload":
        ok = _reload_entry(act.get("entry"))
        if _journal_mod is not None:
            try:
                _journal_mod.emit("site", "repair", {"incident": iid, "action": "pf_reload", "ok": bool(ok)})
            except Exception:                                    # noqa: BLE001
                pass
        if not ok:
            return {"error": "The platform refused the reload."}
        time.sleep(5)
    _platform_faults_read()
    still = any(c["id"] == iid for c in _pf.cards())
    return {"ok": True, "did": "platform_fix", "cleared": not still,
            "note": ("Still reported by the platform: " + card["cause"]) if still
            else "The platform no longer reports it."}


class _SweepReaders:
    """The Full Assist Sweep's readers (register 663) — every one a platform or ProOS
    reading that already exists; the sweep adds no transport of its own."""
    def vitals(self):
        from proos import vitals as _v
        return _v.read()

    def self_update(self):
        fn = getattr(_healthmon_mod, "SELF_UPDATE_FN", None) if _healthmon_mod else None
        eid = fn() if fn else None
        if not eid:
            return None
        row = _client._req("GET", "/api/states/%s" % eid) or {}
        return dict(row.get("attributes") or {}, last_changed=row.get("last_changed"),
                    running=CORE_VERSION)

    def phones(self):
        svcs = _client._req("GET", "/api/services") or []
        for d in svcs:
            if d.get("domain") == "notify":
                return sorted(k for k in (d.get("services") or {}) if k.startswith("mobile_app_"))
        return []

    def push_status(self):
        return push_status()

    def phone_names(self):
        """{notify service: the phone's own name} from the platform's mobile_app entries."""
        out = {}
        try:
            for e in (_client.config_entries() or []):
                if e.get("domain") == "mobile_app" and e.get("title"):
                    svc = "mobile_app_" + _slug_ha(e["title"])
                    out[svc] = e["title"]
        except Exception:                                        # noqa: BLE001
            pass
        return out

    def config_entries(self):
        return _client.config_entries()

    def registries(self):
        return netmap.load_registries(client=_client)

    def project(self):
        return project.load() or {}

    def watchers(self):
        return _watcher.report() if _watcher else {}

    def states(self):
        return {r.get("entity_id"): r for r in (_all_states(_client) or [])}

    def incidents(self):
        return [i for i in (_healthmon_mod.incidents() if _healthmon_mod else []) if i.get("kind") != "sweep"]

    def gear(self):
        if not _network_integration_present():
            return None
        g = _controller_gear()
        if g is None:
            raise RuntimeError("the network integration is set up but lists no gear")
        return g

    def activities(self, room):
        return (project.activities_status(_client, project.load(), room) or {}).get("activities") or []

    def backups(self):
        return _platform_backup_cfg()

    def system_log(self):
        from proos.ha_ws import ws_command
        return ws_command(_client.base_url, _client._token, "system_log/list", timeout=15) or []

    def savant(self):
        f = getattr(_ctlbridge, "feed", None) if "_ctlbridge" in globals() and _ctlbridge else None
        if _savantfeed_mod is None:
            return None
        on = bool(_savantfeed_mod.load_config().get("enabled"))
        st = f.status() if (f and hasattr(f, "status")) else {}
        return {"enabled": on, "connected": bool(st.get("connected"))}


def _sweep_run(trigger):
    from proos import sweep as _sw
    try:
        rep = _sw.run(_SweepReaders(), trigger=trigger)
        if rep.get("state") == "done":
            print("  [sweep] %s (%s)" % (rep.get("headline"), trigger), flush=True)
            try:
                _journal_mod.emit("site", "sweep_done", {"trigger": trigger, "counts": rep.get("counts")})
            except Exception:                                    # noqa: BLE001
                pass
        return rep
    except Exception as e:                                       # noqa: BLE001
        print("  [sweep] failed: %s" % e, flush=True)
        return {"state": "error", "error": str(e)}


def _sweep_loop():
    """The daily Full Assist Sweep (Dave's ruling R1, register 663). "Ran today" is read
    from the saved report, so a restart never runs a second one."""
    from proos import sweep as _sw
    time.sleep(120)
    while True:
        try:
            if _sw.due():
                _sweep_run("daily")
        except Exception as e:                                   # noqa: BLE001
            print("  [sweep] schedule error: %s" % e, flush=True)
        time.sleep(60)


_RECONNECT_LOOK_S = 60   # plumbing: how often Core looks for an integration stuck in "setup_error" (register 798)


def _reconnect_once():
    """One look (register 798): an integration the platform left in "setup_error" after a power cut is reloaded
    through the platform's own reload once its device answers. Only with the add-on's auto_heal on."""
    from proos import reconnect as _rc
    if not bool(_opt("auto_heal", False)) or _client is None:
        return []
    from proos import platform_entries as _pe

    def _data(eid):
        e = _pe.by_id(eid) or {}
        return e.get("data") or {}

    def _log(ev):
        if _journal_mod is not None:
            _journal_mod.emit("site", "auto_heal", ev)

    return _rc.check(_client.config_entries(), _data, _client.reload_integration, _log)


def _standing_names() -> dict:
    """Entity names and "area:<id>" room names, for standing instructions' sentences (register 1316)."""
    out = {}
    try:
        for st in (_client._req("GET", "/api/states") or []):
            nm = (st.get("attributes") or {}).get("friendly_name")
            if nm:
                out[st.get("entity_id")] = nm
        for a in (_client.area_registry() or []):
            out["area:" + str(a.get("area_id"))] = a.get("name") or a.get("area_id")
    except Exception:                                            # noqa: BLE001
        pass
    return out


def _standing_area_of(eid: str):
    """The room an entity is in — its own area, else its device's (register 1316)."""
    try:
        ent = next((e for e in (_client.entity_registry() or []) if e.get("entity_id") == eid), None)
        if not ent:
            return None
        if ent.get("area_id"):
            return ent["area_id"]
        dev = next((d for d in (_client.device_registry() or []) if d.get("id") == ent.get("device_id")), None)
        return (dev or {}).get("area_id")
    except Exception:                                            # noqa: BLE001
        return None


def _standing_activity_of(area: str):
    """(state, label) of the room's ProOS activity sensor — what the room is doing (register 1316)."""
    try:
        st = _client._req("GET", "/api/states/sensor.proos_activity_%s" % area) or {}
        return st.get("state"), (st.get("attributes") or {}).get("label")
    except Exception:                                            # noqa: BLE001
        return None, None


def _supervisor_req(method, path, body):
    """A Supervisor call whose refusal comes back as the Supervisor's own words (register 813)."""
    from proos import sysadmin as _sa
    import urllib.error as _ue
    try:
        return _sa._req(method, path, body, timeout=30)
    except _ue.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("message") or str(e)
        except Exception:                                        # noqa: BLE001
            msg = str(e)
        raise RuntimeError(msg)


def _update_checks():
    """The box's own readings after an update (register 813) — or None while the platform is still starting."""
    from proos import sysadmin as _sa, frontdoor as _fd
    try:
        entries = _client.config_entries() if _client is not None else None
    except Exception:                                            # noqa: BLE001
        entries = None
    if not entries:
        return None
    out = [("platform", True, "The platform answers and lists its %d integrations." % len(entries))]
    addr = _fd.platform_address(_sa._info)
    door_ok = False
    if addr:
        try:
            socket.create_connection(addr, 5).close()
            door_ok = True
        except OSError:
            pass
    out.append(("front_door", door_ok, "ProOS's front door reaches the platform inside the box." if door_ok
                else "ProOS's front door can't reach the platform inside the box."))
    stuck = [e.get("title") or e.get("domain") for e in entries
             if e.get("state") in ("setup_error", "setup_retry") and not e.get("disabled_by")]
    out.append(("integrations", not stuck, "Every integration loaded." if not stuck
                else "Not loaded yet: %s (Core keeps reloading a stuck one once its device answers)." % ", ".join(stuck[:8])))
    return out


def _platform_update_once():
    from proos import sysadmin as _sa, platformupdates as _pu

    def _log(ev):
        if _journal_mod is not None:
            _journal_mod.emit("site", "platform_update", dict(ev, action="finished"))
        print("  [updates] %s" % ev.get("words"), flush=True)

    return _pu.check(_sa._info, _update_checks, _log)


def _music_speakers():
    """The committed rooms' speakers the speaker-music service can talk to (register 880: what the warmer keeps warm)."""
    out = []
    try:
        from proos import speakermusic as _spm
        from proos.membership import area_of as _area_of
        proj = project.load() or {}
        areas = set((r.get("area_id") or k) for k, r in (proj.get("areas") or {}).items() if r and r.get("committed"))
        dev_area = {d.get("id"): d.get("area_id") for d in (_client.device_registry() or [])}
        for e in _client.entity_registry() or []:
            if _spm.can_speak(e) and _area_of(e, dev_area) in areas:
                out.append(e.get("entity_id"))
    except Exception:                                            # noqa: BLE001
        return []
    return sorted(set(out))


def _voice_after_shortcuts(res):
    """Register 879: a room's App Shortcuts changed in Pro → the apps sentences and the music sentence's taken
    list follow at once. The result rides on the route's answer as `voice`; a failure is said, never hidden."""
    try:
        from proos import voiceapps as _vapps
        res["voice"] = _vapps.rewrite_after_shortcuts(_client, project)
    except Exception as e:                                       # noqa: BLE001
        res["voice"] = {"error": str(e)[:160]}
    return res


def _music_order_read():
    """STAGE 6 (register 896): the home's music service order, as Pro shows it — what is saved (Pro's, else the add-on
    option) and the services the home's speakers actually have, read from the speakers themselves (never a list typed
    into code)."""
    from proos import musicsearch as _msx, speakermusic as _spm
    saved = _msx.saved_order()
    have = []
    try:
        for e in (_client.entity_registry() or []):
            if not _spm.can_speak(e):
                continue
            try:
                had = _msx.speaker_services(_client, e.get("entity_id"))
            except Exception:                                    # noqa: BLE001
                had = None
            for _sid, _acct, name in ((had or (None, None, None, []))[3] or []):
                if name and name not in have:
                    have.append(name)
    except Exception:                                            # noqa: BLE001
        pass
    order = saved if saved is not None else [x for x in _msx.preferred_order()]
    # register 896b (seen on the box 16 Oct): listed in the speaker's own order, the page showed Sonos Radio first while a
    # spoken "play" would try Spotify first (streaming before radio). The list is the order voice actually uses.
    have = [x[2] for x in _msx.order_services([(i, None, n) for i, n in enumerate(have)])]
    return {"order": order, "source": "pro" if saved is not None else ("option" if order else None), "services": have}


def _voice_phrases_set(entity_id=None, phrases=None):
    """STAGE 4 (register 894): Pro's route and Assist share ONE setter (voicephrases.set_phrases)."""
    from proos import voicephrases as _vph
    st, body = _vph.set_phrases(_client, _ws_call, entity_id, phrases)
    if _journal_mod is not None and entity_id and st == 200:
        try:
            _journal_mod.emit("site", "voice_phrases", {"entity": entity_id, "phrases": body.get("phrases"),
                                                        "action": body.get("action")})
        except Exception:                                        # noqa: BLE001
            pass
    return st, body


def _voice_favs_write(saved):
    """REGISTER 855: the favourites' sentences — the platform's browser read through Core's own websocket helper,
    the speaker's brand from the platform's registry (a Sonos adds its own playlists)."""
    from proos import voicefavs as _vfavs
    from proos import speakermusic as _spm0
    from proos.ha_ws import ws_command as _wsc

    def _ws(msg_type, **fields):
        return _wsc(_client.base_url, _client._token, msg_type, timeout=12, **fields)
    return _vfavs.voice_favs(_client, _ws, saved, platform_of=lambda eid: _spm0.platform_of(_client, eid))


def _rooms_tidy_once():
    """REGISTER 817: once at start — every entity the platform flags (a room of its own, no name of its own) has its room
    moved to its device, the same room; nothing changes room. Each move goes to the Master Log."""
    from proos import roomplace as _rp
    if _client is None:
        return []
    done = _rp.tidy(_client)
    for row in done:
        if _journal_mod is not None:
            _journal_mod.emit("site", "room_tidy", dict(row, why="platform 2026.10: a room belongs on the device when "
                                                                   "the entity has no name of its own"))
        print("  [rooms] %s: room %s now on its device%s" % (row.get("entity"), row.get("room"),
              "" if row.get("ok") else " — FAILED: %s" % row.get("error")), flush=True)
    return done


def _reconnect_loop():
    time.sleep(90)
    try:
        _rooms_tidy_once()
    except Exception as e:                                       # noqa: BLE001
        print("  [rooms] tidy failed: %s" % e, flush=True)
    while True:
        try:
            _reconnect_once()
        except Exception as e:                                   # noqa: BLE001
            print("  [reconnect] look failed: %s" % e, flush=True)
        try:
            _platform_update_once()
        except Exception as e:                                   # noqa: BLE001
            print("  [updates] check failed: %s" % e, flush=True)
        time.sleep(_RECONNECT_LOOK_S)


# Keep the awareness watch list in step with HA without a restart. Boot and the
# post-commission /reachability/refresh already re-discover; this is the periodic
# safety net so the list never drifts if a device is added or deleted outside
# those paths. Set PROOS_WATCH_REDISCOVER_SEC=0 to disable.
_WATCH_REDISCOVER_SEC = int(os.environ.get("PROOS_WATCH_REDISCOVER_SEC", "300") or "300")



# ── Android TV passive app learner ───────────────────────────────────────────
# Android TV boxes can't be asked what's installed (no API without ADB), but the
# integration DOES report the package id of whatever is open right now. So ProOS
# learns by watching: every time someone opens an app on a Shield, we record it
# into that box's app list, which is what the integration publishes as
# source_list. Normal viewing fills the list in; nobody sets anything up, and an
# app that's been opened is proof it's installed — so a launch can never fail
# with "item not found". Set PROOS_ATV_LEARN=0 to disable.
_ATV_LEARN = (os.environ.get("PROOS_ATV_LEARN", "1") or "1") != "0"
# entry_id -> does this box's driver actually keep an app list we push to it?
# False means "learn into our own ledger only" — everything still works.
_ATV_PUSH = {}
_ATV_LEARN_SEC = int(os.environ.get("PROOS_ATV_LEARN_SEC", "20") or "20")
# Launcher / system surfaces are not user apps.
# REGISTER 1060 (Dave 29 Oct 07:24 "Also adds as app ?/"): com.google.android.apps.mediashell is the box's own Google Cast
# receiver — what the box reports whenever ANYTHING is cast to it. The learner took it for an app ("Mediashell").
_ATV_SKIP = re.compile(
    r"(tvlauncher|leanbacklauncher|tungsten|katniss|backdrop|tvrecommendations|mediashell|"
    r"^com\.android\.|^android$|inputmethod|gsf$|\.tts$|packageinstaller|settings)", re.I)


# Package -> proper product name. NAMING ONLY: whether an app exists always
# comes from the device. Unknown packages fall back to a tidy guess.
_ATV_NAMES = {
    # REGISTER 1063: the packages a Shield ACTUALLY reported in Dave's 29 Oct test (1062) — the guessed ones below
    # (au.com.seven.inferno, au.com.sbs.ondemand.tv …) were never what the box said, so these apps were named
    # "Swm", "Ondemand" and "Androidtv". Naming only.
    "com.swm.live": "7plus",
    "com.sbs.ondemand.tv": "SBS On Demand",
    "au.com.tenplay": "10",
    "com.apple.atve.androidtv.appletv": "Apple TV",
    "au.com.foxtel.atv": "Foxtel",
    "com.netflix.ninja": "Netflix",
    "com.disney.disneyplus": "Disney+",
    "com.amazon.amazonvideo.livingroom": "Prime Video",
    "com.google.android.youtube.tv": "YouTube",
    "com.google.android.youtube.tvmusic": "YouTube Music",
    "au.com.foxtel.play": "Foxtel",
    "au.com.foxtel.now": "Foxtel Now",
    "com.wbd.stream": "HBO Max",
    "com.hbo.hbonow": "HBO Max",
    "au.com.streamotion.binge": "BINGE",
    "au.com.kayosports.kayoapp": "Kayo",
    "au.com.streamotion.ares": "Kayo",
    "au.com.stan.and.tv": "Stan",
    "au.com.stan.and": "Stan",
    "au.net.abc.iview": "ABC iview",
    "au.com.mi9.jumpin.tv": "9Now",
    "au.com.ninemsn.tv": "9Now",
    "au.com.seven.inferno": "7plus",
    "au.com.seventwo.android": "7plus",
    "au.com.sbs.ondemand.tv": "SBS On Demand",
    "au.com.network.ten.tenplay": "10 play",
    "com.plexapp.android": "Plex",
    "com.spotify.tv.android": "Spotify",
    "com.paramount.android.pplus": "Paramount+",
    "com.tubitv": "Tubi",
    "tv.twitch.android.app": "Twitch",
    "com.formulaone.production": "F1 TV",
    "com.ubnt.unifi.protect": "UniFi Protect",
    "org.xbmc.kodi": "Kodi",
    "com.android.vending": "Play Store",
    "com.nvidia.tegrazone3": "NVIDIA Games",
}
# Segments that carry no brand meaning — dropped when guessing a name.
_ATV_NOISE = {"com", "au", "net", "org", "tv", "android", "app", "apps", "and",
              "live", "livingroom", "play", "ninja", "stream", "production",
              "mobile", "client", "player", "main", "inferno", "ares"}


def _atv_pretty(pkg, app_name):
    """Readable name: curated map, else the integration's own label when it's a
    real one, else the most brand-like segment of the package id."""
    if pkg in _ATV_NAMES:
        return _ATV_NAMES[pkg]
    nm = (app_name or "").strip()
    if nm and nm != pkg and "." not in nm:
        return nm
    parts = [p for p in pkg.split(".") if p and p.lower() not in _ATV_NOISE]
    if not parts:
        parts = pkg.split(".")
    # Prefer the LAST meaningful segment, unless the one before it is longer and
    # more distinctive (abc.iview -> "ABC iview", foxtel.play -> "Foxtel").
    word = parts[-1]
    if len(parts) >= 2 and len(parts[-2]) > len(word):
        word = parts[-2]
    return word.replace("_", " ").title()


def _atv_copy_apps(from_entity, to_entities):
    """Copy one box's learned app list onto other Android TV boxes.

    Learning by watching is honest but slow, and a household's boxes are nearly
    always built the same. Copying is still EVIDENCE — an installer asserting
    "these boxes are identical" — rather than a guess, so it stays inside the
    rule that nothing is offered unless someone real vouched for it. The
    installer owns the claim; ProOS doesn't make it on its own."""
    src_entry, _ = _atv_entry_for(from_entity)
    if not src_entry:
        return {"error": "that source isn't an Android TV box"}
    apps = _atv_apps_of(src_entry)           # the platform's own list for the source box
    if not apps:
        return {"error": "that box has no apps to copy yet"}
    copied, skipped = [], []
    for eid in (to_entities or []):
        if eid == from_entity:
            continue
        entry, _ = _atv_entry_for(eid)
        if not entry:
            skipped.append({"entity_id": eid, "why": "not an Android TV box"})
            continue
        res = _atv_write_apps(eid, [{"id": k, "name": v} for k, v in apps.items()])
        if res.get("ok"):
            copied.append(eid)
        else:
            skipped.append({"entity_id": eid, "why": res.get("error") or "the integration did not take it"})
    print("  [androidtv] copied %d apps from %s to %d box(es)"
          % (len(apps), from_entity, len(copied)), flush=True)
    return {"ok": True, "count": len(apps), "copied": copied, "skipped": skipped}


def _atv_boxes():
    """Every Android TV media player, with how many apps it knows.

    Names come from the live state's friendly_name — the registry's own name
    fields are frequently empty, which left an installer picking between raw
    entity_ids."""
    out = []
    try:
        for e in (_client.entity_registry() or []):
            eid = e.get("entity_id") or ""
            if not eid.startswith("media_player.") or e.get("platform") not in _ATV_DOMAINS:
                continue
            entry = e.get("config_entry_id") or ""
            name = (e.get("name") or e.get("original_name") or "").strip()
            if not name:
                try:
                    st = _client._req("GET", "/api/states/%s" % eid) or {}
                    name = ((st.get("attributes") or {}).get("friendly_name") or "").strip()
                except Exception:
                    name = ""
            if not name:
                name = eid                    # the id itself, never invented (reg 440)
            out.append({"entity_id": eid, "entry_id": entry, "name": name,
                        "apps": len(_atv_apps_of(entry))})
    except Exception:
        pass
    return sorted(out, key=lambda r: r["name"].lower())


def _site_app_names():
    """Every app name any media player in this home reports, from any platform.

    Apple TV and Samsung publish a source_list; Android boxes have no such API
    so ProOS's own ledger stands in. One list, so ONE tile pack covers every
    device — which is the whole point of keeping artwork central."""
    names = set()
    # register 1824 (read on Dave's box, 9 Dec 2026: 26 of 48 "missing tiles" were Sonos favourites and stations): the source
    # list of a speaker ProOS plays music through is its favourites, not apps — it is not read. Decided by the registry's own
    # word for the device (the one rule for a music speaker). If the registry cannot be read, nothing is dropped by guess.
    speakers = set()
    try:
        from proos import speakermusic as _spm0
        speakers = set(e.get("entity_id") for e in (_client.entity_registry() or []) if _spm0.can_speak(e))
    except Exception:
        speakers = set()
    try:
        for st in (_all_states(_client) or []):
            eid = st.get("entity_id") or ""
            if not eid.startswith("media_player.") or eid in speakers:
                continue
            for nm in ((st.get("attributes") or {}).get("source_list") or []):
                if isinstance(nm, str) and nm.strip():
                    names.add(nm.strip())
    except Exception:
        pass
    try:
        # an Android box's names are the platform's entry options (reg 442)
        for e in (_client.entity_registry() or []):
            if (e.get("entity_id") or "").startswith("media_player.") and e.get("platform") in _ATV_DOMAINS:
                for nm in _atv_apps_of(e.get("config_entry_id") or "").values():
                    if isinstance(nm, str) and nm.strip():
                        names.add(nm.strip())
    except Exception:
        pass
    return sorted(names)


def _atv_held(entity_id):
    """{package: name} the platform's entry holds for this Android TV box; {} for anything else (register 918)."""
    try:
        entry, _ = _atv_entry_for(entity_id)
        # 1060: a system surface learned before it was on the skip list (the Cast receiver) is never offered as an app.
        # Hidden, not deleted — the platform's own entry is left as it is.
        return {k: v for k, v in (_atv_apps_of(entry) if entry else {}).items() if not _ATV_SKIP.search(k)}
    except Exception:                                        # noqa: BLE001
        return {}


def _atv_learn_now(entity_id):
    """Learn from Device (register 918): teach the box's entry the app it is on right now, and say what happened."""
    entry_id, _ = _atv_entry_for(entity_id)
    if not entry_id:
        return {"error": "Learn from Device is for Android TV boxes like the Shield — an Apple TV or a TV "
                         "publishes its own app list."}
    st = _client._req("GET", "/api/states/%s" % entity_id) or {}
    at = st.get("attributes") or {}
    nm_dev = at.get("friendly_name") or entity_id
    if str(st.get("state") or "") in ("off", "standby", "unavailable", "unknown", ""):
        return {"error": "%s is off. Turn it on, open the app with its remote, then press Learn from Device." % nm_dev}
    pkg = (at.get("app_id") or "").strip()
    if not (pkg and "." in pkg) or _ATV_SKIP.search(pkg):
        return {"error": "%s is on its home screen. Open the app on it with its remote, then press Learn from "
                         "Device." % nm_dev}
    name = _atv_pretty(pkg, at.get("app_name"))
    if pkg in _atv_apps_of(entry_id):
        return {"ok": True, "package": pkg, "name": name, "added": False,
                "said": "%s already knows %s." % (nm_dev, name)}
    res = _atv_write_apps(entity_id, [{"id": pkg, "name": name}])
    if not res.get("ok"):
        return {"error": "%s is on %s, but the integration wouldn't hold it: %s"
                         % (nm_dev, name, res.get("error") or "refused"), "package": pkg}
    return {"ok": True, "package": pkg, "name": name, "added": True,
            "said": "Learned %s from %s." % (name, nm_dev)}


def _atv_learn_pass():
    """One sweep per Android TV media_player (register 442).

    The platform's entry is the master list. An app seen running on screen
    (app_id) that the entry does not hold is TAUGHT to the entry through its
    own options flow — once. Nothing is pushed back: an app the installer
    deleted in the platform stays deleted, and an app the platform holds but
    is not publishing is the integration's business, reported as such."""
    try:
        ents = [e for e in (_client.entity_registry() or [])
                if (e.get("entity_id") or "").startswith("media_player.")
                and e.get("platform") in _ATV_DOMAINS]
    except Exception as ex:  # noqa: BLE001
        print("  [androidtv] cannot read the entity registry: %s" % ex, flush=True)
        return
    for e in ents:
        eid = e.get("entity_id")
        try:
            entry_id, _published = _atv_entry_for(eid)
            if not entry_id:
                continue
            if _ATV_PUSH.get(entry_id) is False:
                continue      # this box's driver refused an app list; said once
            held = _atv_apps_of(entry_id)
            # Capture whatever is on screen right now — an app that's open is
            # proof it's installed, which is the only reliable source we have.
            st = _client._req("GET", "/api/states/%s" % eid) or {}
            at = st.get("attributes") or {}
            pkg = (at.get("app_id") or "").strip()
            if not (pkg and "." in pkg and not _ATV_SKIP.search(pkg)) or pkg in held:
                continue
            name = _atv_pretty(pkg, at.get("app_name"))
            res = _atv_write_apps(eid, [{"id": pkg, "name": name}])
            if res.get("ok"):
                _ATV_PUSH[entry_id] = True
                print("  [androidtv] taught the integration %s (%s) on %s"
                      % (name, pkg, eid), flush=True)
            else:
                _ATV_PUSH[entry_id] = False
                print("  [androidtv] %s: this box's driver won't hold an app list — "
                      "%s" % (eid, res.get("error") or "refused"), flush=True)
        except Exception as ex:  # noqa: BLE001
            print("  [androidtv] %s: learn pass failed — %s" % (eid, ex), flush=True)
            continue


def _atv_learn_loop():
    if not _ATV_LEARN:
        return
    import time as _t
    _t.sleep(45)          # let HA settle after boot
    while True:
        try:
            _atv_learn_pass()
        except Exception as ex:  # never let the loop die
            print("  [androidtv] learn error: %s" % ex, flush=True)
        _t.sleep(_ATV_LEARN_SEC)


def _watch_rediscover_loop():
    """Every interval: re-derive reachability and re-discover the current always-on
    devices, so newly-added devices start being watched and deleted ones drop off
    (no stale red aura). Uses the default set_watches — it ignores an empty result
    so a transient HA hiccup can't wipe live watches; a genuine full wipe is left
    to the factory reset / boot."""
    if _WATCH_REDISCOVER_SEC <= 0:
        return
    import time as _t
    # REGISTER 440: the platform's own registry events are the trigger, not
    # only the clock. The stream bumps registry_generation() on every
    # area/device/entity registry change; the loop wakes within seconds of
    # one (settled for 3 s so a burst of edits is one rediscovery) instead of
    # carrying a renamed room or a re-homed device for up to five minutes.
    _seen_gen = None
    while True:
        _slept = 0.0
        while _slept < _WATCH_REDISCOVER_SEC:
            _t.sleep(5)
            _slept += 5
            try:
                _gen = _ha_stream.registry_generation() if (_ha_stream and _ha_stream.registry_watched()) else None
            except Exception:  # noqa: BLE001
                _gen = None
            if _gen is not None and _seen_gen is not None and _gen != _seen_gen:
                _t.sleep(3)          # let the burst settle
                try:
                    _gen = _ha_stream.registry_generation()
                except Exception:  # noqa: BLE001
                    pass
                _seen_gen = _gen
                print("  watches · registry changed on the platform — re-discovering now", flush=True)
                break
            if _gen is not None and _seen_gen is None:
                _seen_gen = _gen
        # Register 149 — Dave: "this needs to be auto enabled WHEN the UniFi
        # Network Integration is ADDED." Boot is not when that happens. The
        # provider can appear at any moment, so the check rides the loop that
        # already watches for new devices: add the integration at 3pm and its
        # traffic sensors are on within minutes, with no restart and no tap.
        # ensure_traffic_sensors is a no-op ("already_on") once they exist.
        try:
            ensure_witness_evidence("integration_added")
        except Exception:                                        # noqa: BLE001
            pass
        try:
            apply_auto_reachability()
            w = discover_watches(client=_client)   # raises on hard failure -> caught below, list kept
            if _watcher is not None:
                before = len(_watcher.watches)
                # allow_empty=True so removing the last device actually clears the list.
                # discover_watches returns [] ONLY when the registries genuinely have nothing:
                # load_registries falls back to on-disk .storage if the live read hiccups, so an
                # empty result is authoritative, never a transient blip that could wipe watches.
                _watcher.set_watches(w, allow_empty=True)
                if len(w) != before:
                    print(f"  watches · self-heal {before} -> {len(w)} device(s)", flush=True)
        except Exception as e:  # never let the loop die
            print(f"  watches · self-heal error: {e}", flush=True)
        # Re-provision room activities too, so a device added between reboots —
        # especially a slow-registering one like an Apple TV, whose entities appear
        # a beat after a fast TV's — gets its activity without a restart. sync_all is
        # create-if-absent, so this only ever fills gaps and never clobbers edits.
        try:
            _sres = sync.sync_all(_client)
            _created = (_sres.get("totals") or {}).get("created", 0)
            if _created:
                print(f"  sync · self-heal created {_created} activity script(s)", flush=True)
        except Exception as e:
            print(f"  sync · self-heal error: {e}", flush=True)


# The no-auto-room quarantine loop was RETIRED 4 Aug 2026 — ProOS no
# longer fights HA for room membership. See the tombstone in
# proos/project.py. Benched: tests/quarantine_retired_bench.py


# (The ProOS auto-backup loop that stood here is DELETED — Dave's ruling, 2 Oct 2026,
# register 662: the platform's own automatic backups run the schedule. It took a
# second full backup every day beside the platform's, and another after any Core
# restart past its time, because "done today" was remembered in memory only.)


# ── HABITS, NIGHTLY (12 Sep 2026, register 430 — stage H1) ─────────────────
# Once shortly after boot, then once a day at 02:10, every room's journal is
# read and its usage patterns written to /data/habits.json. The same guard
# shape as the auto-backup loop: fires once on/after the minute each day.
# Reads only the journal; writes only that file; the engine never reads it.
_last_habits_date = None


def _habits_loop():
    global _last_habits_date
    from proos import habits as _habits, journal as _journal, usage as _usage
    time.sleep(90)                       # let the journal warm after a cold boot
    try:
        d = _habits.refresh(_journal, _usage)
        print("  habits: %d rooms seen, %d with a habit" % (d.get("rooms_seen", 0),
              d.get("rooms_with_habits", 0)), flush=True)
    except Exception as e:                                       # noqa: BLE001
        print("  habits: first pass failed: %s" % e, flush=True)
    while True:
        now = datetime.datetime.now()
        today = now.date().isoformat()
        scheduled = now.replace(hour=2, minute=10, second=0, microsecond=0)
        if now >= scheduled and _last_habits_date != today:
            try:
                d = _habits.refresh(_journal, _usage)
                print("  habits: nightly — %d rooms seen, %d with a habit"
                      % (d.get("rooms_seen", 0), d.get("rooms_with_habits", 0)), flush=True)
            except Exception as e:                               # noqa: BLE001
                print("  habits: nightly failed: %s" % e, flush=True)
            _last_habits_date = today
        time.sleep(60)


def _ma_credential_status() -> dict:
    """Present Music Assistant's existing (un-migrated) credentials in the
    unified masked shape, so the central /credentials view is complete without
    moving MA off its own /data files yet. Never returns the raw token."""
    conn = _load_ma_conn()
    admin_tok = _load_ma_admin_token()
    tok = conn[2] if conn else None
    if conn:
        kind = "long_lived" if admin_tok else "ha_discovery"
    elif admin_tok:
        kind = "long_lived"
    else:
        kind = None
    return {
        "service": "music_assistant",   # protocol id — NOT a served word
        "name": "ProOS Music",
        "set": bool(conn),
        "kind": kind,
        "host": conn[0] if conn else None,
        "admin": bool(admin_tok),
        "last4": _last4(tok) if tok else None,
        "managed_by": "music",  # writes go through the /music routes, not /credentials
    }


def _last4(tok):
    if not tok:
        return None
    return tok[-4:] if len(tok) >= 4 else "*" * len(tok)


# ── Push (APNs) ──────────────────────────────────────────────────────────────
# The account-wide Apple .p8 key lives in the credential store under "apns":
# the PEM is the token; key_id/team_id/topic/env ride in meta. Per-device tokens
# are never stored -- they arrive inside each notification HA POSTs to /push.
# ONE KEY PER APPLE SERVER (16 Oct 2026, register 893). Apple now issues push keys that work on only ONE of its two
# servers — the test server (sandbox: apps run from Xcode, the …ProOS.dev build) or the live server (production:
# TestFlight and App Store). Dave's box held one key and sent with it to both: the test server delivered, the live
# server refused every alert with BadEnvironmentKeyInToken. So a key can be loaded for one server ("apns_sandbox",
# "apns_production") or, as before, for both ("apns" — older keys work on both). A phone's alert is signed with its
# own server's key, else the both-servers key. Which server a phone needs comes from its app (…ProOS.dev = test).
_APNS_SLOTS = {"sandbox": "apns_sandbox", "production": "apns_production", "both": "apns"}


def _apns_cred(env=None):
    slots = ([_APNS_SLOTS[env]] if env in ("sandbox", "production") else []) + ["apns"]
    for slot in slots:
        p8 = _creds.get(slot)
        if not p8:
            continue
        m = _creds.meta(slot)
        return {"p8": p8, "key_id": m.get("key_id"), "team_id": m.get("team_id"),
                "topic": m.get("topic"), "env": env or m.get("env", "production"), "slot": slot}
    return None


def _no_key_words(env):
    """What a phone's alert record says when its Apple server has no key (register 897): the missing server named when
    the other one has a key; the plain words only when no key is loaded at all."""
    if _apns_cred("production" if env == "sandbox" else "sandbox"):
        return ("no key for Apple's %s is loaded — %s need one (Pro › System Setup › Notifications)"
                % (("test server", "developer builds of the app") if env == "sandbox"
                   else ("live server", "TestFlight and App Store builds")))
    return "ProOS Connect doesn't hold the Apple push key yet (register 1348: the key lives only on ProOS Connect)"


def _retire_push_keys(ready):
    """REGISTER 1348: once ProOS Connect holds the Apple push key, the keys loaded into this box are removed."""
    if not ready.get("push"):
        return []
    gone = [slot for slot in _APNS_SLOTS.values() if _creds.get(slot)]
    for slot in gone:
        _creds.delete(slot)
    return ["Apple push key (%s)" % slot for slot in gone]


def _apns_config_status():
    keys = {}
    for server, slot in _APNS_SLOTS.items():
        p8 = _creds.get(slot)
        m = _creds.meta(slot) if p8 else {}
        keys[server] = {"set": bool(p8), "key_id": m.get("key_id"), "team_id": m.get("team_id"),
                        "key_last4": _last4(m.get("key_id"))}
    # Which key each server would use, and whether Apple has refused THAT key on THAT server — read from the last
    # answer Apple gave for a phone on that server (register 893: an older-style key loaded "for both" can still be
    # a one-server key; only Apple's reply shows it, so the reply decides, not the label)
    covers, refused = {}, {}
    for env in ("production", "sandbox"):
        use = keys[env] if keys[env]["set"] else keys["both"]
        covers[env] = bool(use["set"])
        if use["set"]:
            last = None
            for rec in (push_status() or {}).values():
                if rec.get("env") == env and rec.get("key_id") == use.get("key_id") and (not last or rec.get("at", 0) > last.get("at", 0)):
                    last = rec
            if last and not last.get("ok") and "BadEnvironmentKey" in str(last.get("words")):
                covers[env] = False
                refused[env] = {"key_id": use.get("key_id"), "at": last.get("at")}
    first = keys["both"] if keys["both"]["set"] else (keys["production"] if keys["production"]["set"] else keys["sandbox"])
    # the top-level fields stay as they were (one key) so nothing that reads them changes; "keys" says which server has which
    return {"set": any(k["set"] for k in keys.values()), "key_id": first.get("key_id"), "topic": None,
            "env": "production", "team_id": first.get("team_id"), "key_last4": first.get("key_last4"),
            "keys": keys,
            # can every phone be reached? the live server needs a production or both key, the test server a sandbox or both key
            "covers": covers, "refused": refused}


# Match the official service's contract: cap per device token, answer 429 past it.
_PUSH_MAX_PER_DAY = 500
_push_counts: dict = {}
_push_lock = threading.Lock()


# THE BOX IS NOT AN INSTALLER (4 Sep 2026, register 309). Register 237 locked
# /push to signed-in installers so a stranger could not send to any device
# token. Right instinct, wrong door: HOME ASSISTANT ITSELF posts every alert
# here, with no ProOS login — exactly as it posts to Nabu Casa's relay for the
# official app — and was refused ("Error sending notification to iPad", six
# times in the HA log the day Dave built his first notification in Pro).
# The box is recognised by what only the box knows: the registration it sends
# (webhook id + device token) must match a ProOS phone the box itself
# registered, read from HA's own config-entry store. A stranger has neither.
_PUSH_APP_PREFIX = "au.com.protechsystems.ProOS"


_PRESENCE_EVERY_S = 60          # plumbing: how often a new sign-in's tracker is put back to the Primary Device (1358)
_PUSH_STATUS_PATH = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "push_status.json")
_PUSH_STATUS = {}


def _push_status_load():
    global _PUSH_STATUS
    try:
        with open(_PUSH_STATUS_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        _PUSH_STATUS = d if isinstance(d, dict) else {}
    except Exception:                                            # noqa: BLE001
        _PUSH_STATUS = {}
    return _PUSH_STATUS


def _push_note(reg, ok, words, env=None, key_id=None, receipt=None):
    """PLAN B1 (3 Oct 2026; L-4, L-5). What actually happened to the last alert for each
    ProOS phone — delivered to Apple, or why not — kept per registration. On Dave's box
    every alert for two months died at "no Apple push key loaded in Core" while the
    sweep counted three phones and said confirmed; this is the reading that replaces
    the count."""
    try:
        if not _PUSH_STATUS:
            _push_status_load()
        name = (reg or {}).get("device_name") or "a phone"
        _PUSH_STATUS[name] = {"ok": bool(ok), "words": words, "at": time.time(),
                              "app_id": (reg or {}).get("app_id"),
                              # which Apple server and which key Apple answered (register 893): the evidence for
                              # "does this key work on that server" — Apple's own reply, never assumed
                              "env": env, "key_id": key_id,
                              # register 1354: WHICH sign-in this alert went to (several can share a name)
                              "entry_id": (reg or {}).get("entry_id"),
                              # register 1353: Apple's receipt for the alert it accepted (apns-id; apns-unique-id on
                              # the test server) — what Apple's Push Notifications Console › Delivery Log looks up
                              "receipt": dict(receipt or {})}
        tmp = _PUSH_STATUS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_PUSH_STATUS, fh)
        os.replace(tmp, _PUSH_STATUS_PATH)
    except Exception:                                            # noqa: BLE001
        pass


def _push_signins():
    """REGISTER 1354: every app sign-in, read from the platform (config entries, entity registry, states) and the
    box's own alert record — proos/pushsignins.py. A part that cannot be read is left out, never invented: no
    sensor read means "not heard", never a time."""
    from proos import pushsignins as _psi
    try:
        with open(_HA_STORAGE_ENTRIES) as f:
            entries = (json.load(f).get("data") or {}).get("entries", []) or []
    except Exception:  # noqa: BLE001
        entries = []

    # The stamp read here (last_reported — moved by every report, even unchanged) is read through the platform's own
    # template engine, which reads the live state machine. READ ON DAVE'S BOX 15 Nov: the REST state answer carries a
    # STALE last_reported (12:12 where the live one was 13:42 — the platform caches that answer until a value changes),
    # and Core's live cache keeps last_changed only. One read, only the app sign-ins' own readings.
    _TPL = ("{% set ns = namespace(o=[]) %}{% for e in integration_entities('mobile_app') %}{% set s = states[e] %}"
            "{% set ns.o = ns.o + [[e, config_entry_id(e), (s.state if s else 'unavailable'), "
            "(s.last_reported.isoformat() if s else ''), (s.last_updated.isoformat() if s else '')]] %}{% endfor %}"
            "{{ ns.o | tojson }}")
    try:
        rows = json.loads(_client.render_template(_TPL) or "[]")
    except Exception:  # noqa: BLE001
        rows = []
    ereg = [{"entity_id": r[0], "config_entry_id": r[1]} for r in rows if len(r) == 5]
    _all = {r[0]: {"state": r[2], "last_reported": r[3], "last_updated": r[4]} for r in rows if len(r) == 5}
    _state = _all.get
    return _psi.signins(entries, ereg, _state, push_status())


def _presence_read():
    """REGISTER 1358: what home and away is made of, read from the platform — person records (person/list), the app
    sign-ins (config entries), each sign-in's tracker and the person entities' states (one template read)."""
    persons = ((_ws_call("person/list") or {}).get("storage")) or []
    try:
        with open(_HA_STORAGE_ENTRIES) as f:
            entries = (json.load(f).get("data") or {}).get("entries", []) or []
    except Exception:  # noqa: BLE001
        entries = []
    tpl = ("{% set ns = namespace(t=[], p=[]) %}"
           "{% for e in integration_entities('mobile_app') if e.startswith('device_tracker.') %}"
           "{% set ns.t = ns.t + [[config_entry_id(e), e, states(e)]] %}{% endfor %}"
           "{% for s in states.person %}{% set ns.p = ns.p + [[s.entity_id, s.state, s.attributes.id]] %}{% endfor %}"
           "{{ {'t': ns.t, 'p': ns.p} | tojson }}")
    try:
        got = json.loads(_client.render_template(tpl) or "{}")
    except Exception:  # noqa: BLE001
        got = {}
    trackers = {r[0]: r[1] for r in got.get("t") or [] if len(r) == 3 and r[0]}
    states = {r[1]: r[2] for r in got.get("t") or [] if len(r) == 3}
    for r in got.get("p") or []:
        if len(r) == 3 and r[2]:
            states["person:%s" % r[2]] = r[1]
    return persons, entries, trackers, states


def _presence_write(person, device_trackers):
    """The platform's own person/update — every field it holds passed back unchanged but the trackers."""
    _ws_call("person/update", person_id=person["id"], name=person.get("name"), user_id=person.get("user_id"),
             device_trackers=list(device_trackers), picture=person.get("picture"))
    print("  presence · %s now follows %s" % (person.get("name"), ", ".join(device_trackers)), flush=True)


def _presence_users():
    return _ws_call("config/auth/list") or []


def _presence_create(user_id, name):
    """REGISTER 1360: the platform's own person/create, linked to the login, following nothing until Core puts it on
    the login's Primary Device."""
    _ws_call("person/create", name=name, user_id=user_id, device_trackers=[])
    print("  presence · made a person for the login %s" % name, flush=True)


def push_status():
    """{device_name: {ok, words, at, app_id}} — the last real outcome per ProOS phone."""
    return dict(_PUSH_STATUS or _push_status_load())


def _slug_ha(text):
    """The platform's own slug for a name (notify.mobile_app_<slug>): lower case, every
    run of other characters one underscore, apostrophes dropped."""
    import unicodedata
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    t = re.sub(r"['\u2019]", "", t.lower())
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_")


def _push_registration(body: dict):
    """The HA mobile_app registration this notification belongs to, or None.
    Matches webhook_id AND push_token against a ProOS app's entry in HA's store."""
    try:
        info = body.get("registration_info") or {}
        wh, tok = info.get("webhook_id"), body.get("push_token")
        if not wh or not tok:
            return None
        with open(_HA_STORAGE_ENTRIES) as f:
            store = json.load(f)
        for e in (store.get("data") or {}).get("entries", []) or []:
            if e.get("domain") != "mobile_app":
                continue
            d = e.get("data") or {}
            if d.get("webhook_id") != wh:
                continue
            app_id = d.get("app_id") or ""
            if not app_id.startswith(_PUSH_APP_PREFIX):
                return None
            if ((d.get("app_data") or {}).get("push_token") or "") != tok:
                return None
            return {"app_id": app_id, "device_name": d.get("device_name") or "phone",
                    "webhook_id": wh, "entry_id": e.get("entry_id"),
                    "device_id": d.get("device_id") or "", "created_at": e.get("created_at") or 0}
        return None
    except Exception as e:
        print(f"  push · registration check failed: {e}", flush=True)
        return None


def _alert_recipients():
    """REGISTER 1022 — WHO GETS ALERTS (Dave, 26 Oct: "no wall displays"; "phones and iPads"). The notify services of
    the ProOS iPhone/iPad apps' own registrations — the app each device registered with, read from the platform's own
    store (app_id, the same fact the push relay checks). The wall display and test emulators run the Android app, so
    they are not ProOS-app registrations and receive nothing. None when the store cannot be read (the messenger then
    behaves as before rather than going silent)."""
    try:
        with open(_HA_STORAGE_ENTRIES) as f:
            store = json.load(f)
    except Exception:                                            # noqa: BLE001
        return None
    out = set()
    for e in (store.get("data") or {}).get("entries", []) or []:
        if e.get("domain") != "mobile_app":
            continue
        d = e.get("data") or {}
        if str(d.get("app_id") or "").startswith(_PUSH_APP_PREFIX) and d.get("device_name"):
            out.add("mobile_app_" + _slug_ha(d["device_name"]))
    return out


# ONE PHONE, ONE REGISTRATION (4 Sep 2026, register 313). Every sign-in
# registers the phone with the box afresh, and neither the platform's app
# nor its sign-out ever removes the old one — Dave's iPad had six. The box
# knows a phone by the device id iOS gives the app; once an alert has been
# DELIVERED to a registration, every older registration of the same device
# id is a ghost, and Core removes it — with its own Home Assistant access,
# so the person needs none. Pruned once per phone per Core run.
_push_pruned: set = set()


def _push_prune_ghosts(reg: dict) -> int:
    """Delete older ProOS registrations of the SAME APP that share this phone's device id.
    Returns how many were removed. Never touches the registration just used.
    REGISTER 1354 (15 Nov 2026): the device id is Apple's per-developer id, the SAME for every Protech app on one
    device — so the Pro app and the homeowner app on Dave's iPad deleted each other's sign-in in turn (each
    re-registered as new, then removed the other on its next alert). Only the same app is the same sign-in."""
    dev, keep, app = reg.get("device_id"), reg.get("entry_id"), reg.get("app_id")
    if not dev or not keep or not app or keep in _push_pruned:
        return 0
    _push_pruned.add(keep)
    removed = 0
    try:
        with open(_HA_STORAGE_ENTRIES) as f:
            store = json.load(f)
        for e in (store.get("data") or {}).get("entries", []) or []:
            d = e.get("data") or {}
            if (e.get("domain") != "mobile_app" or e.get("entry_id") == keep
                    or not (d.get("app_id") or "").startswith(_PUSH_APP_PREFIX)
                    or d.get("device_id") != dev
                    or (d.get("app_id") or "") != (app or "")
                    or (e.get("created_at") or 0) >= (reg.get("created_at") or 0)):
                continue
            try:
                _client._req("DELETE", "/api/config/config_entries/entry/%s" % e.get("entry_id"))
                removed += 1
                print(f"  push · ghost registration removed: {d.get('device_name') or 'phone'} "
                      f"({e.get('entry_id')}) — same device as {reg.get('device_name')}", flush=True)
            except Exception as ex:
                print(f"  push · ghost registration {e.get('entry_id')} not removed: {ex}", flush=True)
    except Exception as ex:
        print(f"  push · ghost sweep failed: {ex}", flush=True)
    return removed


def _push_forget(reg: dict) -> bool:
    """A phone signing out asks the box to forget it (register 313)."""
    try:
        _client._req("DELETE", "/api/config/config_entries/entry/%s" % reg.get("entry_id"))
        print(f"  push · {reg.get('device_name')} signed out; its registration is removed", flush=True)
        return True
    except Exception as ex:
        print(f"  push · could not remove {reg.get('device_name')}'s registration: {ex}", flush=True)
        return False


def _push_rate_ok(token: str) -> bool:
    now = time.time()
    with _push_lock:
        n, reset = _push_counts.get(token, (0, now + 86400))
        if now >= reset:
            n, reset = 0, now + 86400
        if n >= _PUSH_MAX_PER_DAY:
            _push_counts[token] = (n, reset)
            return False
        _push_counts[token] = (n + 1, reset)
        return True


# Room-proof runs: one per room, background thread, results held in memory
# (a proof is a live measurement, not history — history goes to the journal).
_proof_runs: dict = {}
_proof_lock = threading.Lock()


_REMOTE_STATE: dict = {}       # (serial, area) -> (at, room state) — two seconds, so a run of D-pad presses reads once


def _remote_feats(eid):
    try:
        return int(((_client.snapshot([eid]).get(eid) or {}).get("attributes") or {}).get("supported_features") or 0)
    except Exception:  # noqa: BLE001
        return 0


def _journal_emit_safe(area, kind, data):
    try:
        if _journal_mod is not None:
            _journal_mod.emit(area, kind, data)
    except Exception:  # noqa: BLE001
        pass


_PAGE_GZ: dict = {}          # register 1296: {path: (sha of the page, compressed bytes)}


def _page_gzip(fp, data):
    """The app page compressed, once per version of the page (a new Core or a page update changes its bytes)."""
    import gzip as _gzip
    import hashlib as _hl
    key = _hl.sha256(data).hexdigest()
    got = _PAGE_GZ.get(fp)
    if got and got[0] == key:
        return got[1]
    z = _gzip.compress(data, compresslevel=6)
    _PAGE_GZ[fp] = (key, z)
    return z


class Handler(BaseHTTPRequestHandler):
    def _send_res(self, res: dict):
        """A store's answer: 400 with its own words when it refused, 200 otherwise (register 1049)."""
        return self._send(400 if (res or {}).get("error") else 200, res or {})

    def _send(self, code: int, payload: dict):
        body = json.dumps(payload)
        # REGISTER 1479 — THE ONE DOOR (Dave, 25 Nov: "needs to be right can't have this leak"). Every JSON answer Core
        # sends leaves here. For anyone but the Developer the platform is never named in it: the product's one rule
        # (platformlog.scrub_text) on every value, identities untouched. The walk is done only when the name is in the
        # answer at all, so an ordinary answer costs one look.
        try:
            from proos import platformlog as _plg_
            if _plg_._PLATFORM_NAME.search(body) and not (getattr(self, "_user", None) or {}).get("is_owner"):
                body = json.dumps(_plg_.for_glass(payload))
        except Exception as _e:                                  # noqa: BLE001
            print("  [words] answer sent unfiltered: %s" % _e, flush=True)
        body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse_stream(self):
        """Server-Sent Events: the live wire behind multi-device sync.
        Sends journal events, incident count changes and presence as they
        happen, with a 15s heartbeat so proxies don't reap the socket."""
        if _journal_mod is None:
            return self._send(503, {"error": "journal unavailable"})
        q = _journal_mod.subscribe()
        # 1475: a live log line is a log line — the same filter as the pages that read the log (platformlog.for_glass)
        from proos import platformlog as _plg_
        _dev_ = bool((getattr(self, "_user", None) or {}).get("is_owner"))
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            hello = {"kind": "hello", "ts": time.time(),
                     "devices": _journal_mod.presence_list()}
            if _healthmon_mod is not None:
                hello["incidents"] = len(_healthmon_mod.incidents())
            self.wfile.write(("data: %s\n\n" % json.dumps(hello)).encode())
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(("data: %s\n\n" % json.dumps(_plg_.for_glass(msg, developer=_dev_))).encode())
                except queue.Empty:
                    self.wfile.write(b": hb\n\n")
                self.wfile.flush()
        except Exception:
            pass          # client went away — normal
        finally:
            _journal_mod.unsubscribe(q)

    def _send_html(self, code: int, html: str):
        body = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        # CORS preflight. Must be a CLEAN response: the CORS headers and NO body. The old
        # _send(204, {}) wrote a 2-byte "{}" body on a 204 — malformed (204 = No Content),
        # which Safari rejects, killing the whole preflight. That blocked every
        # authenticated / POST call to :8770 on Safari (the Pro/Developer login, etc.)
        # while Chrome tolerated it. 200 + explicit CORS headers + Max-Age is what Safari
        # accepts.
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass  # quiet

    def _room(self, parts):
        # parts like ['rooms', '<area>', '<verb>'] — the platform's AREA ID
        # (a name is still resolved at get_controller's door, register 441)
        return unquote(parts[1])

    # ── THE ProOS REMOTE (register 969j) ─────────────────────────────────────────────────────────────────────────────
    # A remote is a screen with its own platform login (made when an installer accepts it). Every hard key is
    # re-decided here from the room's live activity; the page never sends a service call of its own.
    def _remote_who(self, q=None):
        """(remote record, is_installer) for the caller, or (None, False). An installer may open the remote page in a
        browser to see what a remote shows (?as=<serial>, else an All Rooms view)."""
        u = getattr(self, "_user", None)
        if not u or _remotes is None:
            return None, False
        r = _remotes.by_user(u.get("id"))
        inst = bool(users and (u.get("is_admin") or u.get("is_owner") or users.is_tech(u.get("id"))))
        if r:
            return r, inst
        if inst:
            want = ((q or {}).get("as") or [""])[0]
            d = _remotes.summary()["remotes"]
            r = next((x for x in d if x.get("serial") == want), None)
            return (r or {"serial": "installer", "name": "Installer View", "rooms": "all", "home_room": None}), True
        return None, False

    def _remote_areas(self, r):
        try:
            ids = [a.get("area_id") for a in (_client.area_registry() or []) if a.get("area_id")]
            useful = _remotes.useful_rooms(ids, _client.entity_registry() or [], _client.device_registry() or [])
        except Exception:  # noqa: BLE001
            ids, useful = [], []
        ok = _remotes.allowed_rooms(r, useful)
        hr = r.get("home_room")
        if r.get("rooms") == "all" and hr and hr in ids and hr not in ok:
            ok.insert(0, hr)
        if r.get("rooms") != "all" and hr and hr in ids:
            ok = [hr]
        return ok, ids

    def _remote_state(self, r, area, fresh=False):
        key = (r.get("serial"), area)
        hit = _REMOTE_STATE.get(key)
        if hit and not fresh and time.time() - hit[0] < 2.0:
            return hit[1]
        st = _remotes.room_state(area, r, _client, project,
                                 lambda k, e: _remotekeys.plan(k, e, _client.entity_registry() or [],
                                                              _remote_feats(e)),
                                 lambda e, f: _remotekeys.capabilities(e, _client.entity_registry() or [], f))
        # 969p: the Favourites screen is the room's App Shortcuts (the same ones the dashboard tiles launch), and each
        # scene carries the photo the dashboard shows for it (the owner's own, else the curated match to its name).
        try:
            st["shortcuts"] = [{"app": s.get("app"), "name": s.get("name"), "target": s.get("target")}
                               for s in (_shortcuts.room(area) if _shortcuts else []) if s.get("app")]
        except Exception:  # noqa: BLE001
            st["shortcuts"] = []
        try:
            ov = _scenephotos.load() if _scenephotos else {}
            for s in (st.get("scenes") or []) + (st.get("home_scenes") or []):
                rec = ov.get(s["entity"]) or {}
                if rec.get("name"):
                    s["name"] = rec["name"]
                s["photo"] = rec.get("photo") or (_scenephotos.match(s.get("name") or "scene") if _scenephotos else "")
        except Exception:  # noqa: BLE001
            pass
        _REMOTE_STATE[key] = (time.time(), st)
        return st

    def _remote_get(self, parts, q):
        if _remotes is None:
            return self._send(503, {"error": "remote module not loaded"})
        if parts == ["remote", "hello"]:
            return self._send(200, _remotes.hello((q.get("serial") or [""])[0], (q.get("model") or [""])[0],
                                                  (q.get("nonce") or [""])[0], (q.get("app") or [""])[0]))
        if parts == ["remotes"]:
            u = getattr(self, "_user", None)
            if not (users and u and (u.get("is_admin") or u.get("is_owner") or users.is_tech(u.get("id")))):
                return self._send(403, {"error": "installer access required"})
            return self._send(200, _remotes.summary())
        r, inst = self._remote_who(q)
        if not r:
            return self._send(403, {"error": "this sign-in is not a ProOS remote"})
        allowed, all_ids = self._remote_areas(r)
        if parts == ["remote", "me"]:
            names = {a.get("area_id"): a.get("name") for a in (_client.area_registry() or [])}
            pics = {a.get("area_id"): bool(a.get("picture")) for a in (_client.area_registry() or [])}
            rooms = []
            for a in allowed:
                lab = None
                try:
                    s = _client.snapshot(["sensor.proos_activity_%s" % a]).get("sensor.proos_activity_%s" % a) or {}
                    if s.get("state") not in (None, "off", "idle", "standby", "unknown", "unavailable"):
                        lab = (s.get("attributes") or {}).get("label") or s.get("state")
                except Exception:  # noqa: BLE001
                    pass
                rooms.append({"area": a, "name": names.get(a, a), "photo": pics.get(a, False), "now": lab})
            out = {k: v for k, v in r.items() if k not in ("user_id", "shot")}
            out["rooms_list"] = rooms
            out["installer"] = inst
            return self._send(200, out)
        if parts[:2] == ["remote", "room"] and len(parts) == 3:
            area = parts[2]
            if area not in allowed:
                return self._send(403, {"error": "this remote isn't set to that room"})
            try:
                return self._send(200, self._remote_state(r, area, fresh=bool(q.get("fresh"))))
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})
        if parts[:2] == ["remote", "photo"] and len(parts) == 3:
            area = parts[2]
            if area not in all_ids:
                return self._send(404, {"error": "no such room"})
            pic = next((a.get("picture") for a in (_client.area_registry() or []) if a.get("area_id") == area), None)
            if not pic:
                return self._send(404, {"error": "this room has no photo"})
            try:
                # REGISTER 1955 (Dave 12 Dec 17:52 "so slow … no backgrounds"): the remote was sent the whole original (2.7 MB
                # PNGs). It gets the same small copy the apps get (_room_photo, register 969w): ?w= long side, 480 at most.
                _m = re.search(r"/api/image/serve/([0-9a-f]{32})/", pic)
                if _m:
                    try:
                        _w = max(32, min(480, int((q.get("w") or ["480"])[0])))
                    except Exception:  # noqa: BLE001
                        _w = 480
                    ctype, data = _room_photo(_m.group(1), _w)
                else:
                    ctype, data = _platform_get_bytes(pic)
                return self._send_bytes(200, ctype, data, cache="private, max-age=3600")
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})
        if parts == ["remote", "art"]:
            eid = (q.get("e") or [""])[0]
            if not eid.startswith("media_player."):
                return self._send(400, {"error": "a media player is required"})
            pic = ((_client.snapshot([eid]).get(eid) or {}).get("attributes") or {}).get("entity_picture")
            if not pic:
                return self._send(404, {"error": "nothing to show"})
            try:
                if pic.startswith("/"):
                    ctype, data = _platform_get_bytes(pic)
                else:
                    with urllib.request.urlopen(pic, timeout=10) as resp:
                        ctype, data = resp.headers.get("Content-Type") or "image/jpeg", resp.read()
                return self._send_bytes(200, ctype, data, cache="private, max-age=60")
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})
        return self._send(404, {"error": "not found"})

    def _remote_post(self, parts, b):
        if _remotes is None:
            return self._send(503, {"error": "remote module not loaded"})
        if parts == ["remote", "hello"]:
            return self._send(200, _remotes.hello(b.get("serial"), b.get("model"), b.get("nonce"), b.get("app")))
        u = getattr(self, "_user", None)
        if parts == ["remotes"]:
            if not (users and u and (u.get("is_admin") or u.get("is_owner") or users.is_tech(u.get("id")))):
                return self._send(403, {"error": "installer access required"})
            if b.get("accept"):
                try:
                    out = _remotes.accept(b["accept"], _ws_call, _remotes.mint_llat)
                except Exception as e:  # noqa: BLE001
                    return self._send(502, {"error": str(e)})
                _journal_emit_safe("site", "remote_accepted", {"serial": b["accept"], "by": u.get("name")})
                return self._send(200, out)
            if b.get("forget"):
                return self._send(200, _remotes.forget(b["forget"], _ws_call))
            if b.get("serial"):
                _REMOTE_STATE.clear()
                return self._send(200, _remotes.set_settings(b["serial"], b))
            return self._send(400, {"error": "accept, forget or serial required"})
        r, inst = self._remote_who()
        if not r:
            return self._send(403, {"error": "this sign-in is not a ProOS remote"})
        if parts == ["remote", "status"]:
            got = _remotes.status(u.get("id"), b) if not inst or _remotes.by_user(u.get("id")) else None
            return self._send(200, {"ok": bool(got)})
        allowed, _ = self._remote_areas(r)
        area = b.get("area") or ""
        if area not in allowed:
            return self._send(403, {"error": "this remote isn't set to that room"})
        if parts == ["remote", "key"]:
            key = str(b.get("key") or "")
            if key not in _remotes.HARD:
                return self._send(400, {"error": "unknown key"})
            try:
                st = self._remote_state(r, area)
                ctx = {"area": area, "activity": st.get("activity"),
                       "vol_eid": (st.get("watching") or {}).get("vol_entity")
                       or (None if st.get("activity") else (st.get("music") or {}).get("entity")),
                       "music_eid": (st.get("music") or {}).get("entity"),
                       "music_state": (st.get("music") or {}).get("state"),
                       "vol_muted": bool((st.get("watching") or {}).get("muted")) if st.get("watching")
                       else bool((st.get("music") or {}).get("muted")),
                       "map": _remotes.map_for(r, area), "rooms_mode": r.get("rooms") or "home"}
                act = _remotes.resolve(key, bool(b.get("long")), ctx,
                                       lambda k, e: _remotekeys.plan(k, e, _client.entity_registry() or [],
                                                                    _remote_feats(e)))
                return self._send(200, self._remote_do(r, area, act, st))
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})
        if parts == ["remote", "activity"]:
            try:
                st = self._remote_state(r, area)
                return self._send(200, self._remote_do(r, area, {"fire": b.get("key") or ""}, st))
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})
        if parts == ["remote", "control"]:
            try:
                return self._send(200, self._remote_control(area, b))
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})
        if parts == ["remote", "shortcut"]:
            # 969p: a Favourites tile — only a shortcut the installer added to THIS room, launched the way the
            # dashboard's tile launches it (shortcuts.launch: wake, route, send).
            if not _shortcuts:
                return self._send(503, {"error": "shortcuts unavailable"})
            sc = next((x for x in _shortcuts.room(area) if x.get("app") == b.get("app")
                       and (not b.get("target") or x.get("target") == b.get("target"))), None)
            if not sc:
                return self._send(404, {"error": "that app isn't set up in this room"})
            try:
                res = _shortcuts.launch(_client, project, area, sc)
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})
            _REMOTE_STATE.pop((r.get("serial"), area), None)
            return self._send(200, {"did": not res.get("error"), "error": res.get("error")})
        if parts == ["remote", "scene"]:
            # 969p: a Scenes card — a scene in a room this remote may control, or one that belongs to no room.
            eid = str(b.get("entity") or "")
            row = next((e for e in (_client.entity_registry() or []) if e.get("entity_id") == eid), None)
            if not eid.startswith("scene.") or not row:
                return self._send(404, {"error": "no such scene"})
            from proos.membership import area_of
            dev_area = {d.get("id"): d.get("area_id") for d in (_client.device_registry() or [])}
            sa = area_of(row, dev_area)
            if sa and sa not in allowed:
                return self._send(403, {"error": "that scene belongs to a room this remote isn't set to"})
            _client.call_service("scene", "turn_on", eid)
            nm = ((_client.snapshot([eid]).get(eid) or {}).get("attributes") or {}).get("friendly_name") or eid
            return self._send(200, {"did": True, "toast": {"kind": "scene", "label": nm}})
        return self._send(404, {"error": "not found"})

    def _remote_do(self, r, area, act, st):
        """Carry out one resolved action. Screen-only actions (open/nav) are handed straight back."""
        if not act:
            return {"did": None}
        if "open" in act or "nav" in act:
            return act
        out = {"did": True}
        if "call" in act:
            c = dict(act["call"]["data"])
            eid = c.pop("entity_id")
            _client.call_service(act["call"]["domain"], act["call"]["service"], eid, c or None)
            if act.get("hud") == "volume":
                time.sleep(0.25)
                v = _client.snapshot([eid]).get(eid) or {}
                at = v.get("attributes") or {}
                lvl = at.get("volume_level")
                out["hud"] = {"kind": "volume", "entity": eid, "name": at.get("friendly_name") or eid,
                              "level": int(round(float(lvl) * 100)) if isinstance(lvl, (int, float)) else None,
                              "muted": bool(at.get("is_volume_muted"))}
            _REMOTE_STATE.pop((r.get("serial"), area), None)
            return out
        if "fire" in act:
            acts = st.get("activities") or []
            want = act["fire"]
            if want == "off":
                a = next((x for x in acts if x.get("key") in ("tv_off", "off", "room_off")), None)
            else:
                a = next((x for x in acts if x.get("key") == want), None)
            if not a:
                if want == "off":
                    return {"did": None}       # a room with no TV: Power has nothing to switch off (969q)
                return {"did": False, "error": "that activity isn't in this room"}
            full = (project.activities_status(_client, project.load(), area) or {}).get("activities", []) if project else []
            script = next((x.get("entity_id") for x in full if x.get("key") == a.get("key")), None)
            if not script:
                return {"did": False, "error": "that activity isn't stored on the box"}
            steps = None
            try:
                steps = project.room_fire_plan(_client, project.load(), area, script) if project else None
            except Exception:  # noqa: BLE001
                steps = None
            if steps is None:
                steps = get_controller(area).fire_plan(script)
            for s_ in steps or []:
                _client.call_service(s_["domain"], s_["service"], s_["entity_id"])
            _journal_emit_safe(area, "remote_activity", {"activity": a.get("key"), "remote": r.get("serial"),
                                                          "steps": len(steps or [])})
            _REMOTE_STATE.pop((r.get("serial"), area), None)
            return {"did": True, "toast": {"kind": "activity", "label": a.get("label"), "area": st.get("name")}}
        if "scene" in act:
            _client.call_service("scene", "turn_on", act["scene"])
            return {"did": True, "toast": {"kind": "scene", "label": act.get("label") or act["scene"]}}
        if "script" in act:
            _client.call_service("script", "turn_on", act["script"])
            return {"did": True, "toast": {"kind": "scene", "label": act.get("label") or act["script"]}}
        if "activity" in act:
            return self._remote_do(r, area, {"fire": act["activity"]}, st)
        if act.get("do") == "room_all_off":
            res = self._remote_do(r, area, {"fire": "off"}, st) if st.get("activity") else {}
            for l in st.get("lights") or []:
                if l.get("on"):
                    _client.call_service("light", "turn_off", l["entity"])
            m = st.get("music") or {}
            if m.get("state") == "playing":
                _client.call_service("media_player", "media_pause", m["entity"])
            _REMOTE_STATE.pop((r.get("serial"), area), None)
            return {"did": True, "toast": {"kind": "off", "label": "All Off", "area": st.get("name"),
                                           "activity": bool(res.get("did"))}}
        if act.get("do") == "lights_toggle":
            ls = [l for l in st.get("lights") or [] if l.get("available")]
            anyon = any(l.get("on") for l in ls)
            for l in ls:
                _client.call_service("light", "turn_off" if anyon else "turn_on", l["entity"])
            _REMOTE_STATE.pop((r.get("serial"), area), None)
            return {"did": True, "toast": {"kind": "lights", "label": "Lights Off" if anyon else "Lights On"}}
        if act.get("do") == "covers_toggle":
            cs = st.get("covers") or []
            anyopen = any(c.get("state") in ("open", "opening") for c in cs)
            for c in cs:
                _client.call_service("cover", "close_cover" if anyopen else "open_cover", c["entity"])
            _REMOTE_STATE.pop((r.get("serial"), area), None)
            return {"did": True, "toast": {"kind": "shades", "label": "Closing" if anyopen else "Opening"}}
        if act.get("do") == "music_play_pause":
            m = st.get("music") or {}
            if not m.get("entity"):
                return {"did": False}
            _client.call_service("media_player", "media_play_pause", m["entity"])
            _REMOTE_STATE.pop((r.get("serial"), area), None)
            return {"did": True}
        if act.get("do") == "climate_toggle":
            c = st.get("climate") or {}
            if not c.get("entity"):
                return {"did": False}
            _client.call_service("climate", "turn_on" if c.get("mode") == "off" else "turn_off", c["entity"])
            _REMOTE_STATE.pop((r.get("serial"), area), None)
            return {"did": True, "toast": {"kind": "climate", "label": "Climate On" if c.get("mode") == "off" else "Climate Off"}}
        return {"did": None}

    def _remote_control(self, area, b):
        """An on-screen control: only a device in this room, and only the actions its kind has."""
        eid = str(b.get("entity") or "")
        dom = eid.split(".", 1)[0]
        ents = _client.entity_registry() or []
        dev_area = {d.get("id"): d.get("area_id") for d in (_client.device_registry() or [])}
        from proos.membership import area_of
        row = next((e for e in ents if e.get("entity_id") == eid), None)
        if not row or area_of(row, dev_area) != area:
            # the room's committed speaker may live in another room's device list (a Sonos group); allow it by record
            rec = project._resolve_rec(project.load(), area) if project else None
            okset = set()
            for k in ("audio_volume", "video_volume", "speakers", "audio"):
                for x in (rec or {}).get(k) or []:
                    okset.add(x.get("entity") if isinstance(x, dict) else x)
            if eid not in okset:
                return {"did": False, "error": "that device isn't in this room"}
        a, v = str(b.get("action") or ""), b.get("value")
        calls = {
            ("light", "toggle"): ("light", "toggle", None), ("light", "on"): ("light", "turn_on", None),
            ("light", "off"): ("light", "turn_off", None),
            ("cover", "open"): ("cover", "open_cover", None), ("cover", "close"): ("cover", "close_cover", None),
            ("cover", "stop"): ("cover", "stop_cover", None),
            ("media_player", "play_pause"): ("media_player", "media_play_pause", None),
            ("media_player", "next"): ("media_player", "media_next_track", None),
            ("media_player", "prev"): ("media_player", "media_previous_track", None),
            ("scene", "activate"): ("scene", "turn_on", None),
            ("climate", "on"): ("climate", "turn_on", None), ("climate", "off"): ("climate", "turn_off", None),
        }
        if (dom, a) in calls:
            d, s_, data = calls[(dom, a)]
            _client.call_service(d, s_, eid, data)
        elif dom == "light" and a == "brightness":
            _client.call_service("light", "turn_on", eid, {"brightness_pct": max(1, min(100, int(v)))})
        elif dom == "cover" and a == "position":
            _client.call_service("cover", "set_cover_position", eid, {"position": max(0, min(100, int(v)))})
        elif dom == "climate" and a == "temperature":
            _client.call_service("climate", "set_temperature", eid, {"temperature": float(v)})
        elif dom == "climate" and a == "mode":
            _client.call_service("climate", "set_hvac_mode", eid, {"hvac_mode": str(v)})
        elif dom == "climate" and a == "fan":
            _client.call_service("climate", "set_fan_mode", eid, {"fan_mode": str(v)})
        elif dom == "media_player" and a == "volume":
            _client.call_service("media_player", "volume_set", eid, {"volume_level": max(0, min(100, int(v))) / 100.0})
        else:
            return {"did": False, "error": "that isn't something this device does"}
        for k in list(_REMOTE_STATE):
            if k[1] == area:
                _REMOTE_STATE.pop(k, None)
        return {"did": True}

    def _auth(self):
        self._user = None
        if auth is None:
            # fail closed (5 Oct 2026): only the bare health ping answers
            if self.path.split("?")[0].strip("/") == "health":
                return True
            self._send(503, {"error": "ProOS sign-in is unavailable on this box — nothing can be served"})
            return False
        try:
            tok = auth.bearer(self.headers)
            # EventSource cannot set headers — the live stream (and only the
            # live stream) may carry its token as ?token=.
            if not tok and self.path.split("?")[0].strip("/") in ("events/stream", "events"):
                tok = (parse_qs(urlparse(self.path).query).get("token")
                       or [""])[0] or None
            if not tok and self.path.split("?")[0].strip("/").startswith(("remote/photo/", "remote/art")):
                # a picture on the remote's screen is loaded by <img>, which cannot set a header (register 969j)
                tok = (parse_qs(urlparse(self.path).query).get("token") or [""])[0] or None
            self._user = auth.verify(tok) if tok else None
        except Exception:
            self._user = None
        if auth.REQUIRE and self._user is None:
            path = self.path.split("?")[0].strip("/")
            # App tile artwork is public brand imagery loaded by <img>/CSS.
            if path.startswith("apps/art/tile/"):
                return True
            # 969w: a room photo made to fit a screen, by its platform image id — open exactly as the platform's own
            # /api/image/serve/<id>/... is (the platform serves its uploaded images without a sign-in, by an id that
            # cannot be guessed). Loaded by CSS backgrounds, which cannot carry a sign-in.
            if _PHOTO_PATH.match(path) and self.command == "GET":
                return True
            # A2 Phase 1 (reg 267): the app PAGES are public exactly as
            # /local/pro.html is today — the login lives INSIDE the app.
            # Phase 2 (reg 268) adds the bare root: it only ever redirects
            # to the Pro page, serving no data.
            if path in ("", "app/pro", "app/dashboard", "app/remote"):
                return True
            # The box relaying an alert carries no ProOS login (register
            # 309); do_POST verifies the body against HA's own registrations
            # before anything is sent. Only the POST; a GET here is not public.
            if path in ("push", "push/forget") and self.command == "POST":
                return True
            # A remote saying hello carries no login yet (register 969j): it can only ever create a WAITING entry an
            # installer must accept, or collect the sign-in made for the app that holds its own secret.
            if path == "remote/hello":
                return True
            # 970rr: the platform's ProOS sign-in program carries no login — it carries the box's own sign-in key,
            # checked in the handler before anything else. Only the POST.
            if path == "signin/check" and self.command == "POST":
                return True
            # 1330g: the door asking whether Core issued a one-time word carries no login — the word is the check, and
            # the answer is only true/false. Read on the box: without this the door's question met the sign-in gate
            # (401), so the door refused Core itself.
            if path == "door/vouch" and self.command == "GET":
                return True
            if path not in auth.PUBLIC_PATHS:
                self._send(401, {"error": "authentication required"})
                return False
        return True

    def _body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode()) if raw else {}
        except Exception:
            return {}

    # A RECORDING IS NOT JSON (19 Aug 2026, register 240). Voice arrives as
    # raw bytes, and the cap is stated rather than assumed: at the format
    # the platform expects — 16-bit mono at 16 kHz — 2 MB is about a minute
    # of speech. Longer than that is not a question, it is a mistake, and
    # it is refused with the reason and the limit, never truncated silently
    # into half a sentence.
    VOICE_MAX = 2 * 1024 * 1024

    def _raw_body(self, limit=None):
        """(bytes, error_or_None). Reads exactly Content-Length, no more."""
        cap = self.VOICE_MAX if limit is None else limit
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except Exception:                                        # noqa: BLE001
            return b"", "the recording did not say how long it was"
        if length <= 0:
            return b"", "no recording arrived"
        if length > cap:
            return b"", ("that recording is longer than ProOS accepts in one "
                         "go (%d KB of %d KB)" % (length // 1024, cap // 1024))
        return self.rfile.read(length), None

    def _stream_download(self, slug):
        # Proxy the Supervisor backup tar straight to the browser so an installer
        # can keep their own copy. Streamed in chunks -- never buffered in memory.
        if not os.environ.get("SUPERVISOR_TOKEN"):
            return self._send(503, {"error": "Backups are only available on the ProOS box"})
        req = urllib.request.Request(SUPERVISOR + f"/backups/{slug}/download", method="GET")
        req.add_header("Authorization", "Bearer " + os.environ.get("SUPERVISOR_TOKEN", ""))
        try:
            up = urllib.request.urlopen(req, timeout=600)
        except Exception as e:
            return self._send(502, {"error": str(e)})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-tar")
            self.send_header("Content-Disposition", f'attachment; filename="{slug}.tar"')
            self.send_header("Access-Control-Allow-Origin", "*")
            cl = up.headers.get("Content-Length")
            if cl:
                self.send_header("Content-Length", cl)
            self.end_headers()
            while True:
                chunk = up.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            up.close()

    def _send_bytes(self, code: int, ctype: str, data: bytes, cache: str = "no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def _unifi_console(self, parts, method, body=None):
        """REGISTER 1215 — the UniFi suite's one console connection (proos/uniconsole.py). Installer, tech or owner
        only; every answer is masked (no password or key ever leaves the box)."""
        u = getattr(self, "_user", None)
        if not (u and users and users.tier_of(u) in users.PRO_TIERS):
            return self._send(403, {"error": "installer access required"})
        from proos import uniconsole as _uc
        try:
            from proos import platform_entries as _pe
            ph = _pe.host_of("unifi") or _pe.host_of("unifiprotect") or None
        except Exception:                                        # noqa: BLE001
            ph = None
        b = body or {}
        sub = parts[2] if len(parts) > 2 else ""
        if method == "GET" and sub == "":
            qs = parse_qs(urlparse(self.path).query)
            _deep = (qs.get("quick") or ["0"])[0] != "1"
            _st = _uc.status(_creds, ph, deep=_deep)
            try:                                                 # register 1255: the platform's connection, from the card
                from proos import unilink as _ul
                _st["platform"] = {a: _ul.state(_creds, _ws_call, _st.get("apps") if _deep else None, a) for a in _ul.APPS}
            except Exception as _ule:                            # noqa: BLE001
                _st["platform"] = {"network": {"ok": None, "words": "not read: %s" % str(_ule)[:120]}}
            return self._send(200, _st)
        if method == "POST" and sub == "platform":
            # REGISTER 1255/1256 — Set Up / Set Up Again: the platform's connection for one UniFi app from the card's
            # sign-in. The press IS the consent to replace a broken one (its devices are removed and come back with it).
            _app = b.get("app") if b.get("app") in ("network", "protect") else "network"
            return self._send(200, _unifi_link(replace=bool(b.get("replace")), app=_app))
        if method == "POST" and sub == "signin":
            return self._send(200, _uc.signin(_creds, b.get("host"), b.get("username"), b.get("password"), ph))
        if method == "POST" and sub == "key":
            return self._send(200, _uc.create_key(_creds, ph))
        if method == "POST" and sub == "access":
            return self._send(200, _uc.set_access(_creds, b.get("token")))
        if method == "POST" and sub == "forget":
            return self._send(200, _uc.forget(_creds))
        sub2 = parts[3] if len(parts) > 3 else ""
        if method == "GET" and sub == "ports" and not sub2:
            # REGISTER 1219 — the port map: the controller's own tables through ProOS's local user, joined to the
            # platform's own port controls (unifinet.port_map). Read only; nothing is switched here.
            sw, why, why2 = _port_map_now()
            if sw is None:
                return self._send(200, {"ok": False, "why": why, "switches": []})
            return self._send(200, {"ok": True, "switches": sw, "clients_read": why2 is None, "why_clients": why2})
        if method == "POST" and sub == "ports" and sub2 == "controls":
            # REGISTER 1221 — switch ON the platform's own Port N and PoE controls (they ship disabled by the
            # integration). Dave, 5 Nov: "1.yes". The platform's own registry write (live_ha.enable_entity); only the
            # unifi integration's port- and poe- switches; Power-Cycle buttons ship enabled and are left alone.
            try:
                done, failed = _enable_port_controls()           # register 1255: one writer
            except Exception as e:                               # noqa: BLE001
                return self._send(200, {"ok": False, "why": "the platform's entity list could not be read: %s" % str(e)[:120]})
            return self._send(200, {"ok": not failed, "enabled": len(done), "failed": failed,
                                    "note": "the platform reloads its UniFi integration to bring them online (about 30 seconds)"})
        if method == "GET" and sub == "alarms":
            # REGISTER 1230 — Protect → Alarm Manager: the console's own alarm list through ProOS's local user, passed
            # through protectalarms' NAMED-FIELD view (actions hold web addresses; bootstrap holds the access key and the
            # users — none leave Core). Read only.
            from proos import protectalarms as _pa
            au, why = _uc.get_json(_creds, ph, "/proxy/protect/api/automations")
            if au is None:
                return self._send(200, {"ok": False, "why": why})
            bs, _wb = _uc.get_json(_creds, ph, "/proxy/protect/api/bootstrap")
            _A, _B = (au if isinstance(au, list) else []), (bs if isinstance(bs, dict) else None)
            al = _pa.alarms_view(_A, _B)
            return self._send(200, {"ok": True, "alarms": al, "names_read": bs is not None,
                                    "on": sum(1 for x in al if x["on"]), "total": len(al),
                                    "unnamed_id_lengths": _pa.unnamed_shapes(_A, _B)})
        if method == "GET" and sub == "cameras" and not sub2:
            # REGISTER 1233 — Protect → Cameras: each camera from the official interface, joined to the PLATFORM's own
            # UniFi Protect controls (protectcams: "<MAC>_<key>"), with their state now. Read only.
            from proos import protectcams as _pc
            from proos import unifi as _u
            try:
                cams = _u.ProtectClient(_creds).cameras()
            except Exception as ex:                              # noqa: BLE001
                return self._send(200, {"ok": False, "why": "Protect's key did not answer: %s" % str(ex)[:120]})
            try:
                ents = [e for e in (_client.entity_registry() or []) if e.get("platform") == "unifiprotect"]
                sts = [s for s in (_client.all_states() or []) if str(s.get("entity_id", "")).split(".")[0] in ("switch", "select", "number")]
            except Exception:                                    # noqa: BLE001
                ents, sts = [], []
            return self._send(200, {"ok": True, "cameras": _pc.cameras_view(cams if isinstance(cams, list) else [], ents, sts)})
        if method == "GET" and sub == "devices" and not sub2:
            # REGISTER 1234 — Protect → Lights & Chimes / Sensors: each device from the official interface, joined to the
            # platform's own controls and readings by MAC (protectcams). Read only.
            from proos import protectcams as _pc
            from proos import unifi as _u
            kind = (parse_qs(urlparse(self.path).query).get("kind") or [""])[0]
            if kind not in ("lights", "sensors", "chimes"):
                return self._send(400, {"error": "kind is lights, sensors or chimes"})
            try:
                devs = _u.ProtectClient(_creds).collection(kind)
            except Exception as ex:                              # noqa: BLE001
                return self._send(200, {"ok": False, "why": "Protect's key did not answer: %s" % str(ex)[:120]})
            try:
                ents = [e for e in (_client.entity_registry() or []) if e.get("platform") == "unifiprotect"]
                sts = [x for x in (_client.all_states() or []) if str(x.get("entity_id", "")).split(".")[0]
                       in ("switch", "select", "number", "light", "button", "sensor", "binary_sensor")]
            except Exception:                                    # noqa: BLE001
                ents, sts = [], []
            return self._send(200, {"ok": True, "kind": kind, "devices": _pc.devices_view(devs if isinstance(devs, list) else [], ents, sts)})
        if method == "GET" and sub == "viewports" and not sub2:
            # REGISTER 1235 — Protect → Viewports: the official interface's viewports and Live View layouts. Read only.
            from proos import unifi as _u
            pc_ = _u.ProtectClient(_creds)
            try:
                vw, lv = pc_.collection("viewers"), pc_.collection("liveviews")
            except Exception as ex:                              # noqa: BLE001
                return self._send(200, {"ok": False, "why": "Protect's key did not answer: %s" % str(ex)[:120]})
            lv = lv if isinstance(lv, list) else []
            names = {str(x.get("id")): x.get("name") for x in lv if isinstance(x, dict)}
            return self._send(200, {"ok": True,
                "viewports": [{"name": v.get("name") or "Viewport", "online": str(v.get("state") or "").upper() == "CONNECTED",
                               "layout": names.get(str(v.get("liveview") or ""))} for v in (vw if isinstance(vw, list) else []) if isinstance(v, dict)],
                "layouts": [{"name": x.get("name") or "Live View", "default": bool(x.get("isDefault")),
                             "slots": len(x.get("slots") or [])} for x in lv if isinstance(x, dict)]})
        if method == "GET" and sub == "recordings" and not sub2:
            # REGISTER 1235 — Protect → Recordings: the recorder's own storage, from the PLATFORM's recorder sensors joined
            # by the NVR's MAC (protectcams.readings_for). Read only.
            from proos import protectcams as _pc
            from proos import unifi as _u
            try:
                nv = _u.ProtectClient(_creds).collection("nvrs")
            except Exception as ex:                              # noqa: BLE001
                return self._send(200, {"ok": False, "why": "Protect's key did not answer: %s" % str(ex)[:120]})
            nv = nv if isinstance(nv, list) else ([nv] if isinstance(nv, dict) else [])
            try:
                ents = [e for e in (_client.entity_registry() or []) if e.get("platform") == "unifiprotect"]
                sts = [x for x in (_client.all_states() or []) if str(x.get("entity_id", "")).split(".")[0] in ("sensor", "binary_sensor")]
            except Exception:                                    # noqa: BLE001
                ents, sts = [], []
            return self._send(200, {"ok": True, "recorders": [{"name": n.get("name") or "Recorder", "model": n.get("modelKey") or n.get("type"),
                                                                 "readings": _pc.readings_for(n.get("mac"), ents, sts)} for n in nv if isinstance(n, dict)]})
        if method == "GET" and sub == "clip" and not sub2:
            # REGISTER 1235 — one detection's video clip from the console, through ProOS's own user: the event is read for
            # its camera and times, padded 2 s either side, at most 60 s. Only a video answer counts.
            from proos import protectevents as _pev
            eid = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
            if not _pev.safe_id(eid):
                return self._send(400, {"error": "id required"})
            ev, why = _uc.get_json(_creds, ph, "/proxy/protect/api/events/" + eid)
            if not isinstance(ev, dict) or not ev.get("camera") or not _pev.safe_id(ev.get("camera")):
                return self._send(404, {"ok": False, "why": why or "that detection has no camera"})
            t0 = int(ev.get("start") or 0) - 2000
            t1 = min(int(ev.get("end") or ev.get("start") or 0) + 2000, t0 + 60000)
            vid, ct, why2 = _uc.get_media(_creds, ph, "/proxy/protect/api/video/export?camera=%s&channel=0&start=%d&end=%d"
                                          % (ev["camera"], t0, t1), "video/")
            if vid is None:
                return self._send(404, {"ok": False, "why": why2})
            return self._send_bytes(200, ct, vid, cache="private, max-age=3600")
        if method == "POST" and sub == "cameras" and sub2 == "set":
            # REGISTER 1233 — change ONE of the platform's own camera controls (Pro asks first), then read the platform's
            # state back: "confirmed" only when it shows the new value.
            import time as _t
            from proos import protectcams as _pc
            eid, val = str(b.get("entity_id") or ""), b.get("value")
            try:
                ent = next((x for x in (_client.entity_registry() or []) if x.get("entity_id") == eid), None)
                st = next((s for s in (_client.all_states() or []) if s.get("entity_id") == eid), None)
            except Exception:                                    # noqa: BLE001
                ent, st = None, None
            dom, svc, data = _pc.plan(ent, st, val)
            if dom is None:
                return self._send(200, {"ok": False, "why": data})
            before = (st or {}).get("state")
            try:
                _client.call_service(dom, svc, eid, data or None)
            except Exception as ex:                              # noqa: BLE001
                return self._send(200, {"ok": False, "why": "the platform refused: %s" % str(ex)[:160]})
            for _ in range(8):
                _t.sleep(1)
                try:
                    st2 = next((s for s in (_client.all_states() or []) if s.get("entity_id") == eid), None)
                except Exception:                                # noqa: BLE001
                    st2 = None
                # a button (1234) has no setting: it is confirmed when the platform records a new press time
                if (dom == "button" and (st2 or {}).get("state") not in (None, before, "unavailable", "unknown")) \
                        or (dom != "button" and _pc.landed(dom, st2, val)):
                    return self._send(200, {"ok": True, "confirmed": True, "state": (st2 or {}).get("state")})
            return self._send(200, {"ok": True, "confirmed": False,
                                    "said": "the platform took the change but did not show it within 8 seconds"})
        if method == "GET" and sub == "detections" and sub2 == "thumb":
            # REGISTER 1232 — one detection's picture, through ProOS's own console user. The id must look like an id.
            from proos import protectevents as _pev
            eid = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
            if not _pev.safe_id(eid):
                return self._send(400, {"error": "id required"})
            img, ct, why = _uc.get_image(_creds, ph, "/proxy/protect/api/events/" + eid + "/thumbnail")
            if img is None:
                return self._send(404, {"ok": False, "why": why})
            return self._send_bytes(200, ct, img, cache="private, max-age=3600")
        if method == "GET" and sub == "detections" and not sub2:
            # REGISTER 1232 — Protect → Detections: the console's own event list for the last N hours (default 24,
            # at most 72), through ProOS's own console user, as protectevents' NAMED-FIELD view. Read only.
            import time as _t
            from proos import protectevents as _pev
            qs = parse_qs(urlparse(self.path).query)
            try:
                hours = max(1, min(72, int((qs.get("hours") or ["24"])[0])))
            except ValueError:
                hours = 24
            only = (qs.get("only") or [""])[0] or None
            now = int(_t.time() * 1000)
            t0 = now - hours * 3600000
            ev, why = _uc.get_json(_creds, ph, _pev.console_query(t0, now))
            if ev is None:
                return self._send(200, {"ok": False, "why": why})
            bs, _wb = _uc.get_json(_creds, ph, "/proxy/protect/api/bootstrap")
            B = bs if isinstance(bs, dict) else None
            allv = _pev.events_view(ev if isinstance(ev, list) else [], B)
            if only in _pev.FILTERS:
                # 1232c: a filter asks the console for its own types, so it reaches past a flood of motion
                ev2, why2 = _uc.get_json(_creds, ph, _pev.console_query(t0, now, only))
                view = _pev.events_view(ev2 if isinstance(ev2, list) else [], B, only=only) if ev2 is not None else []
                hit = isinstance(ev2, list) and len(ev2) >= 300
            else:
                view, hit = allv, isinstance(ev, list) and len(ev) >= 300
            return self._send(200, {"ok": True, "hours": hours, "detections": view[:200], "counts": _pev.counts(allv),
                                    "total": len(allv), "read_limit_hit": hit, "only": only if only in _pev.FILTERS else None,
                                    "only_total": len(view) if only in _pev.FILTERS else None,
                                    # box check only: WHERE an unnamed event keeps its ids (field paths, never values)
                                    "unnamed_paths": sorted({p for e in (ev if isinstance(ev, list) else [])
                                                             for x in _pev.events_view([e], B) if x["device"] == "Unnamed device"
                                                             for p in _pev.id_paths(e)})[:30]})
        if method == "GET" and sub == "network":
            # REGISTER 1225 — Network → Devices, Clients, Wi-Fi: the controller's own tables through ProOS's local user,
            # passed through unifinet's NAMED-FIELD views (the Wi-Fi records hold the passwords; none leave Core). Read only.
            from proos import unifinet as _un
            base = "/proxy/network/api/s/default/"
            devs, why = _uc.get_json(_creds, ph, base + "stat/device")
            if devs is None:
                return self._send(200, {"ok": False, "why": why})
            cls, why2 = _uc.get_json(_creds, ph, base + "stat/sta")
            wl, why3 = _uc.get_json(_creds, ph, base + "rest/wlanconf")
            hl, _w4 = _uc.get_json(_creds, ph, base + "stat/health")
            D = (devs or {}).get("data") or []
            C = ((cls or {}).get("data") or []) if cls is not None else None
            try:
                ents = [e for e in (_client.entity_registry() or []) if e.get("platform") == "unifi"]
            except Exception:                                    # noqa: BLE001
                ents = []
            # which Wi-Fi network the screen asking is on (best effort, by its address) — so Pro can warn before it
            # turns off the network it is itself using
            me = (getattr(self, "client_address", None) or [""])[0]
            mine = next((c.get("essid") for c in (C or []) if c.get("ip") == me and not c.get("is_wired")), None)
            wan = next((x for x in ((hl or {}).get("data") or []) if x.get("subsystem") == "wan"), {}) if hl else {}
            return self._send(200, {"ok": True, "devices": _un.devices_view(D),
                                    "clients": _un.clients_view(C, D) if C is not None else None, "why_clients": why2,
                                    "wifi": _un.wifi_view(((wl or {}).get("data") or []), C or [], ents) if wl is not None else None,
                                    "why_wifi": why3, "you_are_on": mine,
                                    "internet": {"status": wan.get("status"), "isp": wan.get("isp_name"),
                                                 "latency_ms": wan.get("latency")} if wan else None})
        if method == "POST" and sub == "network" and sub2 == "wifi":
            # REGISTER 1227 — turn one Wi-Fi network on or off through the PLATFORM's own Wi-Fi switch (wlan-<id>), then
            # read the network back from the controller. Dave, 6 Nov: "Yup go" (on/off and guest networks, each asked
            # first in Pro). "Confirmed" only when the controller reports the network in the new state.
            import time as _t
            from proos import unifinet as _un
            wid, on = str(b.get("id") or ""), bool(b.get("on"))
            # 1228: the network is found by its record id, then joined to the platform's switch by the SAME exact-id
            # join the page was drawn from (unifinet.wlan_control_for) — never by name
            wl0, why0 = _uc.get_json(_creds, ph, "/proxy/network/api/s/default/rest/wlanconf")
            if wl0 is None:
                return self._send(200, {"ok": False, "why": why0})
            rec = next((x for x in ((wl0 or {}).get("data") or []) if str(x.get("_id")) == wid), None) if wid else None
            try:
                ctl = _un.wlan_controls(_client.entity_registry() or [])
            except Exception:                                    # noqa: BLE001
                ctl = {}
            c0, _f = _un.wlan_control_for(rec, ctl)
            if c0 and sum(1 for x in ((wl0 or {}).get("data") or []) if _un.wlan_control_for(x, ctl)[0] == c0) > 1:
                c0 = None                                    # one switch claimed by two networks is nobody's
            e = None
            if c0:
                e = {"entity_id": c0["entity_id"], "disabled_by": None if c0["enabled"] else "platform"}
            if not wid or rec is None or e is None:
                return self._send(200, {"ok": False, "why": "the platform offers no switch for that Wi-Fi network"})
            if e.get("disabled_by"):
                return self._send(200, {"ok": False, "why": "the platform's switch for that Wi-Fi network is switched off"})
            try:
                _client.call_service("switch", "turn_on" if on else "turn_off", e["entity_id"])
            except Exception as ex:                              # noqa: BLE001
                return self._send(200, {"ok": False, "why": "the platform refused: %s" % str(ex)[:160]})
            for _ in range(8):
                _t.sleep(2)
                wl2, _w = _uc.get_json(_creds, ph, "/proxy/network/api/s/default/rest/wlanconf")
                row = next((x for x in ((wl2 or {}).get("data") or []) if str(x.get("_id")) == wid), None)
                if row is not None and bool(row.get("enabled")) == on:
                    return self._send(200, {"ok": True, "confirmed": True, "name": row.get("name"), "on": on})
            return self._send(200, {"ok": True, "confirmed": False,
                                    "said": "the platform took the command but the controller did not report the change within 16 seconds"})
        if method == "GET" and sub == "netsec" and not sub2:
            # REGISTER 1237 — Network → Networks · Internet · Guests · Firewall & Rules · Power · Events: the controller's own
            # tables through ProOS's local user, through networkviews' NAMED-FIELD views (VPN keys, pre-shared keys, RADIUS
            # and portal secrets never leave Core). Read only — Events is the console's own search (a POST that changes
            # nothing; its own log search answers only to that).
            import time as _t
            from proos import networkviews as _nv
            sec = (parse_qs(urlparse(self.path).query).get("section") or [""])[0]
            B, V = "/proxy/network/api/s/default/", "/proxy/network/v2/api/site/default/"
            D = lambda j: (j or {}).get("data") if isinstance(j, dict) else j          # noqa: E731
            if sec == "networks":
                nc, why = _uc.get_json(_creds, ph, B + "rest/networkconf")
                return self._send(200, {"ok": nc is not None, "why": why, "networks": _nv.networks_view(D(nc)) if nc is not None else []})
            if sec == "internet":
                hl, why = _uc.get_json(_creds, ph, B + "stat/health")
                nc, _w = _uc.get_json(_creds, ph, B + "rest/networkconf")
                return self._send(200, {"ok": hl is not None, "why": why, "internet": _nv.internet_view(D(hl), D(nc)) if hl is not None else None})
            if sec == "guests":
                gs, why = _uc.get_json(_creds, ph, B + "stat/guest")
                ga, _w1 = _uc.get_json(_creds, ph, B + "get/setting/guest_access")
                wl, _w2 = _uc.get_json(_creds, ph, B + "rest/wlanconf")
                return self._send(200, {"ok": gs is not None, "why": why, "guests": _nv.guests_view(D(gs), D(ga), D(wl)) if gs is not None else None})
            if sec == "firewall":
                fp, why = _uc.get_json(_creds, ph, V + "firewall-policies")
                fz, _w1 = _uc.get_json(_creds, ph, V + "firewall/zone")
                pf, _w2 = _uc.get_json(_creds, ph, B + "rest/portforward")
                tr, _w3 = _uc.get_json(_creds, ph, V + "trafficrules")
                return self._send(200, {"ok": fp is not None, "why": why,
                                        "firewall": _nv.firewall_view(D(fp), D(fz), D(pf), D(tr)) if fp is not None else None})
            if sec == "power":
                dv, why = _uc.get_json(_creds, ph, B + "stat/device")
                return self._send(200, {"ok": dv is not None, "why": why, "power": _nv.power_view(D(dv)) if dv is not None else []})
            if sec == "events":
                now = int(_t.time() * 1000)
                ev, why = _uc.send_json(_creds, ph, "POST", V + "system-log/all",
                                        {"timestampFrom": now - 86400000, "timestampTo": now, "pageSize": 100, "pageNumber": 0})
                rows = (ev or {}).get("data") if isinstance(ev, dict) else ev
                R = rows if isinstance(rows, list) else []
                return self._send(200, {"ok": ev is not None, "why": why, "events": _nv.events_view(R), "shape": _nv.event_fields(R)})
            return self._send(400, {"error": "section is networks, internet, guests, firewall, power or events"})
        if method == "GET" and sub == "connect" and not sub2:
            # REGISTER 1239 — Connect: each display (the Connect app's own list with its live state), as networkviews'
            # named-field view. Read only.
            from proos import networkviews as _nv
            cd, why = _uc.get_json(_creds, ph, "/proxy/connect/api/v2/devices?shadow=true")
            rows = cd.get("data") if isinstance(cd, dict) and "data" in cd else cd
            return self._send(200, {"ok": cd is not None, "why": why,
                                    "displays": _nv.connect_view(rows if isinstance(rows, list) else []) if cd is not None else []})
        if method == "GET" and sub == "access" and not sub2:
            # REGISTER 1241 — Access: doors, people, visitors, the log and emergency mode through the OFFICIAL Access API,
            # as accessviews' named-field views (PINs, cards, faces never leave Core). Read only. Built before Access is on
            # Dave's console — "Access did not answer" is said as such.
            import time as _t
            from proos import accessviews as _av
            sec = (parse_qs(urlparse(self.path).query).get("section") or [""])[0]
            if sec == "doors":
                d, why = _uc.access_call(_creds, ph, "GET", "/api/v1/developer/doors")
                e, _w = _uc.access_call(_creds, ph, "GET", "/api/v1/developer/doors/settings/emergency")
                return self._send(200, {"ok": d is not None, "why": why, "doors": _av.doors_view(d) if d is not None else [],
                                        "emergency": _av.emergency_view(e) if e is not None else None})
            if sec == "people":
                d, why = _uc.access_call(_creds, ph, "GET", "/api/v1/developer/users")
                return self._send(200, {"ok": d is not None, "why": why, "people": _av.people_view(d) if d is not None else []})
            if sec == "visitors":
                d, why = _uc.access_call(_creds, ph, "GET", "/api/v1/developer/visitors")
                return self._send(200, {"ok": d is not None, "why": why, "visitors": _av.visitors_view(d) if d is not None else []})
            if sec == "activity":
                now = int(_t.time())
                d, why = _uc.access_call(_creds, ph, "POST", "/api/v1/developer/system/logs",
                                         {"topic": "all", "since": now - 86400, "until": now, "page_size": 100})
                return self._send(200, {"ok": d is not None, "why": why, "activity": _av.activity_view(d) if d is not None else []})
            return self._send(400, {"error": "section is doors, people, visitors or activity"})
        if method == "GET" and sub == "probe" and not sub2:
            # REGISTER 1238 — MEASURE before building (Dave, 6 Nov: "connect is already there so finish all the build").
            # A fixed list of an app's own read addresses on the console, through ProOS's local user; the answer is each
            # address's status and the SHAPE of what came back (how many records, their FIELD NAMES) — never a value.
            app = (parse_qs(urlparse(self.path).query).get("app") or [""])[0]
            paths = _uc.PROBE_PATHS.get(app)
            if not paths:
                return self._send(400, {"error": "app is connect"})
            out = []
            for pth in paths:
                j, why = _uc.get_json(_creds, ph, pth)
                n, fields, inner = _uc.shape_of(j)
                out.append({"path": pth, "ok": j is not None, "why": why, "count": n, "fields": fields, "inner": inner})
            return self._send(200, {"ok": True, "app": app, "probe": out})
        if method == "GET" and sub == "ports" and sub2 == "where":
            # REGISTER 1223 — which switch port a device (by MAC) is on: live, the controller's history, or where ProOS
            # last saw it — the same locate Assist uses (1222). Read only. Protect's Live View links an offline camera
            # to its port with it.
            from proos import unifinet as _un
            qs = parse_qs(urlparse(self.path).query)
            mac = (qs.get("mac") or [""])[0].strip().lower()
            if not mac:
                return self._send(400, {"error": "mac required"})
            sw, why, _w2 = _port_map_now()
            if sw is None:
                return self._send(200, {"ok": False, "why": why})
            s, p, how = _un.locate(sw, mac)
            if not p:
                s, p, how = _un.locate(sw, mac, history=_client_history())
            if not p:
                return self._send(200, {"ok": True, "found": False})
            return self._send(200, {"ok": True, "found": True, "source": how["source"], "seen": how.get("seen"),
                                    "switch": s.get("name"), "switch_mac": s.get("mac"), "port": p.get("idx"),
                                    "port_switched_on": p.get("enabled"), "link": p.get("link"), "lock": p.get("lock"),
                                    "poe_watts": (p.get("poe") or {}).get("watts")})
        if method == "POST" and sub == "ports" and sub2 == "act":
            return self._send(200, _port_act(b.get("mac"), b.get("idx"), str(b.get("action") or "")))
        if sub == "wifiqr" and method in ("GET", "POST"):
            # REGISTER 1242 — share a Wi-Fi network by its QR code: the PLATFORM's own QR image for that network ("qr_code-
            # <id>", disabled as the platform ships it), found by the same exact-id join as its on/off switch (1228). GET
            # sends the picture (Pro asks first: anyone who scans it joins); POST sub2 "enable" switches the platform's QR
            # image on (Pro asks first). The password itself is never sent as text.
            from proos import unifinet as _un
            wid = str((parse_qs(urlparse(self.path).query).get("id") or [""])[0] or b.get("id") or "")
            wl, why = _uc.get_json(_creds, ph, "/proxy/network/api/s/default/rest/wlanconf")
            rec = next((x for x in ((wl or {}).get("data") or []) if str(x.get("_id")) == wid), None) if wid else None
            try:
                ents = [e for e in (_client.entity_registry() or []) if e.get("platform") == "unifi"]
            except Exception:                                    # noqa: BLE001
                ents = []
            qr, _f = _un.wlan_control_for(rec, _un.wlan_controls(ents, "qr_code-"))
            if rec is None or not qr:
                return self._send(200, {"ok": False, "why": why or "the platform offers no QR code for that network"})
            if method == "POST" and sub2 == "enable":
                if qr["enabled"]:
                    return self._send(200, {"ok": True, "already": True})
                try:
                    _client.enable_entity(qr["entity_id"])
                except Exception as ex:                          # noqa: BLE001
                    return self._send(200, {"ok": False, "why": str(ex)[:160]})
                return self._send(200, {"ok": True, "note": "the platform reloads its UniFi integration to bring it online (about 30 seconds)"})
            if method == "GET" and not sub2:
                if not qr["enabled"]:
                    return self._send(200, {"ok": False, "disabled": True, "why": "the platform has this network's QR code switched off"})
                try:
                    img, ct = _client.get_image("/api/image_proxy/" + qr["entity_id"])
                except Exception as ex:                          # noqa: BLE001
                    return self._send(200, {"ok": False, "why": "the platform's QR image did not answer: %s" % str(ex)[:120]})
                return self._send_bytes(200, ct, img, cache="no-store")
            return self._send(404, {"error": "unknown wifiqr route"})
        if method == "POST" and sub == "connect" and sub2 == "act":
            # REGISTER 1240 — one action on one Connect display (Pro asks first). The display must be on the console now
            # and say it supports the action; ProOS offers only CONNECT_ACTIONS. NOT MEASURED before the build: the address
            # the Connect app sends actions to — the console's answer decides: refused → "not done" with its reason. Then
            # the display's own state is read back; "confirmed" only when it shows the change (a press has nothing to read).
            import time as _t
            from proos import networkviews as _nv
            did, act, val = str(b.get("id") or ""), str(b.get("action") or ""), b.get("value")
            lst, why = _uc.get_json(_creds, ph, "/proxy/connect/api/v2/devices?shadow=true")
            rows = lst.get("data") if isinstance(lst, dict) and "data" in lst else lst
            dev = next((x for x in (rows if isinstance(rows, list) else []) if isinstance(x, dict) and str(x.get("id")) == did), None)
            body, check, why2 = _nv.connect_plan(dev, act, val)
            if body is None:
                return self._send(200, {"ok": False, "why": why2 or why})
            _r, why3 = _uc.send_json(_creds, ph, "PATCH", "/proxy/connect/api/v2/devices/%s/status" % did, body)
            if why3:
                return self._send(200, {"ok": False, "why": why3})
            if not check:
                return self._send(200, {"ok": True, "confirmed": False, "said": "sent — a press has nothing to read back"})
            for _ in range(8):
                _t.sleep(1.5)
                l2, _w = _uc.get_json(_creds, ph, "/proxy/connect/api/v2/devices?shadow=true")
                r2 = l2.get("data") if isinstance(l2, dict) and "data" in l2 else l2
                d2 = next((x for x in (r2 if isinstance(r2, list) else []) if isinstance(x, dict) and str(x.get("id")) == did), None)
                if _nv.connect_landed(d2, check):
                    return self._send(200, {"ok": True, "confirmed": True})
            return self._send(200, {"ok": True, "confirmed": False,
                                    "said": "the console took it but the display did not show it within 12 seconds"})
        if method == "POST" and sub == "access" and sub2 == "act":
            # REGISTER 1241 — one Access change (Pro asks first): unlock a door, a door's lock rule (keep unlocked / keep
            # locked / back to schedule), or emergency lockdown / evacuation. Then the Access API is read back; an unlock
            # relocks by itself, so it is "sent", never "confirmed open".
            import re as _re
            import time as _t
            from proos import accessviews as _av
            act, did = str(b.get("action") or ""), str(b.get("id") or "")
            if act in ("unlock", "lock_rule") and not _re.match(r"^[0-9A-Za-z_-]{6,64}$", did):
                return self._send(200, {"ok": False, "why": "that is not a door"})
            if act == "unlock":
                _d, why = _uc.access_call(_creds, ph, "PUT", "/api/v1/developer/doors/%s/unlock" % did, {})
                return self._send(200, {"ok": why is None, "why": why, "confirmed": False,
                                        "said": "unlock sent — the door locks again on its own"} if why is None else {"ok": False, "why": why})
            if act == "lock_rule":
                rule = str(b.get("rule") or "")
                if rule not in _av.LOCK_RULES:
                    return self._send(200, {"ok": False, "why": "not a lock rule ProOS offers"})
                _d, why = _uc.access_call(_creds, ph, "PUT", "/api/v1/developer/doors/%s/lock_rule" % did, {"type": rule})
                if why:
                    return self._send(200, {"ok": False, "why": why})
                for _ in range(5):
                    _t.sleep(1.5)
                    r2, _w = _uc.access_call(_creds, ph, "GET", "/api/v1/developer/doors/%s/lock_rule" % did)
                    if isinstance(r2, dict) and (str(r2.get("type") or "") == rule or (rule == "reset" and not r2.get("type"))):
                        return self._send(200, {"ok": True, "confirmed": True})
                return self._send(200, {"ok": True, "confirmed": False, "said": "Access took it but did not show the new rule"})
            if act == "emergency":
                want = {"lockdown": bool(b.get("lockdown")), "evacuation": bool(b.get("evacuation"))}
                if want["lockdown"] and want["evacuation"]:
                    return self._send(200, {"ok": False, "why": "lockdown and evacuation cannot both be on"})
                _d, why = _uc.access_call(_creds, ph, "PUT", "/api/v1/developer/doors/settings/emergency", want)
                if why:
                    return self._send(200, {"ok": False, "why": why})
                for _ in range(5):
                    _t.sleep(1.5)
                    e2, _w = _uc.access_call(_creds, ph, "GET", "/api/v1/developer/doors/settings/emergency")
                    if e2 is not None and _av.emergency_view(e2) == want:
                        return self._send(200, {"ok": True, "confirmed": True})
                return self._send(200, {"ok": True, "confirmed": False, "said": "Access took it but did not show it"})
            return self._send(200, {"ok": False, "why": "not an Access change ProOS makes"})
        if method == "POST" and sub == "alarms" and sub2 == "set":
            # REGISTER 1231 — turn one Alarm Manager alarm on or off (Dave, 6 Nov: "yes all of it please"; Pro asks
            # first). The alarm must be in the console's own list right now; the change is ONLY its "enable"; then the
            # list is read back and "confirmed" only when the console reports the alarm in the new state.
            import time as _t
            aid, on = str(b.get("id") or ""), bool(b.get("on"))
            au, why = _uc.get_json(_creds, ph, "/proxy/protect/api/automations")
            if au is None:
                return self._send(200, {"ok": False, "why": why})
            row = next((x for x in (au if isinstance(au, list) else []) if str(x.get("id")) == aid and not x.get("deleted")), None)
            if not aid or row is None:
                return self._send(200, {"ok": False, "why": "that alarm is not in Alarm Manager"})
            if not row.get("editable", True):
                return self._send(200, {"ok": False, "why": "UniFi marks that alarm as not editable"})
            # 1231b — MEASURED on Dave's box (his first press, Barking): PATCH {"enable"} → "the console answered 400". The
            # alarm's OWN record, exactly as the console handed it over, with only "enable" changed, is what a settings page
            # saves; tried as a whole, then without the console's read-only bookkeeping. The read-back below still decides.
            # 1231c — MEASURED on Dave's second press: PATCH answered 400 "This operation is not available when global
            # alarm manager is enabled"; PUT answered 404 (no such call). So PATCH {"enable"} IS the call, and UniFi refuses
            # it in Global Alarm Manager mode — UniFi's rule, as for arming. The PUT tries (1231b) are gone; Pro offers no
            # switch in Global mode, and if one is pressed anyway the console's reason is shown in words.
            _r, why2 = _uc.send_json(_creds, ph, "PATCH", "/proxy/protect/api/automations/" + aid, {"enable": on})
            if why2:
                glob = "global alarm manager" in why2.lower()
                return self._send(200, {"ok": False, "global_mode": glob,
                                        "why": ("your console runs UniFi's Global Alarm Manager, and in that mode UniFi only lets "
                                                "its own Alarm Manager switch alarms on and off") if glob else why2})
            for _ in range(6):
                _t.sleep(1.5)
                au2, _w = _uc.get_json(_creds, ph, "/proxy/protect/api/automations")
                r2 = next((x for x in (au2 if isinstance(au2, list) else []) if str(x.get("id")) == aid), None)
                if r2 is not None and bool(r2.get("enable")) == on:
                    return self._send(200, {"ok": True, "confirmed": True, "name": r2.get("name"), "on": on})
            return self._send(200, {"ok": True, "confirmed": False,
                                    "said": "the console took the change but did not report it within 9 seconds"})
        return self._send(404, {"error": "unknown console route"})

    def _unifi(self, parts, method, body=None):
        qs = parse_qs(urlparse(self.path).query)
        try:
            from proos import unifi as _u
        except Exception as e:
            return self._send(500, {"errorMessage": f"unifi module unavailable: {e}"})
        status, ctype, payload = _u.handle(method, parts[1:], qs, body, _creds, layer=_unifi_layer)
        if isinstance(payload, (bytes, bytearray)):
            return self._send_bytes(status, ctype, bytes(payload))
        return self._send(status, payload)

    # ── PROOS'S OWN FRONT DOOR (register 808, build 1 of "only serve ProOS") ─────────────────────────
    # A person at Core's address gets ProOS's pages and ProOS's sign-in; the platform paths those pages and the
    # app use pass straight through to the platform inside the box (proos/frontdoor.py). A request that came through
    # another door — the Supervisor's ingress (read in its 2026.09.3 source: it adds X-Forwarded-For and, for a signed-in
    # session, X-Remote-User-Id; older ones added X-Ingress-Path) — keeps its own road unchanged.
    def _front_door(self, method):
        """True when this request was answered by the front door (passed through, or a page served)."""
        from proos import frontdoor as _fd
        if _fd.came_through_another_door(getattr(self, "headers", None) or {}):
            return False
        _kind = _fd.sign_in_path(self.path) if (_fd.is_platform_path(self.path)
                                                or self.path.split("?")[0].strip("/") == "auth/authorize") else ""
        _body = None
        if _kind:
            # REGISTER 1261 — ProOS ONLY: while the quiet file is there, only ProOS's apps and pages may sign in.
            from proos import door as _dr
            if _fd.only_proos_on(_dr.HA_CONFIG, _dr.QUIET_FILE):
                if _kind == "closed":
                    _fd.refuse(self)
                    return True
                n = int(self.headers.get("Content-Length") or 0)
                _body = self.rfile.read(n) if n > 0 else b""
                cid = _fd.client_of(method, self.path, _body, self.headers.get("Content-Type"))
                if not (_fd.client_allowed(cid, self.headers) or (cid is None and _fd.is_revoke(_body))
                        or (cid is None and method == "DELETE")):
                    _fd.refuse(self)
                    return True
        if _fd.is_platform_path(self.path):
            from proos import sysadmin as _sa
            _fd.passthrough(self, _fd.platform_address(_sa._info), body=_body)
            return True
        if method == "GET" and self.path.split("?")[0].strip("/") == "auth/authorize":
            # REGISTER 949: the apps' sign-in machinery first opens the platform's sign-in address only to check the
            # box answers (a 2xx after redirects — read in the app's OnboardingAuthStepConnectivity), then signs in
            # through /auth/login_flow (passed). Through ProOS's door that address is never the platform's page: it
            # leads to ProOS's own page at the box's address, which answers.
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if method == "GET":
            page = {"": "dashboard", "pro": "pro"}.get(self.path.split("?")[0].strip("/"))
            if page:
                fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "apps", page + ".html")
                try:
                    with open(fp, "rb") as fh:
                        data = _fd.mark_page(fh.read())
                except Exception:                                # noqa: BLE001
                    self._send(404, {"error": "app not shipped"})
                    return True
                # 969w (measured through ProOS Connect, 21 Oct: the 1.7 MB page went to Dave's phone four times in one
                # visit, "no-store"). The page carries a fingerprint of its own bytes; a browser that already holds
                # these exact bytes is told "unchanged" and sends nothing more. It still asks every time, so a new
                # build is never missed.
                import hashlib as _hl
                etag = '"%s"' % _hl.sha256(data).hexdigest()[:32]
                # a compressing front (ProOS Connect's Caddy) hands the tag back marked weak or with its encoding
                # added ("…-zstd"); the fingerprint itself is what is compared
                _seen = [t.strip().replace("W/", "").strip('"').split("-")[0]
                         for t in (self.headers.get("If-None-Match") or "").split(",")]
                if etag.strip('"') in _seen:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return True
                # REGISTER 1296: read on Dave's box 11 Nov, /pro went out as 2,017,361 bytes uncompressed whenever the
                # page had changed; compressed, about 650 KB. Same fingerprint, so "unchanged" still answers as before.
                _gz = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                if _gz:
                    data = _page_gzip(fp + "#door", data)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("ETag", etag)
                if _gz:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return True
        return False

    def _front_door_only(self):
        # The platform's other methods (Pro deletes and updates through them) — the front door's paths only.
        if self._front_door(self.command):
            return
        self._send(405, {"error": "not allowed here"})

    do_PUT = _front_door_only
    do_DELETE = _front_door_only
    do_PATCH = _front_door_only

    def do_HEAD(self):
        from proos import frontdoor as _fd
        if not _fd.came_through_another_door(self.headers):
            if _fd.is_platform_path(self.path):
                return self._front_door_only()
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self._front_door("GET"):
            return
        if not self._auth():
            return
        parts = [p for p in self.path.split("?")[0].strip("/").split("/") if p]
        try:
            # A2 PHASE 1 (23 Aug 2026, reg 267 — Dave's ingress plan).
            # Core serves the apps ITSELF, so an app update ships inside
            # the Core update and the hand-copy into www/ can retire
            # (Phase 3). The ship copies live in apps/ and the gate pins
            # them byte-identical to deploy/ — deploy/ stays the only
            # place the apps are edited. Only these two names serve;
            # nothing else under /app/ ever reads a file.
            # A1/A2 PHASE 2 (reg 268): the ingress panel opens at "/", and
            # only admins ever see that sidebar entry — so the root sends
            # them to Pro. The redirect is RELATIVE ("app/pro", no leading
            # slash): under ingress an absolute path would escape the
            # session's tokened prefix and land on HA's 401.
            if not parts:
                self.send_response(302)
                self.send_header("Location", "app/pro")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parts[:1] == ["app"]:
                if len(parts) == 2 and parts[1] in ("pro", "dashboard", "remote"):
                    fp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "apps", parts[1] + ".html")
                    try:
                        with open(fp, "rb") as fh:
                            data = fh.read()
                    except Exception:
                        return self._send(404, {"error": "app not shipped"})
                    # REGISTER 1296: read on Dave's box, /app/pro went out as 2,017,361 bytes with no compression on every
                    # open; compressed it is about 650 KB. Compressed once per page version, kept in memory.
                    _gz = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                    if _gz:
                        data = _page_gzip(fp, data)
                    self.send_response(200)
                    self.send_header("Content-Type",
                                     "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    if _gz:
                        self.send_header("Content-Encoding", "gzip")
                        self.send_header("Vary", "Accept-Encoding")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                return self._send(404, {"error": "app not shipped"})
            if parts == ["ui", "stall"]:
                # 1116 — read back the pages' freeze notes (diagnostic; proos/uistall.py)
                from proos import uistall as _uis
                return self._send(200, {"stalls": _uis.recent(200)})
            if parts == ["photos", "search"]:
                # REGISTER 1748 (Dave 7 Dec 2026: "we will get rid of the unsplash … the backgrounds are mostly shit").
                # Find answers from ProOS alone — a service's own logo art (1747), then the hand-picked pictures that
                # match the words (proos/picturefind.py). The stock-photo search (1281/1282, 1744) is no longer asked.
                from proos import picturefind as _pf
                q = parse_qs(urlparse(self.path).query)
                _found = _pf.find((q.get("q") or [""])[0])
                _found["in_use"] = _pictures_in_use("areas")     # 1749: below what matched, every picture the home uses
                return self._send(200, _found)
            if parts == ["rooms", "art", "styles"]:
                # curated backgrounds offered in Edit Room, matched to the
                # room's kind first, then the general pool
                if _roomart is None:
                    return self._send(503, {"error": "roomart unavailable"})
                q = parse_qs(urlparse(self.path).query)
                nm = (q.get("name") or [""])[0]
                return self._send(200, {"styles": _roomart.variants(nm or "room"),
                                        "in_use": _pictures_in_use("areas"),      # 1745
                                        "can_generate": bool(
                                            _assist and _assist._image_key(None))})
            if parts == ["scenes", "art", "styles"]:
                # THE SAME ENDPOINT AS /rooms/art/styles, FOR A SCENE (Dave,
                # 19 Aug: "mirror the room background editor"). Curated
                # backgrounds offered in the scene art editor — the one that
                # matches this scene's name first, then the rest of the pool,
                # so the standard picture is the one already showing.
                if not _scenephotos:
                    return self._send(503, {"error": "scene photos unavailable"})
                q = parse_qs(urlparse(self.path).query)
                nm = (q.get("name") or [""])[0]
                return self._send(200, {"styles": _scenephotos.styles_for(nm),
                                        "in_use": _pictures_in_use("scenes"),     # 1745
                                        "can_generate": bool(
                                            _assist and _assist._image_key(None))})
            if parts == ["rooms", "identity"]:
                # Name-derived identity for every area: the icon that stands for
                # this room everywhere, plus the curated photo used when no
                # generated/uploaded picture exists. One mapping, one truth.
                if _roomart is None:
                    return self._send(503, {"error": "roomart unavailable"})
                out = {}
                try:
                    used = set()
                    # stable order so the same room keeps the same photo across
                    # restarts; each room takes the first variant not yet taken
                    areas = sorted((_client.area_registry() or []),
                                   key=lambda x: str(x.get("area_id") or ""))
                    for a in areas:
                        aid = a.get("area_id")
                        if not aid:
                            continue
                        nm = a.get("name") or aid
                        d = _roomart.describe(nm)
                        pick = None
                        for v in _roomart.variants(nm):
                            if v not in used:
                                pick = v
                                break
                        pick = pick or d["fallback_photo"]
                        used.add(pick)
                        d["fallback_photo"] = pick
                        d["has_picture"] = bool(a.get("picture"))
                        d["icon_set"] = a.get("icon") or ""     # installer override
                        out[aid] = d
                except Exception as e:  # noqa: BLE001
                    return self._send(502, {"error": str(e)})
                return self._send(200, {"rooms": out,
                                        "icon_choices": _roomart.ICON_CHOICES,
                                        "can_generate": bool(
                                            _assist and _assist._image_key(None))})
            if parts == ["assist", "mirror"]:
                # REGISTER 1252 — is Assist holding the platform's own tools, and if not, why (installer only).
                # ?retry=1 skips the five-minute wait between tries.
                if _project_caller(getattr(self, "_user", None)) is None:
                    return self._send(403, {"error": "installer access required"})
                global _ha_mcp_at
                if (parse_qs(urlparse(self.path).query).get("retry") or [""])[0] and _ha_mcp is None:
                    _ha_mcp_at = 0.0
                _m = _mcp_client()
                live = 0
                if _m is not None:
                    try:
                        live = len(_m.tools(force=True) or [])
                    except Exception as e:                       # noqa: BLE001
                        _ha_mcp_state.update(connected=False, why="the connection stopped answering: %s" % str(e)[:300])
                out = dict(_ha_mcp_state)
                out["tools_now"] = live
                # what the Supervisor holds that could be the server — installed or not started, by its own name
                try:
                    _all = (_sv("GET", "/addons") or {}).get("addons", []) or []
                    out["addons_seen"] = len(_all)
                    out["mcp_addons"] = [{"slug": a.get("slug"), "name": a.get("name"), "state": a.get("state"),
                                          "version": a.get("version")}
                                         for a in _all if "mcp" in (str(a.get("slug", "")) + " " + str(a.get("name", ""))).lower()]
                except Exception as e:                           # noqa: BLE001
                    out["mcp_addons"] = None
                    out["addons_error"] = str(e)[:200]
                return self._send(200, out)
            if parts == ["assist", "registry"]:
                # Assist capability registry — what the copilot can SEE and DO,
                # visible to the installer. Trust through visible capability.
                # last_used stamped from the service journal (the audit trail).
                reg = {
                    "read": [
                        {"id": "read_verdicts", "label": "Room verdicts + evidence"},
                        {"id": "read_entities", "label": "Entity states & attributes"},
                        {"id": "read_history", "label": "Entity history"},
                        {"id": "read_journal", "label": "Room event journal"},
                        {"id": "read_incidents", "label": "Health incidents"},
                        {"id": "read_corelog", "label": "Core add-on log"},
                        {"id": "room_record", "label": "Saved room record (members, inputs, why provisional)"},
                        {"id": "read_network", "label": "Network witnesses"}],
                    # A SURFACE CLAIMS ONLY THE POWERS IT HAS (register 323):
                    # this list once promised "Bind a traffic witness" and
                    # "Restart an add-on" with no tool behind either — Dave's
                    # screenshot: Assist saying the binding "isn't something I
                    # can configure through these tools". Every act here is
                    # a tool Assist holds, named by the tool so the service
                    # record's last_used stamps it.
                    "act": [
                        {"id": "device_recover", "label": "Recover a device (reload its integration)"},
                        {"id": "room_on", "label": "Run a room activity"},
                        {"id": "room_member", "label": "Change a saved room (input, remove)"},
                        {"id": "incident_fix", "label": "Run a Health repair (reload · bind witness · settings · rebuild record)"},
                        {"id": "automation_create", "label": "Create an automation"}],
                    "audit": [
                        {"id": "audit_service", "label": "Service record (every Act, stamped)"}]}
                if _journal_mod is not None:
                    last = {}
                    for ev in _journal_mod.read("service", 500):
                        t = (ev.get("data") or {}).get("tool")
                        if t and t not in last:
                            last[t] = ev.get("ts")
                    for grp in reg.values():
                        for tool in grp:
                            if tool["id"] in last:
                                tool["last_used"] = last[tool["id"]]
                return self._send(200, reg)
            if parts == ["assist", "audit"]:
                # 5 Oct 2026: the service journal is installer information (as
                # /journal/master already was).
                if _project_caller(getattr(self, "_user", None)) is None:
                    return self._send(403, {"error": "installer access required"})
                if _journal_mod is None:
                    return self._send(503, {"error": "journal unavailable"})
                q = parse_qs(urlparse(self.path).query)
                from proos import platformlog as _plg_                # 1475
                return self._send(200, {"events": _plg_.for_glass(_journal_mod.read(
                    "service", limit=(q.get("limit") or ["100"])[0]),
                    developer=bool((getattr(self, "_user", None) or {}).get("is_owner")))})
            if parts == ["events", "stream"]:
                # Live bus: journal events + incident updates + presence, as
                # Server-Sent Events. One connection per open Pro client is
                # what keeps laptop + iPad + phone views identical.
                return self._sse_stream()
            if parts == ["health", "incidents"]:
                if _healthmon_mod is None:
                    return self._send(503, {"error": "healthmon unavailable"})
                # FAULT CLASSES, ENFORCED HERE (Dave, 16 Aug). The audience
                # filter lives in the API, not in the surface's rendering:
                # `?audience=home` means Core never SENDS an installer card, so
                # a homeowner's dashboard cannot render one by accident, by a
                # future refactor, or by someone reading the JSON directly.
                # A filter you can only break by editing the server is a
                # contract; a filter in a template is a habit.
                _aud = (parse_qs(urlparse(self.path).query).get(
                    "audience", [None])[0] or "").strip().lower()
                # 5 Oct 2026 (finding G-7): the AUDIENCE IS THE CALLER, not a query
                # field. Anyone who is not an installer gets home cards only.
                if _project_caller(getattr(self, "_user", None)) is None:
                    _aud = _healthmon_mod.AUD_HOME
                _incs = _healthmon_mod.incidents()
                if _aud == _healthmon_mod.AUD_HOME:
                    _incs = _healthmon_mod.for_audience(
                        _incs, _healthmon_mod.AUD_HOME)
                return self._send(200, {"incidents": _incs,
                                        "audience": _aud or "installer",
                                        "ts": time.time()})
            if parts == ["presence"]:
                if _journal_mod is None:
                    return self._send(503, {"error": "journal unavailable"})
                return self._send(200, {"devices": _journal_mod.presence_list()})
            if parts == ["voice", "status"]:
                # THE PRODUCT'S VOICE (Dave, 16 Aug): engines read from the
                # box, the engine's voices read from the ENGINE ITSELF (its
                # own voices API, probed across the box's language and the
                # common English locales — the language REPORTED), and the
                # installer's choice shown, fallback said, never silent.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                engines = _tts_engines()
                vs = _voice_load()
                eng = _tts_engine()
                # REGISTER 514: WHAT WILL ACTUALLY SPEAK, not merely what was
                # saved. The old answer reported the saved voice -- null on
                # Dave's box for months -- and said nothing about the fact that
                # a null means the engine's own default speaks. A status that
                # cannot report the product sounding wrong is not a status.
                _se, _svoice, _sl = _voice_choice()   # NOT _sv: that name is the Supervisor call (register 657)
                out = {"engines": engines, "engine": eng,
                       "chosen_engine": vs.get("engine"),
                       "chosen_missing": bool(vs.get("engine")
                                              and vs.get("engine") not in engines),
                       "voice": vs.get("voice"), "language": vs.get("language"),
                       # the product's own voice, and whether it is in force
                       "product_engine": PROOS_VOICE_ENGINE,
                       "product_voice": PROOS_VOICE,
                       "product_language": PROOS_VOICE_LANG,
                       "speaking_voice": _svoice, "speaking_language": _sl,
                       "product_voice_in_force": bool((_se, _svoice, _sl) in PROOS_VOICES),
                       "product_voices": [list(_p) for _p in PROOS_VOICES],
                       "never_speaks": list(NEVER_SPEAKS),
                       "engine_default_speaking": bool(_svoice is None),
                       "voices": [], "voices_language": None}
                try:                                    # register 969u: the ProOS voice from Connect
                    from proos import connectvoice as _cvm
                    out["connect"] = _cvm.reading()
                except Exception as _cve:                # noqa: BLE001
                    out["connect"] = {"error": str(_cve)[:120]}
                if eng:
                    _vv, _vl, _why = _tts_voices(eng)
                    out["voices"], out["voices_language"] = _vv, _vl
                    if _why:
                        out["why"] = _why
                return self._send(200, out)
            if parts == ["garage"]:
                # GARAGE DOORS AND GATES (register 974): every door ProOS made, the pieces that only press one, and — for
                # one sensor — its door (if made), what it reads now, and what could open it, best first.
                from proos import garage as _gar
                q = parse_qs(urlparse(self.path).query)
                sensor = (q.get("sensor") or [""])[0]
                doors = _gar.load()
                out = {"doors": doors, "pieces": sorted(_gar.pieces())}
                if sensor:
                    try:
                        ents = _client.entity_registry() or []
                        devs = _client.device_registry() or []
                        snap = _client.snapshot([sensor]) or {}
                    except Exception as e:                       # noqa: BLE001
                        return self._send(503, {"error": "the platform did not answer: %s" % str(e)[:120]})
                    names = {}
                    try:
                        for st in (_ha_stream.all_states() if _ha_stream else []) or []:
                            names[st.get("entity_id")] = (st.get("attributes") or {}).get("friendly_name") or ""
                    except Exception:                            # noqa: BLE001
                        names = {}
                    d = doors.get(sensor)
                    # What it SHOWS AS, from the platform's own full record (the bulk registry list does not carry it —
                    # register 719): the sensor's, or its on/off twin's under the same identity (a Ness zone).
                    shows_as = None
                    try:
                        se = next((e for e in ents if e.get("entity_id") == sensor), {}) or {}
                        # register 986: the installer's Shows As on a zone the platform cannot type is a ProOS label on the
                        # zone itself (proos_shows_<kind>) — first; then the platform's own Show as on an on/off sensor; a
                        # zone's on/off copy is read only where a box already has it switched on (set up before 986).
                        shows_as = next((str(l)[len("proos_shows_"):] for l in (se.get("labels") or [])
                                         if str(l).startswith("proos_shows_")), None)
                        if not shows_as:
                            twin = sensor if sensor.startswith("binary_sensor.") else next(
                                (e.get("entity_id") for e in ents if e.get("unique_id") and e.get("unique_id") == se.get("unique_id")
                                 and str(e.get("entity_id", "")).startswith("binary_sensor.") and not e.get("disabled_by")), None)
                            if twin:
                                full = _ws_call("config/entity_registry/get", entity_id=twin) or {}
                                shows_as = full.get("device_class") or full.get("original_device_class")
                    except Exception:                            # noqa: BLE001
                        shows_as = None
                    out.update({"sensor": sensor, "door": d, "shows_as": shows_as,
                                "reads": _gar.reads(((snap.get(sensor) or {}).get("state")), (d or {}).get("invert")),
                                "raw": (snap.get(sensor) or {}).get("state"),
                                "candidates": _gar.candidates(sensor, ents, devs, names)})
                return self._send(200, out)
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "assist-voice":
                # The room's voice-reply setting AND its capability, read
                # honestly: enabled is the installer's choice (default on),
                # speaker/engine say whether a speak could actually happen.
                rec = _assist_room_rec(parts[1])
                if not rec:
                    return self._send(404, {"error": "room not found"})
                # …and the room mics in it, each with where its answers are heard (register 970vv).
                _mics = []
                try:
                    from proos import roommic as _rmic
                    _aid = rec.get("area_id") or parts[1]
                    for _m in _rmic.mics_in_room(_aid, _client.entity_registry() or [],
                                                 _client.device_registry() or []):
                        _m["replies"] = _rmic.replies_for(rec, _m["entity"])
                        _mics.append(_m)
                except Exception:                                # noqa: BLE001
                    _mics = []
                return self._send(200, {
                    "enabled": rec.get("assist_voice") is not False,
                    "speaker": bool(next((e for e in (rec.get("audio") or [])
                                          if e), None)),
                    "engine": bool(_tts_engine()),
                    "mics": _mics,
                    **_room_voice_volume_view(rec)})
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "journal":
                if _journal_mod is None:
                    return self._send(503, {"error": "journal unavailable"})
                q = parse_qs(urlparse(self.path).query)
                # 1475: no log line leaves Core naming the platform, except to the Developer (platformlog.for_glass)
                from proos import platformlog as _plg_
                return self._send(200, {
                    "room": parts[1],
                    "events": _plg_.for_glass(_journal_mod.read(
                        parts[1],
                        limit=(q.get("limit") or ["200"])[0],
                        since=(q.get("since") or [None])[0]),
                        developer=bool((getattr(self, "_user", None) or {}).get("is_owner")))})
            if parts == ["journal", "rooms"]:
                if _journal_mod is None:
                    return self._send(503, {"error": "journal unavailable"})
                return self._send(200, {"rooms": _journal_mod.rooms()})
            if parts == ["journal", "master"]:
                u = getattr(self, "_user", None)
                # THE PROFESSIONAL'S RECORD, GATED (19 Aug 2026, register
                # 237). Dave's tier ruling put the Master Log in front of
                # Developer, tech and installer — and the route had no tier
                # check at all, so any authenticated caller, a homeowner
                # included, could read every room's journal and the whole
                # service audit trail.
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                # THE MASTER LOG (register 112): every room's journal plus the
                # service journal (Assist's audit trail), one stream, newest
                # first. The route serves the truth once; filtering is the
                # glass's job so every surface filters the same stream.
                if _journal_mod is None:
                    return self._send(503, {"error": "journal unavailable"})
                q = parse_qs(urlparse(self.path).query)
                try:
                    lim = int((q.get("limit") or ["300"])[0])
                except ValueError:
                    lim = 300
                # REGISTER 1027 (Dave, 27 Oct): the platform's own integration log rides in the same stream — word for
                # word for the Developer; for tech and installer the platform's name reads "ProOS", nothing else changed.
                # 1027a: the page limit applies to ProOS's own events only — every integration row the platform still
                # holds always comes along (read on the box: with limit 600, ten two-day-old platform messages fell off).
                # 1475: ProOS's OWN lines carry the platform's words too (a quoted message, a part's name) — they pass the
                # same filter as the mirrored rows: word for word to the Developer, the platform never named to anyone else.
                from proos import platformlog as _plg_
                _evs_ = list(_plg_.for_glass(_journal_mod.merged(lim), developer=bool(u.get("is_owner"))))
                try:
                    from proos import platformlog as _pl_
                    _evs_ += _pl_.for_viewer(bool(u.get("is_owner")))
                    _evs_.sort(key=lambda e: float(e.get("ts") or 0), reverse=True)
                except Exception as _ple:                        # noqa: BLE001
                    print("  [platform-log] not merged: %s" % _ple, flush=True)
                _rooms_ = sorted(set(_journal_mod.rooms()) | {e.get("room") for e in _evs_ if e.get("room")})
                return self._send(200, {"events": _evs_, "rooms": _rooms_, "ts": time.time()})
            if parts == ["journal", "everything"]:
                # THE DEVELOPER EVERYTHING-VIEW (Stage 7 build 3, Dave's
                # ruling): "on Developer, everything HA logs." This proxies
                # the platform's OWN logbook — readings straight through, no
                # ProOS filtering beyond the time window — and is gated to
                # the Developer (owner) tier. Tech and installer see the
                # scoped Master Log, where the platform is never named.
                u = getattr(self, "_user", None)
                if not (u and u.get("is_owner")):
                    return self._send(403, {"error": "developer access required"})
                if _client is None:
                    return self._send(503, {"error": "state client not started"})
                q = parse_qs(urlparse(self.path).query)
                try:
                    hours = max(1, min(24, int((q.get("hours") or ["3"])[0])))
                except ValueError:
                    hours = 3
                import datetime as _dt
                start = _dt.datetime.fromtimestamp(
                    time.time() - hours * 3600, _dt.timezone.utc)
                try:
                    rows = _client._req(
                        "GET", "/api/logbook/"
                        + start.isoformat().replace("+00:00", "Z")) or []
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)})
                evs = []
                for r in (rows if isinstance(rows, list) else []):
                    try:
                        ts = _dt.datetime.fromisoformat(
                            str(r.get("when", "")).replace("Z", "+00:00")
                        ).timestamp()
                    except ValueError:
                        continue
                    evs.append({"ts": ts, "name": r.get("name"),
                                "entity": r.get("entity_id"),
                                "state": r.get("state"),
                                "message": r.get("message")})
                evs.sort(key=lambda e: e["ts"], reverse=True)
                return self._send(200, {"events": evs[:500],
                                        "hours": hours, "ts": time.time()})
            # GET /commission/options was the deleted commission wizard's picker feed — no
            # caller anywhere; removed with it (Dave's ruling R4, 2 Oct 2026, register 661).
            if parts == ["project", "prepare"]:
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                # Preparation audit (matrix #13, advisory slice): every
                # committed room's display checked against certification
                # facts — required options + observed evidence — naming what
                # is missing and how to fix it. Read-only; never blocks a
                # commit. Motivated by the 31 Jul factory reset silently
                # dropping app_list, ip_control_art_mode and
                # allow_bandwidth_sensors, each found by log archaeology.
                try:
                    from proos import prepare as _prep_mod
                except Exception:
                    return self._send(503, {"error": "prepare unavailable"})
                try:
                    raw = _all_states(_client) or []
                    _snap = {r.get("entity_id"): {
                                "state": r.get("state", "unavailable"),
                                "attributes": r.get("attributes") or {}}
                             for r in raw if r.get("entity_id")}
                    rooms = []
                    proj = project.load() or {}
                    for _k, _rec in (proj.get("areas") or {}).items():
                        if not (_rec and _rec.get("committed")
                                and _rec.get("display")):
                            continue
                        _entry = None
                        try:
                            _eid = _client.resolve_config_entry(_rec["display"])
                            if _eid:
                                diag = _client._req(
                                    "GET",
                                    "/api/diagnostics/config_entry/%s" % _eid)
                                # The entry {data, options} nests differently
                                # per integration; find it rather than assume.
                                def _find_entry(node, depth=0):
                                    if depth > 6 or not isinstance(node, dict):
                                        return None
                                    if (isinstance(node.get("options"), dict)
                                            and isinstance(node.get("data"),
                                                           dict)
                                            and "entry_id" in node):
                                        return node
                                    for v in node.values():
                                        got = _find_entry(v, depth + 1)
                                        if got:
                                            return got
                                    return None
                                found = _find_entry(diag)
                                if found:
                                    _entry = {"data": found.get("data") or {},
                                              "options":
                                                  found.get("options") or {}}
                        except Exception:
                            _entry = None        # unknown, never failure
                        rooms.append(_prep_mod.audit_room(_rec, _snap, _entry))
                    # network provider readiness rides along: it is the same
                    # audit for the network layer (netevidence's contract).
                    net = None
                    if _netev_mod is not None:
                        try:
                            net = _netev_mod.inspect(_client, project)
                        except Exception:
                            net = None
                    return self._send(200, {"ok": True, "rooms": rooms,
                                            "network": net})
                except Exception as e:               # noqa: BLE001
                    return self._send(500, {"error": str(e)})
            if parts == ["net", "awareness"]:
                # Network-evidence readiness: certified providers observed in
                # the entity registry, witness coverage per committed source,
                # graceful-degradation note when no provider exists.
                if _netev_mod is None:
                    return self._send(503, {"error": "netevidence unavailable"})
                return self._send(200, _netev_mod.inspect(_client, project))
            # ORDERING WAS THE HOLE (19 Aug 2026, register 237): these two
            # arms matched BEFORE the /unifi arm below that carries the
            # authentication check, so that guard could never fire for them.
            # The camera layer's status and the installer's exposure curation
            # are not anonymous reads. Checked here, where they are served.
            if parts in (["unifi", "status"], ["unifi", "curation"]):
                if getattr(self, "_user", None) is None:
                    return self._send(403, {"error": "authentication required"})
            if parts == ["share", "status"]:
                # Pro's Systems > Share With Another Control System (register 1311): the broker, the platform's MQTT,
                # whether ProOS's sharing automation is in place, what is shared, the logins' usernames only.
                from proos import share as _share
                return self._send(200, _share.status(_client, _supervisor_req))
            if parts == ["knx", "status"]:
                # register 1988: Pro's KNX page — is the platform's KNX connection there, its project and bus
                return self._send(200, _knx_status())
            if parts == ["knx", "plan"]:
                # register 1988: what an import would create, from the platform's own suggestions
                try:
                    return self._send(200, _knx_plan())
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": "the platform's KNX did not answer: %s" % str(e)[:200]})
            if parts == ["savant", "status"]:
                # Pro's Systems > Savant page (register 630): plain facts —
                # switched on?, port open?, a profile on the line?, its last
                # poll, every room's lines, every zone Savant reported.
                return self._send(200, _savant_status())
            if parts == ["savant", "profile"]:
                # The dealer downloads the Blueprint profile FROM PRO; it ships
                # inside Core so the profile and the feed can never disagree.
                fp = _savant_profile_path()
                try:
                    with open(fp, "rb") as fh:
                        data = fh.read()
                except Exception:                                # noqa: BLE001
                    return self._send(404, {"error": "profile not shipped in this build"})
                self.send_response(200)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="proos_avbridge.xml"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if parts == ["unifi", "status"]:
                # One certified status merging native (cameras/integration loaded)
                # with private (API key valid, event search / clip export).
                if not _unifi_layer:
                    return self._send(503, {"error": "UniFi layer not started"})
                pc = unifi._get_client(_creds)   # shared client → ONE reused login session; a fresh client per poll re-logs-in every 3s and trips the console 429 (status light flicker)
                return self._send(200, unifi.unified_status(pc, _unifi_layer))
            if parts == ["unifi", "curation"]:
                # Exposure model: live cameras merged with the installer's curation.
                return self._send(200, unifi.curation_view(unifi._get_client(_creds)))
            if parts == ["homekit", "cameras"]:
                # 970s: the ProOS Cameras add-on — installed?, running?, which cameras it publishes.
                from proos import proscams as _pc
                try:
                    return self._send(200, _pc.status(_sv))
                except Exception as e:                               # noqa: BLE001
                    return self._send(502, {"error": str(e)[:200]})
            if parts == ["homekit", "paired"]:
                # 970ll: how many Apple Home pairings each HomeKit entry holds (the platform's own HAP state record) —
                # so Pro can say "Paired" from a reading instead of guessing from a missing code. Counts only.
                from proos import platform_entries as _pe
                ids = [e.get("entry_id") for e in (_pe.entries("homekit") or [])]
                return self._send(200, {"paired": _hkacc.paired_counts(_HA_STORAGE_DIR, ids)})
            if parts == ["homekit", "accessories"]:
                # 970p: the devices that are their own Apple Home accessory, and which entry each is.
                from proos import platform_entries as _pe
                _grp = _hkacc.alert_groups(_pe.entries("group"))
                items = [dict(v, entity_id=k, alert_members=(_grp.get(k) or {}).get("entities"))
                         for k, v in _hkacc.accessories(_pe.entries("homekit")).items()]
                try:
                    live = {e.get("entry_id"): e.get("state") for e in
                            (_client._req("GET", "/api/config/config_entries/entry?domain=homekit") or [])}
                except Exception:                                    # noqa: BLE001
                    live = {}
                for it in items:
                    it["state"] = live.get(it.get("entry_id"))
                return self._send(200, {"items": items})
            if parts and parts[0] == "logs":
                # Full log access for the tech tier — core / supervisor / host /
                # any add-on, via the Supervisor token. Same gate as the terminal.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                from proos import logs as _logs
                if parts == ["logs", "targets"]:
                    return self._send(200, _logs.targets())
                if len(parts) >= 3 and parts[1] == "addon":
                    return self._send(200, _logs.fetch("addon", slug=parts[2]))
                if len(parts) == 2:
                    return self._send(200, _logs.fetch(parts[1]))
                return self._send(404, {"error": "unknown log route"})
            if parts == ["tech", "tokens"]:
                # REGISTER 1466 (Dave 25 Nov 2026: "just follow the tech tools gate"): the long-lived tokens this person
                # holds on the platform, read on THEIR OWN sign-in. Same gate as the logs and the terminal.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                from proos import accesstokens as _at
                return self._send(200, _at.listing(auth.bearer(self.headers)))
            if parts == ["sysadmin", "health"]:
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                from proos import sysadmin as _sa
                return self._send(200, _sa.health())
            if parts == ["sysadmin", "boxname"]:
                # REGISTER 826: the box's network name now, and its own proos-<id>.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                from proos import sysadmin as _sa, boxname as _bn
                return self._send(200, _bn.status(_sa._info))
            if parts == ["sysadmin", "updates"]:
                # REGISTER 813: what the box runs, what this Core approves, and what can be done.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                from proos import sysadmin as _sa, platformupdates as _pu
                return self._send(200, _pu.status(_sa._info))
            if parts[:2] == ["unifi", "console"]:
                return self._unifi_console(parts, "GET")                 # register 1215
            if parts and parts[0] == "unifi" and (len(parts) < 2 or parts[1] not in ("net", "poe")):
                if getattr(self, "_user", None) is None:
                    return self._send(403, {"error": "authentication required"})
                return self._unifi(parts, "GET")
            # REGISTER 696: camera events and pictures, from the platform's own Protect
            # media, read by Core once and kept — the page asks once, gets small pictures.
            if parts[:1] == ["protect"] and len(parts) in (2, 3):
                if getattr(self, "_user", None) is None:
                    return self._send(403, {"error": "authentication required"})
                from proos import protectmedia as _pm
                if parts[1] == "events" and len(parts) == 2:
                    qs = parse_qs(urlparse(self.path).query)
                    try:
                        hrs = int((qs.get("hours") or ["24"])[0])
                        cap = int((qs.get("cap") or ["60"])[0])
                    except ValueError:
                        return self._send(400, {"error": "hours and cap are numbers"})
                    names = [n for n in ",".join(qs.get("cams") or []).split(",") if n.strip()]
                    try:
                        out = _pm.events(hrs, cap, cams=names)
                    except Exception as e:                       # noqa: BLE001
                        return self._send(502, {"error": "the platform's camera media did not answer: %s" % str(e)[:160]})
                    _pm.keep_ready(hrs)
                    return self._send(200, out)
                if parts[1] == "thumb" and len(parts) == 3:
                    try:
                        data, _kept = _pm.thumb(parts[2])
                    except ValueError:
                        return self._send(404, {"error": "not an event"})
                    except Exception as e:                       # noqa: BLE001
                        return self._send(502, {"error": "the platform's picture did not come: %s" % str(e)[:160]})
                    return self._send_bytes(200, "image/jpeg", data, cache="private, max-age=604800, immutable")
                # REGISTER 702: the record of the last talk sessions (no audio; what happened).
                if parts[1:] == ["talk", "log"]:
                    from proos import protecttalk as _pt
                    return self._send(200, {"sessions": _pt.log(), "encoder": _pt.available()})
                return self._send(404, {"error": "unknown camera route"})
            if parts == ["setup", "state"]:
                # REGISTER 903 (Dave 16 Oct 14:11: the browser and the app sign-in screens differ): PUBLIC, nothing secret —
                # whether this box still has its starter installer login. Pro's page and the app's own sign-in both read it,
                # and say "a new box" only when it is one.
                return self._send(200, {"new_box": bool(provision and provision.starter_login_pending())})
            if parts == ["door", "vouch"]:
                # 1330e: the door asks whether Core issued this one-time word — True once, within 30 s. Nothing secret
                # is answered; a word is 32 random characters and dies on first use.
                from proos import matterhub as _mhv
                _w = (parse_qs(urlparse(self.path).query).get("word") or [""])[0]
                return self._send(200, {"vouched": _mhv.vouch(_w)})
            if parts == ["health"]:
                # awareness rides along (3 Aug): the posture is a per-site
                # option — surfaces must show it, never assume it.
                _aw = getattr(_ctlbridge, "awareness", None) or "activities"
                # Stage 1 (16 Aug): the event stream states its own condition
                # — connected/healthy/events/reconnects — so "is Core
                # listening or polling?" is a served fact, never a guess.
                _hs = _ha_stream.status() if _ha_stream else {
                    "connected": False, "healthy": False,
                    "note": "stream not started"}
                # The remote door's state rides along (register 351): open,
                # or what it is waiting for, in words \u2014 Pro's Systems page
                # prints it beside the Core version.
                try:
                    _dr = _door.state(_client, _door_installed or None)
                except Exception as _de:  # noqa: BLE001
                    _dr = {"state": "unreachable",
                           "words": "Remote door \u2014 can't tell yet; the box isn't answering.",
                           "reason": str(_de)[:160]}
                # Core's own vital signs (plan item 2, G-44): when each
                # subsystem last completed a pass, and whether it is blind —
                # so "nothing reported" can never be read as "all clear".
                try:
                    from proos import vitals as _vt
                    _vit = _vt.read()
                except Exception as _ve:  # noqa: BLE001
                    _vit = {"error": str(_ve)[:160]}
                # WHAT THE BOX SERVES (5 Oct 2026): the page builds read from www/,
                # so Pro can show Core and both pages on one row, from the box.
                try:
                    _drv = _drivers.state(_ws_call) if _drivers is not None else {"error": "drivers module unavailable"}
                except Exception as _dre:  # noqa: BLE001
                    _drv = {"error": str(_dre)[:160]}
                try:
                    _apps = provision.served_builds()
                except Exception as _ae:  # noqa: BLE001
                    _apps = {"error": str(_ae)[:160]}
                # 5 Oct 2026: unsigned callers (sign-in screens, waiting screens,
                # the door knock) get the ping only; the box's internals — door,
                # stream, vitals, served builds — need a sign-in.
                if getattr(self, "_user", None) is None and auth is not None and auth.REQUIRE:
                    return self._send(200, {"ok": True, "home_id": _client.home_id,
                                            "state_version": _state_version,
                                            "version": CORE_VERSION})
                return self._send(200, {"ok": True, "home_id": _client.home_id,
                                        "state_version": _state_version,
                                        "version": CORE_VERSION,
                                        "apps": _apps,
                                        "awareness": _aw,
                                        "ha_stream": _hs,
                                        "door": _dr,
                                        "drivers": _drv,
                                        "vitals": _vit})
            if parts == ["events"]:
                qs = parse_qs(urlparse(self.path).query)
                device = (qs.get("device", [""])[0]).strip() or ("anon-%x" % int(time.time() * 1000))
                name = (qs.get("name", [""])[0]).strip()
                with _dash_lock:
                    c = _dash_get(device, name)
                    c["last_seen"] = time.time()
                    q = c["q"]
                    cur = _dash_pub_version
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                try:
                    self.wfile.write(("event: hello\ndata: %d\n\n" % cur).encode())
                    self.wfile.flush()
                    while True:
                        try:
                            v = q.get(timeout=20)
                            if isinstance(v, tuple) and len(v) == 2:
                                self.wfile.write(("event: %s\ndata: %s\n\n"
                                                  % v).encode())
                            else:
                                self.wfile.write(("event: refresh\ndata: %d\n\n" % v).encode())
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        with _dash_lock:
                            cc = _dash_clients.get(device)
                            if cc is not None:
                                cc["last_seen"] = time.time()
                except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
                    pass
                return
            if parts == ["devices", "powerlog"]:
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                # Power timeline (spec 2 Aug): every on/off of a media device, each with the cause the PLATFORM
                # recorded for it (1324: a person, an app on the box, an automation, the device itself, or no
                # record) — awareness at a glance; the pattern speaks for itself, nothing judges.
                qs = parse_qs(urlparse(self.path).query)
                ent = (qs.get("entity", [""])[0]).strip()
                if not ent:
                    return self._send(400, {"error": "entity required"})
                try:
                    hrs = float(qs.get("hours", ["48"])[0])
                except Exception:                                # noqa: BLE001
                    hrs = 48.0
                try:
                    from proos import powerlog as _plog
                    return self._send(200, _plog.fetch_log(
                        _client, project.load, ent, min(hrs, 240.0), ws_read=_ws_call))   # 1324: who = the platform's record
                except Exception as e:                           # noqa: BLE001
                    return self._send(200, {"entity": ent, "log": [],
                                            "error": str(e)})
            if parts == ["dashboard", "clients"]:
                return self._send(200, _dash_snapshot())
            if parts == ["unifi", "poe", "ports"]:
                return self._send(200, {"ports": _unifi_poe_ports()})
            if parts == ["sweep"]:
                # THE FULL ASSIST SWEEP's last report (register 663) — installer reading.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                from proos import sweep as _sw
                rep = _sw.load_last() or {"state": "never_run"}
                rep = dict(rep, running=bool(_sw._running["on"]), schedule=_sw.load_cfg())
                return self._send(200, rep)
            if parts == ["network", "box"]:
                # THE BOX'S OWN NETWORK (plan item 12, T4; register 658): what the
                # Supervisor states — hostname, address, gateway, DNS, DHCP or
                # static — and each outside system Core talks to, reachable or
                # not and why (reach.py, register 437). Read every call, kept
                # nowhere. Installer reading, like the gear list beside it.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "The box's network is only readable on the ProOS box"})
                from proos import boxnet as _bn
                _systems = []
                for _modname in ("unifinet", "unifi"):
                    try:
                        _m = __import__("proos." + _modname, fromlist=["_REACH"])
                        _systems.append(_m._REACH.status())
                    except Exception:                            # noqa: BLE001
                        pass
                try:
                    _ni = _sv("GET", "/network/info") or {}
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": "The box did not say: %s" % e})
                try:
                    _hi = _sv("GET", "/host/info") or {}
                except Exception:                                # noqa: BLE001
                    _hi = {}
                _sum = _bn.summarise(_ni, _hi, _systems)
                try:                                     # 969z: a change waiting for Keep These Settings
                    from proos import netchange as _nc
                    _sum["pending"] = _nc.pending()
                except Exception:                        # noqa: BLE001
                    _sum["pending"] = None
                return self._send(200, _sum)
            if parts == ["network", "gear"]:
                u = getattr(self, "_user", None)
                # The switches and gateway of the house — the installer's
                # survey, not household reading (register 237). Only Pro
                # calls it.
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                # A-12 (Dave, 16 Aug 2026): "Why does it still say 5 to add?"
                # The five were his network switches and gateway. ProOS was
                # asking an installer to place infrastructure into rooms.
                #
                # The controller states what its gear IS — this serves that
                # list so the surfaces can stop offering it as room devices.
                # No controller, no list: ProOS claims nothing, and the tiles
                # behave exactly as they did before.
                out = {"available": False, "gear": []}
                try:
                    g = _controller_gear() or {}          # 691: the platform's gear
                    if g:
                        out = {"available": bool(g),
                               "gear": [{"mac": m, "name": v["name"],
                                         "type": v["type"]}
                                        for m, v in g.items()]}
                except Exception as e:                           # noqa: BLE001
                    out["why"] = str(e)[:160]
                return self._send(200, out)
            if parts == ["unifi", "net", "status"]:
                # 691: the platform's integration is the status; ProOS signs in nowhere.
                _g = _controller_gear() or {}
                return self._send(200, {"configured": _network_integration_present(),
                                        "source": "platform", "signs_in": False,
                                        "gear": len(_g),
                                        "online": sum(1 for v in _g.values() if v.get("online"))})
            if parts == ["unifi", "poe", "detect"]:
                ent = (parse_qs(urlparse(self.path).query).get("entity", [""])[0]).strip()
                if not ent:
                    return self._send(400, {"error": "entity required"})
                # 691: needs the controller's client table (which port a device is on);
                # the platform does not report it and ProOS no longer signs in.
                return self._send(200, {"entity": ent, "switch": None,
                                        "error": "the platform does not report which port a device is on"})
                try:
                    sw = _unifinet_mod.suggest_poe_switch(_unifinet, _client, ent)
                    return self._send(200, {"entity": ent, "switch": sw})
                except Exception as e:
                    return self._send(200, {"entity": ent, "switch": None, "error": str(e)})
            if parts == ["device_commands"]:
                ent = (parse_qs(urlparse(self.path).query).get("entity", [""])[0]).strip()
                if not ent:
                    return self._send(400, {"error": "entity required"})
                return self._send(200, _commands.device_commands(_client, ent))
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "activities":
                area = self._room(parts)
                ctrl = get_controller(area)
                # ONE list of truth = the room's STORED activity scripts (the exact same list
                # Pro shows). We overlay the controller's LIVE verdicts (keyed by script
                # entity_id) and hide the Display On helper (a Pro-only building block). A
                # room with no stored scripts yet (un-committed) falls back to the
                # controller's provisional discovery list so nothing breaks pre-commit.
                stored = []
                try:
                    if project:
                        stored = (project.activities_status(_client, project.load(), area).get("activities")) or []
                except Exception:
                    stored = []
                if stored:
                    vmap = {}
                    try:
                        for _a in ctrl.list_activities():
                            if _a.get("script"):
                                vmap[_a["script"]] = _a.get("verdict", "")
                    except Exception:
                        pass
                    acts = [{"key": a.get("key"), "label": a.get("label"),
                             "verdict": vmap.get(a.get("entity_id"), ""), "provisional": False,
                             "script": a.get("entity_id"), "source_eid": a.get("source_eid")}
                            for a in stored if a.get("kind") != "display_on"]
                else:
                    acts = ctrl.list_activities()
                return self._send(200, {"area": ctrl.area, "activities": acts})
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "prove":
                # The room proof, status/result: see POST for the run itself.
                room = unquote(parts[1])
                with _proof_lock:
                    st = _proof_runs.get(room)
                    if st and isinstance(st.get("asking"), dict):
                        # 1568: the question it is standing on — without the runner's own handles
                        st = dict(st, asking={k: v for k, v in st["asking"].items() if not k.startswith("_")})
                    elif st:
                        st = dict(st)
                return self._send(200, st or {"state": "never_run"})
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "fire_plan":
                # SINGLE SOURCE OF TRUTH for firing an activity: return the exact ordered
                # call_service steps (cancel the room's OTHER activities, then turn on the
                # target). The dashboard AND Pro's test-fire both execute THIS verbatim, so
                # they can never drift. Lean -- no live-state snapshot.
                area = self._room(parts)
                ctrl = get_controller(area)
                target = (parse_qs(urlparse(self.path).query).get("script", [""])[0]).strip()
                if not target:
                    return self._send(400, {"error": "script (target entity_id) required"})
                steps = None
                try:
                    if project:
                        steps = project.room_fire_plan(_client, project.load(), area, target)
                except Exception:
                    steps = None
                if steps is None:
                    steps = ctrl.fire_plan(target)
                return self._send(200, {"area": ctrl.area, "steps": steps})
            if len(parts) == 4 and parts[0] == "rooms" and parts[2] == "activities" and parts[3] == "expect":
                # REGISTER 1365 (motion 1, Dave 15 Nov 21:36/21:38): what this activity should leave each device in —
                # activitytest.expectations(), the room proof's own readings — grouped by device with its name, so the
                # dashboard ticks each device only when the platform reports it there. Read only.
                room = unquote(parts[1])
                target = (parse_qs(urlparse(self.path).query).get("script", [""])[0]).strip()
                if not target.startswith("script."):
                    return self._send(400, {"error": "script (the activity's script entity id) required"})
                try:
                    from proos import activitytest as _at_x, motion as _mx
                    cfg = _at_x.read_activity(_client, target)
                    rec = (project._resolve_rec(project.load(), room) or {}) if project else {}
                    disp = rec.get("display") if isinstance(rec.get("display"), str) else None
                    exp = _at_x.expectations(_client, cfg, disp)
                    names = {}
                    for c in exp:
                        e = c.get("entity_id")
                        if e and e not in names:
                            try:
                                names[e] = ((_client._req("GET", "/api/states/%s" % e) or {}).get("attributes")
                                            or {}).get("friendly_name")
                            except Exception:            # noqa: BLE001
                                names[e] = None
                    return self._send(200, {"script": target, "rows": _mx.activity_rows(exp, names)})
                except Exception as e:                   # noqa: BLE001
                    return self._send(200, {"script": target, "rows": [], "why": str(e)})
            if parts == ["scenes", "expect"]:
                # REGISTER 1365 (motion 10): what a scene sets each device to — the platform's own scene config, read
                # with Core's token — so the dashboard can show each room arrive. Read only.
                ent = (parse_qs(urlparse(self.path).query).get("entity", [""])[0]).strip()
                if not ent.startswith("scene."):
                    return self._send(400, {"error": "entity (a scene) required"})
                try:
                    from proos import motion as _mx
                    sid = ((_client._req("GET", "/api/states/%s" % ent) or {}).get("attributes") or {}).get("id")
                    if not sid:
                        return self._send(200, {"entity": ent, "entities": [], "why": "this scene has no stored set-up to read"})
                    cfg = _client._req("GET", "/api/config/scene/config/%s" % sid) or {}
                    out = _mx.scene_rows(cfg)
                    out["entity"] = ent
                    return self._send(200, out)
                except Exception as e:                   # noqa: BLE001
                    return self._send(200, {"entity": ent, "entities": [], "why": str(e)})
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "status":
                ctrl = get_controller(self._room(parts))
                return self._send(200, ctrl.status())
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "health":
                ctrl = get_controller(self._room(parts))
                return self._send(200, check_room(ctrl).to_dict())
            if parts == ["monitor"]:
                return self._send(200, {"rooms": _monitor.all() if _monitor else {}})
            if parts == ["watchers"]:
                return self._send(200, _one_answer(_watcher.report() if _watcher else
                                                   {"status": "ok", "summary": "Watcher not started", "items": []},
                                                   home_only=_project_caller(getattr(self, "_user", None)) is None))
            if parts == ["watchers", "recovery"]:
                # Current installer-assigned recovery overrides (smart-plug power-cycle
                # per device). pro.html reads this to render the recovery config UI.
                return self._send(200, {"overrides": _recovery_cfg_read()})
            if parts == ["watchers", "audit"]:
                # Full awareness/recovery history: every fault, resolve, recovery
                # attempt and outcome. Tech-gated.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                path = getattr(_watcher, "audit_path", "/data/watcher_audit.log") if _watcher else "/data/watcher_audit.log"
                lines = []
                try:
                    with open(path, encoding="utf-8") as fh:
                        rows = fh.readlines()[-300:]        # last 300 events
                    for ln in rows:
                        parts_ln = ln.rstrip("\n").split("\t")
                        if len(parts_ln) >= 3:
                            lines.append({"time": parts_ln[0], "entity": parts_ln[1],
                                          "event": parts_ln[2],
                                          "detail": parts_ln[3] if len(parts_ln) > 3 else ""})
                except FileNotFoundError:
                    pass
                except Exception as e:
                    return self._send(200, {"events": [], "error": str(e)})
                lines.reverse()                              # newest first
                return self._send(200, {"events": lines})
            if parts == ["watchers", "history"]:
                if getattr(self, "_user", None) is None:
                    return self._send(403, {"error": "authentication required"})
                # Homeowner-safe recovery history: the SAME events as /watchers/audit,
                # but readable by any authenticated resident (the homeowner dashboard
                # renders only the "handled" story, in plain language). require_auth
                # still applies, so tokenless callers are rejected; /watchers/audit
                # stays tech-gated for the raw installer/tech surface.
                path = getattr(_watcher, "audit_path", "/data/watcher_audit.log") if _watcher else "/data/watcher_audit.log"
                lines = []
                try:
                    with open(path, encoding="utf-8") as fh:
                        rows = fh.readlines()[-300:]        # last 300 events
                    for ln in rows:
                        parts_ln = ln.rstrip("\n").split("\t")
                        if len(parts_ln) >= 3:
                            lines.append({"time": parts_ln[0], "entity": parts_ln[1],
                                          "event": parts_ln[2],
                                          "detail": parts_ln[3] if len(parts_ln) > 3 else ""})
                except FileNotFoundError:
                    pass
                except Exception as e:
                    return self._send(200, {"events": [], "error": str(e)})
                lines.reverse()                              # newest first
                return self._send(200, {"events": lines})
            if parts == ["project"]:
                # The commissioning project (AV orchestration model). Tech/owner
                # see it whole; an installer sees it through the publish gate
                # (register 338). The dashboard consumes membership via the
                # mirrored HA labels, not this endpoint.
                u = getattr(self, "_user", None)
                if not _project_caller(u):
                    return self._send(403, {"error": "installer access required"})
                if project is None:
                    return self._send(503, {"error": "project module not loaded"})
                return self._send(200, _veil_for(u, project.load()))
            if parts == ["project", "unassigned"]:
                # AV devices HA discovered but that aren't in any area yet (the Stage-1 tray).
                u = getattr(self, "_user", None)
                if not _project_caller(u):
                    return self._send(403, {"error": "installer access required"})
                if project is None:
                    return self._send(503, {"error": "project module not loaded"})
                devs = project.unassigned(_client)
                if _project_caller(u) == "installer" and _visibility:
                    devs = _visibility.veil_devices(devs, _installer_gate())
                return self._send(200, {"devices": devs})
            if parts == ["project", "activities"]:
                u = getattr(self, "_user", None)
                if not _project_caller(u):
                    return self._send(403, {"error": "installer access required"})
                if project is None:
                    return self._send(503, {"error": "project module not loaded"})
                qs = parse_qs(urlparse(self.path).query)
                return self._send(200, project.activities_status(_client, project.load(), (qs.get("area", [""])[0])))
            if parts == ["rooms"]:
                # Diagnostic: exactly what Core sees for areas/rooms and how each
                # watch resolved. Reveals empty area registry or device area_ids.
                from proos import netmap
                areas = netmap.load_areas(client=_client)
                _e, devs, _en = netmap.load_registries(client=_client)
                named = [d for d in devs if (d.get("name_by_user") or d.get("name"))]
                with_area = [d for d in named if d.get("area_id")]
                sample = [{"name": d.get("name_by_user") or d.get("name"),
                           "area_id": d.get("area_id")} for d in named[:25]]
                watch_areas = [{"name": w["name"], "area": w.get("area")}
                               for w in (_watcher.watches if _watcher else [])]
                return self._send(200, {
                    "areas_loaded": len(areas),
                    "area_names": sorted(areas.values()),
                    "devices_named": len(named),
                    "devices_with_area_id": len(with_area),
                    "sample_devices": sample,
                    "watch_areas": watch_areas,
                })
            if parts == ["reachability"]:
                # 5 Oct 2026: every device's address is installer information.
                if _project_caller(getattr(self, "_user", None)) is None:
                    return self._send(403, {"error": "installer access required"})
                # The resolved second-signal map: auto-derived device IPs merged
                # under any manual config. Shows where each entity's signal came
                # from (config_entry / device_url / manual).
                # REGISTER 455: the rows are the specs the WATCHER uses — a
                # witness discovery bound to the watch itself (the device's own
                # connection sensor) belongs in this list, and used not to be.
                # A configured entity nothing watches is still listed, marked,
                # rather than quietly dropped.
                auto = (_cfg or {}).get("_reach_auto", {}) or {}
                manual = (_cfg or {}).get("_reach_manual", {}) or {}
                merged = (_cfg or {}).get("reachability", {}) or {}
                rows, seen = [], set()
                for r in (_watcher.reach_specs() if _watcher is not None else []):
                    spec = r.get("spec") or {}
                    seen.add(r["entity"])
                    src = (r["source"] if r["source"] == "device" else
                           "manual" if r["entity"] in manual else
                           "auto" if r["entity"] in auto else None)
                    rows.append({"entity": r["entity"], "name": r.get("name"),
                                 "source": src, "watched": True,
                                 "ip": spec.get("ip"), "sensor": spec.get("sensor"),
                                 "domain": spec.get("domain"), "via": spec.get("via"),
                                 "witness": bool(r["witness"])})
                for ent, spec in sorted(merged.items()):
                    if ent in seen:
                        continue
                    rows.append({"entity": ent, "name": None,
                                 "source": "manual" if ent in manual else "auto",
                                 "watched": False,
                                 "ip": spec.get("ip"), "sensor": spec.get("sensor"),
                                 "domain": spec.get("domain"), "via": spec.get("via"),
                                 "witness": bool(spec.get("sensor"))})
                rows.sort(key=lambda r: r["entity"])
                return self._send(200, {"auto": len(auto), "manual": len(manual),
                                        "total": len(merged),
                                        "watched": sum(1 for r in rows if r["watched"]),
                                        "witnesses": sum(1 for r in rows
                                                         if r["watched"] and r["witness"]),
                                        "items": rows})
            if parts == ["integrations"]:
                return self._send(200, _integrations_report())
            if parts == ["camera", "still"]:
                # REGISTER 1625 (Dave 1 Dec 2026, through ProOS Connect: "quite laggy ... camera streams"): a camera's still made
                # to fit a tile (proos/camstill.py). Read on his box: the platform's still is 939 KB and it will not shrink it;
                # Pro's tiles each ran a moving picture at about 2 MB a second. The installer's; never kept by the device.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                from proos import camstill as _cs
                _q = parse_qs(urlparse(self.path).query)
                try:
                    from proos import protectmedia as _pm
                    _shrink = _pm.shrink
                except Exception:                                # noqa: BLE001
                    _shrink = None
                try:
                    ctype, data = _cs.still(_platform_get_bytes, _shrink, (_q.get("e") or [""])[0],
                                            _cs.width((_q.get("w") or [None])[0]))
                except ValueError:
                    return self._send(400, {"error": "a camera is required"})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": "the camera did not answer: %s" % str(e)[:120]})
                return self._send_bytes(200, ctype, data, cache="no-store")
            if parts == ["nest", "link"]:
                # REGISTER 1627 (Dave 2 Dec 2026: Nest "that connects like the Control4 integration does where it just has
                # account linking"): where this home's Google Nest link stands (proos/nestlink.py). While a link is waiting
                # this asks ProOS Connect whether the person has finished at Google. Never the sign-in or a pass. The installer's.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                from proos import nestlink as _nl
                return self._send(200, _nl.poll())
            if parts == ["integrations", "addresses"]:
                # register 1618 (Dave 30 Nov 2026: an integration set up with an IP address shows it nowhere): where each
                # integration was told to find its device, read from the platform's own store — the address ONLY
                # (proos/entryaddress.py); the store's logins and keys never leave it. The installer's.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                try:
                    from proos import entryaddress as _ea
                    with open(_HA_STORAGE_ENTRIES) as f:
                        _st = json.load(f)
                    return self._send(200, {"ok": True, "addresses": _ea.report(_st)})
                except Exception as e:                           # noqa: BLE001
                    return self._send(200, {"ok": False, "reason": str(e)[:200], "addresses": {}})
            if parts == ["credentials"]:
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                # Central masked view of every stored service token. MA is bridged
                # from its own files; other services come from the unified store.
                services = [_ma_credential_status()]
                for s in _creds.status():
                    if s.get("service") != "music_assistant":
                        services.append(s)
                return self._send(200, {"services": services})
            if len(parts) == 2 and parts[0] == "credentials":
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                svc = parts[1]
                if svc == "music_assistant":
                    return self._send(200, _ma_credential_status())
                return self._send(200, _creds.status(svc))
            if parts == ["push", "config"]:
                u = getattr(self, "_user", None)
                # This returns the notification service's key id, team id and
                # topic (register 237). No app calls it; it is a servicing
                # read, and it belongs to the professional.
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                return self._send(200, _apns_config_status())
            if parts == ["notify", "devices"]:
                # REGISTER 1022: each device's notifications switch (off by default) and which devices are critical
                # (always notify). Pro's device page reads this.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                try:
                    _reg_ = _client.entity_registry() or []
                except Exception:                                # noqa: BLE001
                    _reg_ = []
                return self._send(200, {"on": _proactive_mod.device_optins() if _proactive_mod else {},
                                        "critical": sorted(_proactive_mod.critical_devices(_reg_)) if _proactive_mod else [],
                                        "recipients": sorted(_alert_recipients() or [])})
            if parts == ["people", "homeaway"]:
                # REGISTER 1358: each person's devices and Primary Device, and the home's radius. A tech or the owner
                # sees everyone; anyone else sees only themselves (the app's Coming and Going).
                u = getattr(self, "_user", None)
                if not (users and u):
                    return self._send(403, {"error": "sign in first"})
                from proos import presence as _pr
                persons, entries, trackers, states = _presence_read()
                ppl = _pr.people(persons, entries, trackers, states, _pr._load().get("primary") or {})
                if not (u.get("is_owner") or users.is_tech(u.get("id"))):
                    ppl = [x for x in ppl if x.get("user_id") == u.get("id")]
                for x in ppl:                                    # the app's Coming and Going finds its own person
                    x["me"] = x.get("user_id") == u.get("id")
                try:
                    z = (_client._req("GET", "/api/states/zone.home") or {}).get("attributes") or {}
                except Exception:  # noqa: BLE001
                    z = {}
                return self._send(200, {"people": ppl, "home": {"radius": z.get("radius"),
                                                                "set": bool(z.get("latitude"))}})
            if parts == ["push", "signins"]:
                # REGISTER 1354: every app signed in to this box as the platform holds it — which app, when it last
                # sent anything, which sign-ins share an alert channel and which one the last alert went to.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_owner") or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "tech access required"})
                return self._send(200, {"signins": _push_signins()})
            if parts == ["push", "status"]:
                # PLAN B1/D2 (L-9): what actually happened to the last alert for each
                # phone, keyed by the platform's notify service, so Pro can say which
                # phones receive alerts — and which registration has never answered.
                u = getattr(self, "_user", None)
                # REGISTER 1352 (Dave 15 Nov 11:00 "only for tech and developer NOT installer"): the alert test page reads
                # this — tech and developer (owner) only.
                if not (users and u and (u.get("is_owner") or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "tech access required"})
                st = push_status()
                names = _SweepReaders().phone_names()
                return self._send(200, {"phones": {svc: dict(st.get(nm) or {}, name=nm)
                                                   for svc, nm in names.items()}})
            if parts == ["music"]:
                rep = (_music.report() if _music else
                       {"status": "fault", "summary": "Music layer not started",
                        "loaded": False, "players": 0, "entities": 0})
                addon = _addon_state(MA_ADDON_SLUG)
                rep["addon"] = addon
                # Trust the Supervisor flag: a stopped server outranks a stale
                # 'loaded' (entities linger briefly after the server goes down).
                if addon not in ("started", "unknown") and rep.get("status") == "ok":
                    rep["status"] = "fault"
                    rep["summary"] = "Music server stopped"
                return self._send(200, rep)
            if parts == ["music", "inventory"]:
                return self._send(200, _ma.inventory())
            if parts == ["music", "admin-token"]:
                return self._send(200, {"set": bool(_load_ma_admin_token())})
            if (len(parts) == 4 and parts[:2] == ["music", "providers"]
                    and parts[3] == "oauth"):
                # Poll the OAuth relay job for a session (query: ?session_id=...).
                sid = (parse_qs(urlparse(self.path).query).get("session_id") or [None])[0]
                _oauth_reap()
                with _OAUTH_LOCK:
                    j = dict(_OAUTH_JOBS.get(sid) or {})
                if not j:
                    return self._send(404, {"status": "unknown"})
                return self._send(200, {"status": j.get("status"),
                                        "auth_url": j.get("auth_url"),
                                        "entries": j.get("entries"),
                                        "error": j.get("error")})
            if parts == ["music", "providers"]:
                # Each row carries its own playback health (register 127):
                # MA's `last_error` cannot see a revoked STREAMING credential
                # while the Web-API half still answers.
                return self._send(200, {"providers": _music_provider_health(
                    _ma.providers())})
            if parts == ["music", "players"]:
                return self._send(200, {"players": _ma.players()})
            if parts == ["music", "playlists"]:
                return self._send(200, {"playlists": _ma.playlists()})
            if parts == ["music", "recommendations"]:
                # The engine's OWN Discover feed (9 Aug). The dashboard used to
                # hand-roll this from library queries — different content to the
                # engine, and rows that stop playing when a service is re-linked.
                # Fail SOFT with the reason: a Discover page that can't load must
                # say so, never render tiles that do nothing when tapped.
                try:
                    return self._send(200, {"folders": _ma.recommendations()})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"folders": [], "error": str(e)})
            if parts == ["speaker", "apple-token"]:
                # Music design stage 4 (register 759): whether an Apple Music token is set, whose key,
                # and when it ends — never the token itself. Installer only.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner") or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                from proos import applemusic as _am
                return self._send(200, _am.status())
            # ── THE SPEAKER'S OWN MUSIC (music design stage 1, register 748) ──────────
            # Read through the speaker with the home's own accounts. Every signed-in
            # person may browse (music is a household power). A failure answers 502
            # with the speaker's or the service's own reason — never an empty page.
            if parts == ["speakers", "group", "volume"]:
                # REGISTER 1592 (stage 3 of 1588; Dave 29 Nov 2026 15:47: "isnt this handled by sonos … we are mirroring
                # what Sonos app does and using their control"): a group's OWN volume, read from the speaker's own group
                # control — never the rooms added up here. Household power, like the queue. A make with no group control
                # answers ok: False with the reason (200 — it is an answer, not a failure); a speaker that can't be
                # reached answers the same way, so the page never shows a guessed number.
                _qs = parse_qs(urlparse(self.path).query)
                _eid = (_qs.get("entity_id") or [""])[0]
                if not _eid.startswith("media_player."):
                    return self._send(400, {"error": "entity_id (a speaker) required"})
                try:
                    from proos import speakermusic as _spm0, speakergroup as _sg
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    return self._send(200, _sg.read(_sp))
                except Exception as e:                           # noqa: BLE001
                    return self._send(200, {"ok": False, "reason": str(e)[:200]})
            if parts == ["speakers", "music", "queue"]:
                # register 790: the speaker's own queue, read for the page (household power, like play)
                _qs = parse_qs(urlparse(self.path).query)
                _eid = (_qs.get("entity_id") or [""])[0]
                if not _eid.startswith("media_player."):
                    return self._send(400, {"error": "entity_id (a speaker) required"})
                try:
                    from proos import speakermusic as _spm0
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    return self._send(200, _spm.queue(_sp))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)[:300]})
            if parts == ["speakers", "music", "listing"]:
                # register 1821: everything the speaker lists for ONE service, and the documents that listing names —
                # a read, so the place a service's logo is served can be SEEN on the box before anything is built on it
                _qs = parse_qs(urlparse(self.path).query)
                _eid = (_qs.get("entity_id") or [""])[0]
                _sid = (_qs.get("service_id") or [""])[0]
                if not _eid.startswith("media_player.") or not _sid.isdigit():
                    return self._send(400, {"error": "entity_id (a speaker) and service_id (a number) required"})
                try:
                    from proos import speakermusic as _spm0
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    return self._send(200, _spm.service_listing(_sp, int(_sid)))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)[:300]})
            if parts in (["speakers", "apple", "me"], ["speakers", "apple", "developer-token"]):
                # register 843 (music design stage 7): this person's own Apple Music — whether they're signed in, and the
                # home's developer token for the ProOS app's one-time Apple sign-in (only while it is good). Signed-in people only.
                u = getattr(self, "_user", None)
                if not (u and u.get("id")):
                    return self._send(403, {"error": "sign in to ProOS first"})
                from proos import applemusic as _am
                if parts[2] == "me":
                    return self._send(200, _am.person_status(u.get("id")))
                tok = _am.developer_token()
                return self._send(200 if tok else 409, {"token": tok} if tok else
                                  {"error": "the home has no Apple Music token yet (Pro › Tech Tools › Assist)"})
            if parts == ["speakers", "music", "playlists"]:
                # register 828: the speaker's own playlists, and what this brand can do with them
                _qs = parse_qs(urlparse(self.path).query)
                _eid = (_qs.get("entity_id") or [""])[0]
                if not _eid.startswith("media_player."):
                    return self._send(400, {"error": "entity_id (a speaker) required"})
                try:
                    from proos import speakermusic as _spm0
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    return self._send(200, _spm.playlists(_sp))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)[:300]})
            if parts == ["speakers", "music", "searchall"]:
                # REGISTER 863: one search, every service the speaker has, grouped under each (like the Sonos app).
                _qs = parse_qs(urlparse(self.path).query)
                _eid = (_qs.get("entity_id") or [""])[0]
                _q = (_qs.get("q") or [""])[0]
                if not _eid.startswith("media_player."):
                    return self._send(400, {"error": "entity_id (a speaker) required"})
                if not _q.strip():
                    return self._send(400, {"error": "q required"})
                try:
                    from proos import musicsearch as _msr
                    from proos import speakermusic as _spm0
                    _who = (getattr(self, "_user", None) or {}).get("id")
                    with _spm0.as_person(_who):
                        return self._send(200, _msr.search_all(_client, _eid, _q))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)[:300]})
            if len(parts) == 3 and parts[:2] == ["speakers", "music"] and parts[2] in (
                    "services", "home", "open", "search"):
                _qs = parse_qs(urlparse(self.path).query)

                def _a(k, d=None):
                    return (_qs.get(k) or [d])[0]
                _eid = _a("entity_id") or ""
                if not _eid.startswith("media_player."):
                    return self._send(400, {"error": "entity_id (a speaker) required"})
                try:
                    # The brand's own road (Sonos or HEOS — stage 5): the service module chooses it
                    # from the platform's registry; both answer these calls in the same shapes.
                    from proos import speakermusic as _spm0
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    if parts[2] == "services":
                        return self._send(200, _spm.services(_sp))
                    _sid = _a("service_id")
                    if not _sid:
                        return self._send(400, {"error": "service_id required"})
                    _acct = _a("account")
                    _acct = int(_acct) if _acct not in (None, "") else None
                    _tz = _home_time_zone()
                    _who = (getattr(self, "_user", None) or {}).get("id")      # register 843: whose own Apple Music
                    if parts[2] == "home":
                        with _spm0.as_person(_who):
                            return self._send(200, _spm.home(_sp, int(_sid), _acct, _tz))
                    if parts[2] == "open":
                        if not _a("item"):
                            return self._send(400, {"error": "item required"})
                        with _spm0.as_person(_who):
                            return self._send(200, _spm.open_item(
                                _sp, int(_sid), _a("item"), _acct, _tz,
                                index=int(_a("index", "0") or 0), count=int(_a("count", "50") or 50)))
                    return self._send(200, _spm.search(_sp, int(_sid), _a("q") or "", _acct, _tz,
                                                       count=int(_a("count", "8") or 8)))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)[:300]})
            # ── Stage 1 Music Mirror: Core is the only music API ──────────────
            # (Audit 2026-08-09.) Each route hands the engine its own command and
            # renders what it returns — no hand-rolled shelves, no Home Assistant
            # in the music path. Every one FAILS SOFT with the engine's own
            # reason (502), never an empty page that looks fine and does nothing —
            # that silent swallow cost a day (register 35).
            if len(parts) == 3 and parts[:2] == ["music", "library"]:
                # A library page from the engine: GET /music/library/<type>?
                # limit&offset&order_by&search&favorite&provider — args ride
                # through unchanged. type is allowlisted inside _ma.library_items.
                try:
                    return self._send(200, {"items": _ma.library_items(
                        unquote(parts[2]), **_music_filters(self.path))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"items": [], "error": str(e)})
            if len(parts) == 3 and parts[:2] == ["music", "count"]:
                # How many items on a library page: GET /music/count/<type>.
                try:
                    return self._send(200, {"count": _ma.library_count(
                        unquote(parts[2]), **_music_filters(self.path))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"count": None, "error": str(e)})
            if parts == ["music", "item"]:
                # One item's full record: GET /music/item?media_type&item_id&provider.
                try:
                    return self._send(200, {"item": _ma.item(
                        **_music_filters(self.path))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"item": None, "error": str(e)})
            if parts == ["music", "item-by-uri"]:
                # One item resolved from its uri: GET /music/item-by-uri?uri=...
                try:
                    return self._send(200, {"item": _ma.item_by_uri(
                        **_music_filters(self.path))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"item": None, "error": str(e)})
            if parts == ["music", "recently-played"]:
                try:
                    return self._send(200, {"items": _ma.recently_played(
                        **_music_filters(self.path))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"items": [], "error": str(e)})
            if parts == ["music", "recently-added"]:
                try:
                    return self._send(200, {"items": _ma.recently_added(
                        **_music_filters(self.path))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"items": [], "error": str(e)})
            if parts == ["music", "in-progress"]:
                try:
                    return self._send(200, {"items": _ma.in_progress(
                        **_music_filters(self.path))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"items": [], "error": str(e)})
            if parts == ["music", "order"]:
                # STAGE 6 (register 896): the home's service order and the services its speakers have
                return self._send(200, _music_order_read())
            if parts == ["music", "search"]:
                # Cross-provider search, the engine's own music/search. GET
                # /music/search?q=...&limit=...&types=artist,album,track,...
                # (types omitted = all). Fails soft with the engine's reason.
                _qs = parse_qs(urlparse(self.path).query)
                _q = (_qs.get("q") or [""])[0]
                try:
                    _lim = int((_qs.get("limit") or ["8"])[0])
                except (TypeError, ValueError):
                    _lim = 8
                _types = [t for t in (_qs.get("types") or [""])[0].split(",") if t]
                try:
                    return self._send(200, {"results": _ma.search(
                        _q, media_types=(_types or None), limit=_lim)})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"results": {}, "error": str(e)})
            if len(parts) == 3 and parts[:2] == ["music", "genres"]:
                # Stage 6: read one genre command (music/genres/<cmd>). Reads only
                # here — library_items, count, media_counts, exclusions, scanner
                # status. Curator WRITES are the POST route below. Fails soft.
                _cmd = unquote(parts[2])
                if _cmd not in _ma.GENRE_READS:
                    return self._send(404, {"error": "unknown genre read: %s" % _cmd})
                try:
                    return self._send(200, {"result": _ma.genre(
                        _cmd, **_music_filters(self.path))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"result": None, "error": str(e)})
            if parts == ["music", "item-children"]:
                # What is INSIDE an album / artist / playlist / podcast. Browse
                # walks the provider tree and cannot open a library item, so this
                # asks the engine's own per-type commands (see ma.item_children).
                _qs = parse_qs(urlparse(self.path).query)
                _mt = (_qs.get("media_type") or [""])[0]
                _id = (_qs.get("item_id") or [""])[0]
                _pv = (_qs.get("provider") or ["library"])[0]
                if not _mt or not _id:
                    return self._send(400, {"error": "media_type and item_id required"})
                try:
                    return self._send(200, _ma.item_children(_mt, _id, _pv))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"tracks": [], "albums": [],
                                            "error": str(e)})
            if parts == ["music", "users"]:
                # Engine logins and their roles. INSTALLER-ONLY: these accounts
                # can reconfigure the music engine, so a resident never sees the
                # list, let alone changes it.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                try:
                    return self._send(200, {"users": _ma.users()})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"users": [], "error": str(e)})
            if parts == ["music", "about"]:
                # What the engine says about itself, for the About panel.
                try:
                    return self._send(200, _ma.server_info())
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)})
            if parts == ["music", "art"]:
                # THE ENGINE'S OWN ARTWORK, served through Core. Genre tiles
                # (and any builtin image) come back as a RELATIVE path plus a
                # provider — "genres/dance.svg", provider "builtin" — which only
                # the engine's image proxy can resolve. The dashboard must never
                # need the engine's host or port (and could not reach :8095 over
                # remote access anyway), so Core fetches and returns the bytes.
                _qs = parse_qs(urlparse(self.path).query)
                _p = (_qs.get("path") or [""])[0]
                _prov = (_qs.get("provider") or ["builtin"])[0]
                _size = (_qs.get("size") or ["0"])[0]
                if not _p:
                    return self._send(400, {"error": "path required"})
                conn = _load_ma_conn()
                if not conn or not conn[0]:
                    return self._send(503, {"error": "Music not connected"})
                url = ("http://%s:%s/imageproxy?path=%s&provider=%s&size=%s"
                       % (conn[0], conn[1], quote(_p, safe=""),
                          quote(_prov, safe=""), quote(str(_size), safe="")))
                try:
                    with urllib.request.urlopen(url, timeout=15) as r:
                        blob = r.read()
                        ctype = r.headers.get("Content-Type") or "image/png"
                    return self._send_bytes(200, ctype, blob)
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)})
            if parts == ["music", "genre-picks"]:
                # The genres this home offers (None = never curated → show all).
                return self._send(200, {"genres": mastore.load_genres()})
            if parts == ["music", "genre-content"]:
                # What is actually IN a genre, grouped from the engine's own
                # per-item genre words — the engine files nothing against its
                # genre taxonomy on 2.9.5 (see ma.genre_content).
                _qs = parse_qs(urlparse(self.path).query)
                _g = (_qs.get("genre") or [""])[0]
                if not _g:
                    return self._send(400, {"error": "genre required"})
                try:
                    _lim = int((_qs.get("limit") or ["300"])[0])
                except (TypeError, ValueError):
                    _lim = 300
                try:
                    return self._send(200, _ma.genre_content(_g, limit=_lim))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"tracks": [], "albums": [],
                                            "artists": [], "error": str(e)})
            if parts == ["music", "pairing", "ensure"]:
                # On-demand run of the pairing-admin CHECK (register 25; a
                # read-back on the platform's own link since register 445).
                try:
                    out = _ma.pairing_admin()
                    return self._send(200, out)
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)})
            if len(parts) == 3 and parts[:2] == ["music", "queue"]:
                # Full editable play queue for a player (queue_id == MA player_id).
                qid = unquote(parts[2])
                out = {"queue_id": qid, "items": _ma.queue_items(qid)}
                try:
                    out["current_index"] = (_ma.queue_get(qid) or {}).get("current_index")
                except Exception:
                    pass
                return self._send(200, out)
            if parts == ["music", "status"]:
                # Connection state for ProHost — never returns the token itself.
                conn = _load_ma_conn()
                return self._send(200, {
                    "connected": bool(conn),
                    "host": conn[0] if conn else None,
                })
            if parts == ["music", "events", "recent"]:
                # THE ENGINE'S EVENTS, READ BEFORE BUILT-ON (Stage 3
                # remainder build 4): the tap records the push stream
                # VERBATIM so its consumer is designed from what the engine
                # actually says on this box, never from documentation
                # memory. Developer-gated; the first read starts the
                # listener; the snapshot's honesty fields (running,
                # connected, last_rx, dropped, truncated) make silence,
                # cuts and gaps all visible.
                u = getattr(self, "_user", None)
                if not (u and u.get("is_owner")):
                    return self._send(403, {"error": "developer access required"})
                global _ma_tap
                if _ma_tap is None:
                    from proos import ma_tap as _mt
                    _ma_tap = _mt.MaTap(_ma_conn)
                _ma_tap.start()
                q = parse_qs(urlparse(self.path).query)
                try:
                    lim = max(1, min(200, int((q.get("limit") or ["100"])[0])))
                except ValueError:
                    lim = 100
                return self._send(200, _ma_tap.snapshot(lim))
            if parts == ["music", "speakers"]:
                # The curated room-speaker allowlist (None = not curated yet).
                # VALIDATED against the live engine (register 134): ids minted
                # by a PREVIOUS MA instance are dropped and the repair is
                # persisted, so a stale list can never silently filter the
                # wrong speakers after a remove/re-add. Unknown is not zero —
                # if the engine cannot be asked, the list is returned untouched.
                try:
                    live = [p.get("player_id") for p in (_ma.players() or [])
                            if p.get("player_id")]
                except Exception:                                # noqa: BLE001
                    live = None                                  # engine down
                kept, dropped = mastore.validate_speakers(live)
                if dropped:
                    print("  MA · dropped %d curated speaker(s) the engine no "
                          "longer knows: %s" % (len(dropped), ", ".join(dropped)),
                          flush=True)
                return self._send(200, {"player_ids": kept, "dropped": dropped})
            if parts == ["backups"]:
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "Backups are only available on the ProOS box"})
                return self._send(200, _sv("GET", "/backups"))
            if parts == ["backups", "config"]:
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                try:
                    return self._send(200, _platform_backup_cfg())
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": "The box did not say its backup schedule: %s" % e})
            if len(parts) == 3 and parts[0] == "backups" and parts[2] == "download":
                # The tar contains HA's auth store — the single most
                # sensitive read in the product (access audit C4).
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                return self._stream_download(parts[1])
            if parts == ["users"]:
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                if not users:
                    return self._send(200, {"users": [], "can_manage": False})
                try:
                    return self._send(200, {"users": users.list_users(_ws_call), "can_manage": True})
                except Exception as e:
                    return self._send(200, {"users": [], "can_manage": False, "error": str(e)})
            if parts == ["provision"]:
                return self._send(200, provision.provision_status() if provision else {"provisioned": False})
            if parts == ["panel", "setup"]:
                # register 940: where the wall panel's own set-up has got to — each step ok or its error, in words
                try:
                    from proos import panelsetup as _panelsetup
                    return self._send(200, dict(_panelsetup.status(), panel=bool(_opt("panel", False))))
                except Exception as e:  # noqa: BLE001
                    return self._send(200, {"panel": bool(_opt("panel", False)), "error": str(e)})
            if parts == ["navconfig"]:
                # install_id rides along so clients can detect the factory-reset
                # boundary (see _install_id). navconfig.save() whitelists keys,
                # so a round-tripped POST can never persist it into the store.
                _nc = navconfig.load(_live_areas()) if navconfig else {}
                _nc["install_id"] = _install_id()
                return self._send(200, _nc)
            if parts == ["navcaps"]:
                return self._send(200, navconfig.load_caps(_live_areas()) if navconfig else {})
            if parts == ["weather", "status"]:
                # 970a: what the last weather pass found — created, current, moved, skipped (no location) or the
                # platform's own refusal, word for word
                return self._send(200, _WEATHER_STD.get("last") or {"pending": "the first weather pass runs 30 s after start"})
            if parts == ["matterhub"]:
                # 1330 (plan item 24): the Matter Hub (Google and Alexa) — installed? running? its bridges, read from it.
                if _project_caller(getattr(self, "_user", None)) is None:
                    return self._send(403, {"error": "installer access required"})
                from proos import matterhub as _mh
                from proos import platformaddr as _pa
                try:
                    return self._send(200, _mh.status(_mh.Hub(_sv, _pa.base)))
                except Exception as e:                               # noqa: BLE001
                    return self._send(502, {"error": "the Matter Hub did not answer: %s" % str(e)[:160]})
            if parts == ["triggers"]:
                # 1328 (plan F23): the box's Outside Triggers, each with its two addresses, and what one may start.
                if _project_caller(getattr(self, "_user", None)) is None:
                    return self._send(403, {"error": "installer access required"})
                from proos import triggers as _trg
                try:
                    from proos import platformdoor as _pdm
                    _home = _pdm.want_url(_sv("GET", "/network/info") or {})
                except Exception:                                    # noqa: BLE001
                    _home = None
                try:
                    from proos import connecttunnel as _ctm
                    _rr = _ctm.reading()
                    _away = _rr.get("app_url") if _rr.get("line") == "open" else None
                except Exception:                                    # noqa: BLE001
                    _away = None
                _items = _trg.listing(_client)
                for _t in _items:
                    _t["addresses"] = _trg.addresses(_t.get("webhook_id") or "", _home, _away)
                _targets = []
                for _st in (_client._req("GET", "/api/states") or []):
                    _e = _st.get("entity_id") or ""
                    if _e.split(".", 1)[0] in _trg.TARGET_DOMAINS:
                        _targets.append({"entity_id": _e, "name": (_st.get("attributes") or {}).get("friendly_name") or _e})
                _targets.sort(key=lambda x: (x["entity_id"].split(".")[0] != "script", x["name"].lower()))
                return self._send(200, {"triggers": _items, "targets": _targets, "home": _home, "away": _away})
            if parts == ["connect", "address"]:
                # 969x (Dave, 14:16: test in the TestFlight app, not a web login). The home's app address on ProOS
                # Connect while its line is allowed — what the app uses away from home — read from Connect's own last
                # answer to this box; null when there is none. Any signed-in person of this home may ask.
                if getattr(self, "_user", None) is None:
                    return self._send(401, {"error": "sign in required"})
                try:
                    from proos import connecttunnel as _ctm
                    _r = _ctm.reading()
                    return self._send(200, {"away": _r.get("app_url") if _r.get("line") == "open" else None,
                                            "line": _r.get("line")})
                except Exception as e:                           # noqa: BLE001
                    return self._send(200, {"away": None, "line": "unknown", "why": str(e)[:100]})
            if len(parts) == 2 and parts[0] == "photo" and _PHOTO_PATH.match("photo/" + parts[1]):
                # 969w: a room photo made to fit a screen (see _room_photo). An image id names one upload for good, so the
                # phone may keep it.
                try:
                    _w = int((parse_qs(urlparse(self.path).query).get("w") or ["1280"])[0])
                except Exception:                                    # noqa: BLE001
                    _w = 1280
                _w = min(2560, max(320, _w))
                try:
                    ctype, data = _room_photo(parts[1], _w)
                except Exception as e:                               # noqa: BLE001
                    return self._send(502, {"error": "the photo could not be read from the platform: %s" % str(e)[:120]})
                return self._send_bytes(200, ctype, data, cache="public, max-age=2592000, immutable")
            if parts[:1] == ["remote"] or parts == ["remotes"]:
                return self._remote_get(parts, parse_qs(urlparse(self.path).query))
            if parts == ["layouts"]:
                # REGISTER 960: a screen's dashboard layout, page by page — its own if it has one, else its kind's
                # home default. ?kind=phone|tablet|panel&screen=<device id>. ?summary=1 lists what the box holds.
                if not _layouts:
                    return self._send(200, {"kind": "", "screen": "", "pages": {}, "scopes": {}, "default": {}})
                _q = parse_qs(urlparse(self.path).query)
                if (_q.get("summary") or [""])[0]:
                    return self._send(200, _layouts.summary())
                _layouts.seen((_q.get("screen") or [""])[0])   # 964: a screen asking for its layout is a screen that is on
                return self._send(200, _layouts.resolve((_q.get("kind") or [""])[0], (_q.get("screen") or [""])[0]))
            if parts == ["panels", "shot"]:
                # REGISTER 963: a NEW picture of one wall panel's screen, taken now (Pro asks each time its page opens).
                # Installer only. Answers the JPEG, or JSON {why} saying why there is no picture - never an old one.
                _u = getattr(self, "_user", None)
                if not (_u and _u.get("is_admin")):
                    return self._send(403, {"error": "installer access required"})
                _q = parse_qs(urlparse(self.path).query)
                try:
                    from proos import panelshot as _pshot
                    _rec = _layouts.screen((_q.get("screen") or [""])[0]) if _layouts else {}
                    _r = _pshot.take(_rec)
                except Exception as e:  # noqa: BLE001
                    _r = {"why": "The picture failed: %s" % str(e)[:160]}
                if _r.get("jpeg"):
                    return self._send_bytes(200, "image/jpeg", _r["jpeg"])
                return self._send(200, {"why": _r.get("why") or "no picture"})
            if parts == ["room_order"]:
                # Dashboard room order for THIS screen: its device override if any,
                # else the home default, else nothing (natural order). Homeowner
                # preference — not admin-gated.
                if not roomorder:
                    return self._send(200, {"order": [], "scope": "none", "default": []})
                dev = (parse_qs(urlparse(self.path).query).get("device") or [""])[0]
                return self._send(200, roomorder.resolve(dev))
            if parts == ["catalog"]:
                _cat = catalog.load() if catalog else {"integrations": {}}
                # 969c (Dave, 20 Oct 14:11: "still no drivers showing only Samsung TV … CoolAutomation, Shelly, Wiz, Ness
                # M1"): a driver this Core CARRIES is ProOS's own build, so it is certified here whatever the central
                # catalog last said — the catalog still called Shelly, Cool Automation, WiZ, Ness M1, LIFX, Sonos, Denon
                # and HEOS "native", and Pro lists a ProOS-registered driver only when it is certified (it keeps them
                # out of the general list), so they showed nowhere. What the box carries is the evidence.
                try:
                    if _drivers is not None:
                        _cat = dict(_cat); _ints = dict(_cat.get("integrations") or {})
                        for _dom, _dv in _drivers.shipped().items():
                            # register 1323: a driver Core carries but that has not passed on-box validation and Dave's
                            # approval carries a NOT_CERTIFIED file and is NOT called certified (Global Caché, built before
                            # a unit exists to prove it on). Removing the file is the certification.
                            if "NOT_CERTIFIED" in (_dv.get("files") or {}):
                                continue
                            _e = dict(_ints.get(_dom) or {}); _e["tier"] = "certified"; _e["proos_build"] = _dv.get("version") or ""
                            _ints[_dom] = _e
                        _cat["integrations"] = _ints
                except Exception:  # noqa: BLE001
                    pass
                return self._send(200, _cat)
            if parts == ["catalog", "published"]:
                return self._send(200, catalog.load_published() if catalog else [])
            if parts == ["assist", "memory"]:
                # WHAT PRO ASSIST REMEMBERS (register 428). Your own, always.
                # Somebody else's — a homeowner's, for the installer who is
                # asked "why does it keep doing X" — through the same door as
                # the Users page (installer+), read only.
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                q = parse_qs(urlparse(self.path).query)
                who = (q.get("user") or [""])[0].strip()
                if who and who != u.get("id"):
                    if not (u.get("is_admin") or u.get("is_owner")
                            or (users and users.is_tech(u.get("id")))):
                        return self._send(403, {"error": "installer access required"})
                return self._send(200, _assist.memory_view(who or u.get("id")))
            if parts == ["assist", "job"]:
                # WATCHING A TURN (register 466). Dave watched Assist build a
                # nightly schedule and was told three times that it had timed
                # out; it had not — the glass hung up at ninety seconds while
                # Core worked on, and each "keep going" started a rival turn,
                # which is how the box ended up with two 6pm automations. A
                # turn is a job now: this is how the glass follows one.
                # ?id= a particular turn; nothing, or ?session=, the turn this
                # session is on — which is what a reloaded page asks.
                # YOUR OWN ONLY. Not because a turn is a secret, but because a
                # job id is not an identity: the person who asked is the person
                # who may watch. No tier overrides that, and there is no writer
                # here — a turn cannot be cancelled, because Core cannot
                # un-turn-on a television.
                if _assistjobs is None:
                    return self._send(503, {"error": "assist jobs not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                q = parse_qs(urlparse(self.path).query)
                jid = (q.get("id") or [""])[0].strip()
                if jid:
                    got = _assistjobs.view(jid, user_id=u.get("id"))
                else:
                    got = _assistjobs.latest(u.get("id"),
                                             (q.get("session") or ["default"])[0])
                if not got:
                    # An unknown or expired turn is not an error to retry — it
                    # is an honest "there is nothing here", and the glass says
                    # so rather than spinning on it.
                    return self._send(200, {"job": None, "state": "unknown"})
                return self._send(200, got)
            if parts == ["assist", "history"]:
                # THE CONVERSATION ITSELF (register 464). Dave, 15 Sep 2026:
                # he read a Dashboard conversation that gave far too much
                # detail, and there was no way to read it back — the file was
                # always written, nothing served it. Same door as
                # /assist/memory (register 428): your own always, somebody
                # else's for the installer who is asked "why does it keep
                # doing X". ?logins=1 lists which logins have one.
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                _pro = bool(u.get("is_admin") or u.get("is_owner")
                            or (users and users.is_tech(u.get("id"))))
                q = parse_qs(urlparse(self.path).query)
                if (q.get("logins") or [""])[0]:
                    if not _pro:
                        return self._send(403, {"error": "installer access required"})
                    return self._send(200, {"logins": _assist.history_logins()})
                who = (q.get("user") or [""])[0].strip()
                if who and who != u.get("id") and not _pro:
                    return self._send(403, {"error": "installer access required"})
                try:
                    lim = int((q.get("limit") or ["60"])[0])
                except Exception:
                    lim = 60
                before = (q.get("before") or [""])[0] or None
                return self._send(200, _assist.history_view(
                    who or u.get("id"), limit=lim, before=before,
                    query=(q.get("q") or [""])[0]))
            if parts == ["assist", "notes"]:
                # WHAT THE QUIET WRITER HAS KEPT (register 1756; the door's rule is register 1759, stage 5 — Dave 8 Dec
                # 19:41 "Is stage 5 a privacy issue?"). Your OWN notes and the HOUSE's. Nobody is handed another
                # person's notes, the installer included: Pro is told how many each person has, never what they say.
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                _pro = bool(u.get("is_admin") or u.get("is_owner")
                            or (users and users.is_tech(u.get("id"))))
                from proos import quietwriter as _qw
                out = dict(_qw.view(u.get("id")), waiting=_qw.pending_count())
                if _pro:
                    out.update(people=_qw.counts())
                return self._send(200, out)
            if parts == ["assist", "turns"]:
                # THE RECORD OF EVERY ASSIST TURN (register 1760, stage 6 of the memory plan): what was said, what
                # Assist was given, every tool with what was asked and what came back, what it said. It holds
                # everyone's words, so it is the installer's, like Heard. ?limit= ?before= ?user= ?q=
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                if not (u.get("is_admin") or u.get("is_owner") or (users and users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                q = parse_qs(urlparse(self.path).query)
                try:
                    lim = int((q.get("limit") or ["20"])[0])
                except Exception:
                    lim = 20
                from proos import turnrecord as _tr
                return self._send(200, _tr.view(limit=lim, before=(q.get("before") or [""])[0] or None,
                                                user=(q.get("user") or [""])[0].strip(), q=(q.get("q") or [""])[0]))
            if parts == ["assist", "heard"]:
                # HEARD (stage 5 of the planned build, 16 Oct 2026). Josh's
                # installer tunes by reading every sentence and how it was
                # interpreted; Pro › Diagnostics › Heard reads this. Every
                # login's turns since ?since= (default: the start of today),
                # each with the road the engine recorded when it ran. The
                # installer's door, as /assist/history?user= is.
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                if not (u.get("is_admin") or u.get("is_owner")
                        or (users and users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                q = parse_qs(urlparse(self.path).query)
                try:
                    since = float((q.get("since") or ["0"])[0] or 0)
                except Exception:
                    since = 0.0
                if since <= 0:
                    _now = datetime.datetime.now()
                    since = _now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                _names = {}
                try:
                    _names = {x.get("id"): x.get("name") for x in (users.list_users(_ws_call) if users else [])}
                except Exception:                                # noqa: BLE001
                    _names = {}
                return self._send(200, _assist.heard_view(since, names=_names))
            if parts == ["assist", "platform_tools"]:
                # 1325 (plan D17): the tools the platform's own AI is offered — Pro Assist's definitions, reads only
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                if not getattr(self, "_user", None):
                    return self._send(401, {"error": "sign in required"})
                return self._send(200, {"tools": _assist.platform_tools()})
            if parts == ["assist", "standing"]:
                # 1316: what Pro Assist has been asked, and what it now does as a standing instruction
                from proos import standing as _stnd
                return self._send(200, {"standing": _stnd.listing()})
            if parts == ["assist", "habits"]:
                # WHAT PRO ASSIST HAS LEARNED (register 1314): every room's patterns with the learning algorithm's
                # confidence and its four parts — computed fresh from the journal (?refresh=1) or the nightly file.
                # Installer and above; a reading only.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner") or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                from proos import habits as _hb, journal as _jn, usage as _us
                q = parse_qs(urlparse(self.path).query)
                if (q.get("refresh") or ["0"])[0] == "1":
                    return self._send(200, _hb.refresh(_jn, _us))
                return self._send(200, _hb.load() or {})
            if parts == ["assist", "suggestions"]:
                # PRO ASSIST NOTICED (register 431, stage H2). The offers the
                # nightly habits file supports, minus what this person has
                # already declined and what anyone answered. Any signed-in
                # login sees the open ones (the Dashboard card shows the
                # first); installer and above also get the answered list
                # with its evidence, for Pro. Reading only — a habit earns
                # an offer, never an act.
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                try:
                    from proos import habits as _hb, suggestions as _sg
                except Exception as e:                           # noqa: BLE001
                    return self._send(503, {"error": "suggestions unavailable: %s" % e})
                hd = _hb.load()
                try:
                    _an = {a.get("area_id"): a.get("name")
                           for a in (_client.area_registry() or [])}
                except Exception:                                # noqa: BLE001
                    _an = {}
                mem = _assist.memory_view(u.get("id"), recent=0)
                out = {"suggestions": _sg.pending(hd, _an, mem.get("declines") or []),
                       "computed_ts": hd.get("computed_ts"),
                       "rooms_seen": hd.get("rooms_seen", 0),
                       "rooms_with_habits": hd.get("rooms_with_habits", 0),
                       "note": "offers only — nothing here happens without a yes"}
                if (u.get("is_admin") or u.get("is_owner")
                        or (users and users.is_tech(u.get("id")))):
                    out["answered"] = _sg.answered(hd, _an)
                return self._send(200, out)
            if parts == ["assist", "realtime", "trace"]:
                # REGISTER 1154: the last Talk Live presses, as the phone wrote them down — owner/tech only.
                # REGISTER 1204 (Dave 4 Nov 17:12 "Go"): the installer's own sign-in reads it too, so the voice can be
                # looked into without changing who is signed in.
                u = getattr(self, "_user", None)
                if not (u and (u.get("is_owner") or u.get("is_admin") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "owner, installer or tech only"})
                return self._send(200, {"lines": list(globals().get("_RT_TRACE") or [])})
            if parts == ["assist", "realtime", "clips"]:
                # REGISTER 1204: the last three recordings of exactly what an app sent to the voice service — the
                # list, or one (?n=0 newest) as base64 WAV. Kept in memory only; owner, installer or tech.
                u = getattr(self, "_user", None)
                if not (u and (u.get("is_owner") or u.get("is_admin") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "owner, installer or tech only"})
                clips = list(globals().get("_RT_CLIPS") or [])[::-1]
                q = parse_qs(urlparse(self.path).query)
                if "n" in q:
                    try:
                        c = clips[int(q["n"][0])]
                    except Exception:                            # noqa: BLE001
                        return self._send(404, {"error": "no such recording"})
                    return self._send(200, {"at": c["at"], "who": c["who"], "seconds": c["seconds"],
                                            "wav_b64": __import__("base64").b64encode(c["wav"]).decode()})
                return self._send(200, {"clips": [{"n": i, "at": c["at"], "who": c["who"], "seconds": c["seconds"]}
                                                  for i, c in enumerate(clips)]})
            if parts == ["assist", "outcomes"]:
                # REGISTER 1179: how this person's own requests turned out (the rooms' verdicts), not yet said —
                # the conversation reads it while it is open and says each one; read once.
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                return self._send(200, {"outcomes": _outcome_mod.collect(u.get("id"))})
            if parts == ["assist", "realtime", "status"]:
                # REGISTER 1153: may THIS person talk Live? Every surface asks before its mic becomes Live.
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                from proos import realtime as _rts
                _ok, _why = (_rts.available_for(_assist.load_config(), u) if _assist else (False, "assist not loaded"))
                # 1288: and whether the microphone holds a conversation instead (Assist AI is Claude)
                _cv, _cvwhy = (_rts.conversation_for(_assist.load_config(), u) if _assist else (False, ""))
                # MIC-2054d: never a silent microphone — when Talk Live is not on, the reason goes to the log (once a
                # minute per person at most; the page asks whenever Assist opens)
                if not _ok:
                    _k = str(u.get("id"))
                    _nowl = time.time()
                    _lastl = globals().setdefault("_RT_WHY_LOGGED", {})
                    if _nowl - _lastl.get(_k, 0) > 60:
                        _lastl[_k] = _nowl
                        try:
                            from proos import connectkeys as _ckw
                            _pol = _ckw.policy()
                            _age = int(_nowl - float(_pol.get("read_at") or 0))
                            _held = sorted(k for k, v in (_pol.get("ready") or {}).items() if v)
                        except Exception:                        # noqa: BLE001
                            _age, _held = -1, []
                        print("  [assist] Talk Live did not start for %s: %s (Connect's settings read %s s ago; holds %s)"
                              % (str(u.get("name") or _k)[:24], _why, _age, ",".join(_held) or "nothing"), flush=True)
                return self._send(200, {"available": bool(_ok), "reason": _why, "conversation": bool(_cv),
                                        "engine": _rts.engine(_assist.load_config() if _assist else None)})   # MIC-2054
            if parts == ["assist", "realtime", "usage"]:
                # REGISTER 1151: the realtime voice's last seven days — sessions, minutes, tokens, estimated cost.
                u = getattr(self, "_user", None)
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "owner or tech only"})
                from proos import aiusage as _aiu
                _pr = {}
                try:
                    _acfg = (_assist.load_config() or {}) if _assist else {}
                    _pr = dict(_acfg.get("realtime_prices") or {})
                    _mp = _acfg.get("model_prices") or {}       # register 1162: the Assist models' prices, editable
                    if isinstance(_mp, dict):
                        _pr["models"] = {k: v for k, v in _mp.items() if isinstance(v, dict)}
                        if isinstance(_mp.get("web_search_per_call"), (int, float)):
                            _pr["web_search_per_call"] = _mp["web_search_per_call"]
                except Exception:                                # noqa: BLE001
                    _pr = {}
                return self._send(200, _aiu.summary(_pr if isinstance(_pr, dict) else {}))
            if parts == ["frontdoor", "only_proos"]:
                # REGISTER 1261: is the box hidden from every app but ProOS's? (the one quiet file — door build 6 reads it
                # for the announcements, the front door for sign-ins). Plus whether the door that reads it is running.
                from proos import door as _dr, frontdoor as _fd
                return self._send(200, {"only_proos": _fd.only_proos_on(_dr.HA_CONFIG, _dr.QUIET_FILE),
                                        "door_build": _dr.DOOR_BUILD})
            if parts == ["assist", "status"]:
                # any signed-in user may ask whether the AI assistant is on;
                # WHICH provider and model is the tech's business only
                # (register 425) — the same door as /assist/config.
                _u = getattr(self, "_user", None) or {}
                _full = bool(_u.get("is_owner") or (users and users.is_tech(_u.get("id"))))
                _st = _assist.status(full=_full) if _assist else {"enabled": False}
                if _assist is not None and _full:
                    _st = dict(_st, assist_open=bool(_assist.open_mode()))   # register 1258: everybody the same?
                return self._send(200, _st)
            if parts == ["assist", "connect"]:
                # REGISTER 1347: what Pro shows of ProOS Connect's keys — which ones Connect holds, its AI setting, and
                # this home's use this month (Connect's own count). Installer, owner, tech. Never a key.
                u = getattr(self, "_user", None) or {}
                if not (u.get("is_admin") or u.get("is_owner") or (users and users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                from proos import connectkeys as _ck
                _pol = _ck.refresh() or _ck.policy()
                _full = bool(u.get("is_owner") or (users and users.is_tech(u.get("id"))))
                out = {"reached": bool(_pol.get("read_at")), "ready": _pol.get("ready") or {},
                       "plan": _pol.get("plan") or "", "usage": _ck.usage()}
                try:                    # register 1348: this box on Connect — approved, waiting, or not reached
                    from proos import connectvoice as _cvs
                    _bs = _cvs.status()
                    out["box"] = {"status": _bs.get("status") or "", "box_id": _bs.get("box_id") or "",
                                  "why": _bs.get("why") or ""}
                except Exception as _e:                          # noqa: BLE001
                    out["box"] = {"status": "unreachable", "why": str(_e)[:120]}
                if _full:
                    out.update(provider=_pol.get("provider") or "", model=_pol.get("model") or "")
                return self._send(200, out)
            if parts == ["assist", "proof"]:
                # THE PROOF RUN (register 111). Dave: "I believe what I can
                # test." Every READ tool runs live, read-only BY CONSTRUCTION
                # (the guard refuses and records any write), and each answer
                # sits beside what the installer can check with their own
                # eyes. Installer/owner/tech only — it is a Pro instrument.
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not (u and (u.get("is_admin") or u.get("is_owner")
                               or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                uinfo = {"id": u.get("id"), "name": u.get("name"),
                         "is_admin": bool(u.get("is_admin")),
                         "is_owner": bool(u.get("is_owner")),
                         "tech": bool(users and users.is_tech(u.get("id")))}
                return self._send(200, _assist.proof_run(
                    _client, project, uinfo, ma=_ma,
                    awareness=_assist_awareness()))
            if len(parts) == 4 and parts[0] == "apps" and parts[1] == "art" and parts[2] == "tile":
                # THE tile pack: curated graphics shipped with the product plus
                # Tech Tools uploads, matched by slug/alias.
                if not _appart:
                    return self._send(404, {"error": "artwork unavailable"})
                # ?id=<package> lets the caller resolve by the device's own
                # immutable app id instead of whatever the app was named.
                pkg = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
                p = _appart.tile_path(re.sub(r"\.png$", "", parts[3]), package=pkg)
                if not p:
                    return self._send(404, {"error": "no artwork"})
                try:
                    with open(p, "rb") as fh:
                        data = fh.read()
                    # REGISTER 1106: each tile's own cache rule — a channel logo is asked about every time and answered
                    # "unchanged" only while it is the same, so a replaced logo shows at once; app tiles keep 5 minutes.
                    _slug = os.path.basename(p)[:-4]
                    _cc, _et = _appart.cache_for(_slug), _appart.tile_etag(data)
                    if _appart.etag_matches(_et, self.headers.get("If-None-Match") or ""):
                        self.send_response(304)
                        self.send_header("ETag", _et)
                        self.send_header("Cache-Control", _cc)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", _cc)
                    self.send_header("ETag", _et)
                    self.end_headers()
                    self.wfile.write(data)
                except Exception as e:  # noqa: BLE001
                    return self._send(500, {"error": str(e)})
                return
            if parts == ["androidtv", "apps"]:
                # Learn-apps panel: the box's saved list + the app open on screen.
                q = parse_qs(urlparse(self.path).query)
                eid = (q.get("entity_id") or [""])[0]
                entry_id, published = _atv_entry_for(eid)
                if not entry_id:
                    return self._send(400, {"error": "that device isn't an Android TV box"})
                live = {}
                try:
                    st = _client._req("GET", "/api/states/%s" % eid) or {}
                    at = st.get("attributes") or {}
                    live = {"app_id": at.get("app_id"), "app_name": at.get("app_name"),
                            "state": st.get("state")}
                except Exception:
                    live = {}
                # `apps` = the platform's own list for this box (its entry's
                # options, register 442). `on_air` says whether the integration
                # is actually publishing each one.
                known = _atv_apps_of(entry_id)
                return self._send(200, {
                    "entity_id": eid,
                    "apps": [{"id": k, "name": v, "on_air": v in published}
                             for k, v in sorted(known.items(), key=lambda kv: kv[1].lower())],
                    "published": sorted(published),
                    # Other Android boxes here, so Pro can offer to copy a
                    # list across instead of re-learning each one by hand.
                    "boxes": _atv_boxes(),
                    "live": live})
            if parts == ["apps", "identity"]:
                # Canonical app identity (spec 1 Aug): one app = one display
                # name + one tile on every surface. Flat alias->{name,slug}
                # map; dashboards resolve locally. Public read like tile art.
                if not _appart:
                    return self._send(200, {"identity": {}})
                try:
                    return self._send(200,
                                      {"identity": _appart.identity_table()})
                except Exception:                                # noqa: BLE001
                    return self._send(200, {"identity": {}})
            if parts == ["apps", "art", "list"]:
                # Tile manager (Pro -> Tech Tools). Tech/owner only.
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _appart:
                    return self._send(200, {"tiles": []})
                out = _appart.list_tiles()
                # Audit against the apps this home really has, so the manager
                # shows a finite list of files to supply instead of a guess.
                out["audit"] = _appart.audit(_site_app_names())
                # Plus every brand in the catalogue with no tile yet — filling
                # those in advance means a newly-installed app is never bare.
                out["catalogue_gaps"] = _appart.catalogue_gaps()
                # What this box was taught / what it retired. The manager needs
                # both to offer "Added here" as a filter and to show a retired
                # app as restorable rather than simply vanishing.
                out["brands"] = _appart.brands()
                out["removed"] = sorted(_appart.removed_brands())
                out["brandfetch"] = (_appart.client_id(_opt("brandfetch_client_id", "")) if _appart else (_opt("brandfetch_client_id", "") or "").strip())
                try:                                             # 1350: the mirror's own last word
                    from proos import tilesync as _ts
                    out["connect"] = _ts.status()
                except Exception:                                # noqa: BLE001
                    out["connect"] = {}
                return self._send(200, out)
            if parts == ["apps", "brands"]:
                # What this box knows locally + the Brandfetch client id, for
                # the brand picker. Both surfaces use this: Toolbox AND the
                # room page (an installer meets unknown apps mid-commission).
                #
                # The client id is PUBLIC BY DESIGN — Brandfetch require the
                # search call to be made from the user's browser with the id in
                # the query string — so handing it to an authenticated surface
                # is the intended pattern, not a credential leak. Search is
                # never proxied through Core: their guidelines require it live
                # from the browser, uncached.
                if not _appart:
                    return self._send(200, {"brands": {}, "removed": []})
                return self._send(200, {
                    "brands": _appart.brands(),
                    "removed": sorted(_appart.removed_brands()),
                    "brandfetch": (_appart.client_id(_opt("brandfetch_client_id", "")) if _appart else (_opt("brandfetch_client_id", "") or "").strip())})
            if parts in (["appletv", "search"], ["appletv", "title"], ["appletv", "nowplaying"], ["appletv", "episodes"], ["appletv", "episode"]):
                # REGISTER 1036 (Dave 27 Oct 15:49: the catalogue is "already on the Apple TV"): the Apple TV page's
                # Search reads Apple's own TV-app catalogue — titles and posters, then the apps that carry a title here
                # with the link that opens it. Read as Apple's web player reads it; an unreachable catalogue says so.
                from proos import atvcatalog as _atvcat
                _q = parse_qs(urlparse(self.path).query)
                if parts[1] == "search":
                    return self._send(200, _atvcat.search((_q.get("q") or [""])[0]))
                if parts[1] == "nowplaying":   # register 1037: episode facts and art, on an exact match only
                    _g = lambda k: ((_q.get(k) or [""])[0] or None)   # noqa: E731
                    return self._send(200, _atvcat.now_playing(_g("series") or "", _g("title") or "", _g("season"), _g("episode"), _g("kind")))
                if parts[1] == "episodes":   # register 1043: a series' seasons and episodes, as Apple lists them
                    return self._send(200, _atvcat.episodes((_q.get("id") or [""])[0]))
                if parts[1] == "episode":    # register 1043: one episode's own link in each app that carries it
                    return self._send(200, _atvcat.episode((_q.get("id") or [""])[0]))
                return self._send(200, _atvcat.title((_q.get("kind") or ["movie"])[0], (_q.get("id") or [""])[0]))
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "chain":
                # REGISTER 1751 — GET /rooms/<room>/chain: the room as built and how each part is known, for any
                # signed-in page (the cards, step 2) and for reading by hand. Read-only.
                return self._send(200, _assist_awareness()["room_chain"](parts[1]))
            if parts == ["rooms", "photos"]:
                # ONE list for room pictures (B3, 22 Aug 2026). The dashboard
                # kept its own ROOM_PHOTOS copy and the two disagreed; it now
                # matches rooms it discovered itself against THIS list — the
                # same collapse /scenes/photos got on 19 Aug. The default is
                # served too, taken as-is, never substituted with a local
                # guess on the glass.
                return self._send(200, {
                    "catalog": _roomart.catalog() if _roomart else [],
                    "default": _roomart.DEFAULT_PHOTO if _roomart else ""})
            if parts == ["scenes", "photos"]:
                # The dashboard reads the per-scene photo/name overrides + the
                # curated style catalog + whether AI generation is available.
                gen = bool(_assist and _assist._image_key(None)) if _assist else False
                # "default" and the catalog's keywords are served so the
                # dashboard can match a scene it discovered itself against THIS
                # list instead of keeping a second copy of the URLs (it did, and
                # both copies pointed at the same wrong photo — 19 Aug 2026).
                return self._send(200, {
                    "photos": _scenephotos.load() if _scenephotos else {},
                    "catalog": _scenephotos.catalog() if _scenephotos else [],
                    "default": _scenephotos.default_url() if _scenephotos else "",
                    "can_generate": gen})
            if len(parts) == 3 and parts[0] == "areas" and parts[2] == "devices":
                # Pro areas page: the room's controllable non-AV devices
                # (auto-discovered) with the installer's overlay (exclude / role /
                # name). Pro-only — it's a commissioning surface.
                u = self._user
                if not (u and (u.get("is_admin") or u.get("is_owner")
                               or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                if not _roomdevices:
                    return self._send(200, {"area_id": parts[1], "devices": []})
                _view = _roomdevices.discover(_client, parts[1])
                if _project_caller(u) == "installer" and _visibility:
                    # the same gate as the room's AV and the Integrations page (register 338)
                    _all = _view.get("devices") or []
                    _view["devices"] = _visibility.veil_devices(_all, _installer_gate())
                    _view["withheld"] = len(_all) - len(_view["devices"])
                return self._send(200, _view)
            if parts == ["widgets", "shared"]:
                # REGISTER 1766: the widgets added for ALL dashboards, for one page (?page=home | room_<area>). Every
                # screen brings them onto that page. Household surface, like the room's shortcuts.
                from proos import sharedwidgets as _sw
                return self._send(200, {"widgets": _sw.listed((parse_qs(urlparse(self.path).query).get("page") or [""])[0])})
            if len(parts) == 3 and parts[0] == "areas" and parts[2] == "appfavs":
                # House-wide app-shortcut favourites (spec 1 Aug): the list
                # every panel converges on. Homeowner surface, like /apps.
                # register 1045: the room's App Shortcuts ARE its favourites — Pro's list, in Pro's order
                if not _shortcuts:
                    return self._send(200, {"favourites": []})
                try:
                    _fold_old_favourites()
                except Exception:                                    # noqa: BLE001
                    pass
                return self._send(200, {"favourites": _shortcuts.as_favourites(parts[1])})
            if len(parts) == 3 and parts[0] == "areas" and parts[2] == "apps":
                # Dashboard quick-launch: the room's launchable apps and which
                # device(s) offer each. Any signed-in user (homeowner surface).
                if not (_appctl and project):
                    return self._send(200, {"area_id": parts[1], "apps": [], "devices": []})
                return self._send(200, _appctl.room_apps(_client, project, parts[1]))
            if parts == ["shortcuts", "catalogue"]:
                # The registry as a setup pick-list (icon + platforms per app).
                return self._send(200,
                                  {"apps": _shortcuts.catalogue() if _shortcuts else []})
            if parts == ["shortcuts", "support"]:
                # The brand-support matrix — what each platform can launch and how
                # proven it is. Shown in the setup UI's info tab; gaps stated.
                return self._send(200,
                                  _shortcuts.support_matrix() if _shortcuts
                                  else {"platforms": [], "apps": []})
            if parts == ["avr", "zones"]:
                # Brand-agnostic AVR zone detection for the room AV setup: given
                # the committed AV-switch entity (?entity=), the receiver's sibling
                # zones on the same HA device. has_zone False -> Pro guides the
                # installer to enable Zone 2 in the AVR integration's options.
                ent = (parse_qs(urlparse(self.path).query).get("entity") or [""])[0]
                if not _avrzones:
                    return self._send(200, {"avr": ent, "zones": [], "has_zone": False})
                res = _avrzones.zones_of(_client, ent)
                res["has_zone"] = any(z.get("likely_zone") for z in res.get("zones", []))
                return self._send(200, res)
            if len(parts) == 3 and parts[0] == "shortcuts" and parts[2] == "apps":
                # REGISTER 918: what ONE device in the room can run — its own synced list (see shortcuts.device_apps).
                # The add-a-shortcut list in Pro is this, per device, never the whole library.
                if not _shortcuts:
                    return self._send(200, {"apps": [], "note": "shortcuts unavailable"})
                tgt = ((parse_qs(urlparse(self.path).query).get("target") or [""])[0]).strip()
                if not tgt.startswith("media_player."):
                    return self._send(400, {"error": "target must be a media_player"})
                return self._send(200, _shortcuts.device_apps(_client, tgt, android_held=_atv_held(tgt)))
            # ── REGISTER 1059: CAST LINKS (read) ── any signed-in user: the Shield page asks which Cast player is its own
            if parts == ["cast_links"]:
                if not _castlinks:
                    return self._send(200, {"boxes": [], "cast_players": []})
                return self._send(200, _cast_devices())
            # ── REGISTER 1049: CHANNEL LISTS (read) ── any signed-in user; a dashboard asks for confirmed ones only
            if parts == ["channels"]:
                if not _channels:
                    return self._send(200, {"lists": [], "starts": [], "tuners": []})
                return self._send(200, {"lists": _channels.lists(), "starts": _channels.start_options(),
                                        "services": _channels.SERVICE_NAMES, "types": list(_channels.TYPES),
                                        "tuners": _channel_tuners()})
            if len(parts) == 2 and parts[0] == "channels":
                if not _channels:
                    return self._send(404, {"error": "channels unavailable"})
                q = parse_qs(urlparse(self.path).query)
                if (q.get("confirmed") or [""])[0] == "1":
                    return self._send(200, {"id": parts[1], "channels": _channels.confirmed(parts[1])})
                lst = _channels.get(parts[1])
                return self._send(200, lst) if lst else self._send(404, {"error": "No such list"})
            if len(parts) == 3 and parts[0] == "areas" and parts[2] == "inputs":
                # REGISTER 1057 (ruling 2, Dave 28 Oct 14:17): which box the room's COMMISSIONED record has on each of
                # the display's inputs — the only thing the TV page may borrow a picture from. Read-only; the record
                # is the truth; an uncommitted room answers committed false and the page borrows nothing.
                try:
                    proj = project.load()
                    rec = project._resolve_rec(proj, parts[1]) or {}
                except Exception:                                    # noqa: BLE001
                    rec = {}
                ins = rec.get("inputs") if isinstance(rec.get("inputs"), dict) else {}
                return self._send(200, {"area_id": parts[1], "committed": bool(rec.get("committed")), "display": rec.get("display") or "",
                                        "inputs": [{"input": v, "entity": k} for k, v in ins.items() if isinstance(v, str) and v]})
            if len(parts) == 3 and parts[0] == "areas" and parts[2] == "channels":
                # REGISTER 1051: the room's favourite channels. A dashboard gets only confirmed, shown ones; Pro
                # (?all=1) sees every saved favourite with its state.
                if not _channels:
                    return self._send(200, {"area_id": parts[1], "favourites": []})
                allq = (parse_qs(urlparse(self.path).query).get("all") or [""])[0] == "1"
                return self._send(200, {"area_id": parts[1], "favourites": _channels.favourites(parts[1], for_dashboard=not allq)})
            if len(parts) == 2 and parts[0] == "shortcuts":
                # A room's app shortcuts, in order. Homeowner surface — the
                # dashboard renders the widgets from this; any signed-in user.
                if not _shortcuts:
                    return self._send(200, {"area_id": parts[1], "shortcuts": []})
                return self._send(200, {"area_id": parts[1],
                                        "shortcuts": _shortcuts.room_offered(parts[1])})   # 1061
            if parts == ["whoami"]:
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(200, {"authenticated": False, "tier": None})
                is_tech = bool(users and users.is_tech(u.get("id")))
                # The four tiers — developer / tech / installer / homeowner —
                # from the one answer (users.tier, register 721). No users
                # module, no tier: the app's safe direction is the Dashboard.
                tier = users.tier(bool(u.get("is_owner")), bool(u.get("is_admin")), is_tech) if users else None
                eff = {}
                try:
                    if consent:
                        eff = consent.effective()
                except Exception:
                    eff = {}
                return self._send(200, {"authenticated": True, "id": u.get("id"),
                    "name": u.get("name"), "is_owner": bool(u.get("is_owner")),
                    "is_admin": bool(u.get("is_admin")), "tech": is_tech,
                    "must_change": bool(provision and provision.installer_must_change(u.get("id"))),
                    "tier": tier, "consent": eff})
            if parts == ["consent"]:
                return self._send(200, consent.status() if consent else {"state": {}, "effective": {}})
            if parts == ["terminal", "audit"]:
                u = getattr(self, "_user", None)
                if not (terminal and users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                return self._send(200, {"audit": terminal.audit_tail()})
            return self._send(404, {"error": "not found"})
        except MaUnavailable as e:
            _forget_ma_conn()          # register 439: proven no longer
            return self._send(503, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": str(e)})

    # Access audit 3 Aug — default-deny floor for ALL writes. Three classes:
    # OPEN (the two bootstrap paths), INSTALLER (fleet-configuration writes,
    # need an authenticated admin/tech/owner), HOUSEHOLD (everything else,
    # need any authenticated user — so an anonymous LAN device can no longer
    # write anything). Route bodies keep their own STRICTER gates (tech-only,
    # owner-only); this floor only ever adds, never loosens. Verified before
    # shipping: both PWAs attach their tokens to every :8770 call, and the
    # dashboard's homeowner writes (music, providers/oauth, scenes/photo,
    # room_order, navcaps, areas, assist) are all HOUSEHOLD class.
    _POST_OPEN = ("auth/login", "dashboard/ack",   # auth/claim left 16 Oct 2026 (register 902 — the sign-in QR is gone)
                  "remote/hello",   # a remote asking to join — it can only make a WAITING entry (register 969j)
                  "signin/check")   # the platform's ProOS sign-in program, with the box's sign-in key (register 970rr)
    _POST_INSTALLER = (
        "dashboard/publish", "sync", "provision/claim", "credentials/",
        "auth/qr",               # minting a homeowner sign-in code — reg 438
        # THE SLASH WAS THE HOLE (19 Aug 2026, register 237). "unifi/" does
        # not match a bare POST to /unifi, and "push/config" does not match a
        # bare POST to /push — startswith() needs the prefix to be present,
        # and a caller who simply omits the sub-path slips the whole floor.
        # Both bare forms are named explicitly; the sub-path prefixes stay.
        "push/config", "push", "homekit/", "unifi/", "unifi", "net/witnesses",
        "savant/",               # the Savant bridge switch — commissioning work, reg 630
        "knx/",                  # adding KNX, importing an ETS project, creating its devices — reg 1988
        "backups/new", "backups/config", "players/area",
        "watchers/rediscover", "music/admin-token",
        "music/install", "music/enabled", "music/connect", "music/setup",
        "project/heal",          # rebuilds a room record — commissioning work
        "apps/brands/",          # teaching/retiring an app — commissioning work
        "remotes",               # accepting, setting up or forgetting a ProOS Remote (register 969j)
        "network/",              # changing the box's own network ports, keeping or putting back (register 969z)
        "share/",                # sharing with another control system, and its MQTT login (register 1311)
    )
    # Homeowner actions that sit UNDER an installer prefix but are reads in
    # disguise — a POST only because they carry a body, not a config write.
    # A clip export is the homeowner watching their OWN footage (they can
    # already see the live feed and the event thumbnails), so it is HOUSEHOLD,
    # not commissioning. Exact-path allowlist: it exempts only these, every
    # other unifi/ write (config, setup, arm-profiles, poe…) stays installer.
    # 699/700: the clip export this exempted is gone (official API only); household talk lives under
    # protect/talk, outside the installer prefixes. The floor still consults this list.
    _POST_HOUSEHOLD = ()

    def do_POST(self):
        if self._front_door("POST"):
            return
        if not self._auth():
            return
        parts = [p for p in self.path.split("?")[0].strip("/").split("/") if p]
        _p = "/".join(parts)
        # The box relaying an alert (register 309): no login, but a body only
        # the box can produce. Verified here, once, and carried to the arm.
        self._box_push = None
        if parts in (["push"], ["push", "forget"]) and getattr(self, "_user", None) is None:
            _pb = self._body()
            _reg = _push_registration(_pb)
            if _reg is None:
                print("  push · refused: not a registered ProOS phone", flush=True)
                return self._send(403, {"errorMessage": "not a registered ProOS phone"})
            self._box_push = (_pb, _reg)
        if _p not in self._POST_OPEN and self._box_push is None:
            _u = getattr(self, "_user", None)
            if _u is None:
                return self._send(403, {"error": "authentication required"})
            if _p.startswith(self._POST_INSTALLER) and _p not in self._POST_HOUSEHOLD and not (
                    _u.get("is_admin") or _u.get("is_owner")
                    or (users and users.is_tech(_u.get("id")))):
                return self._send(403, {"error": "installer access required"})
        if _p == "signin/check":
            # 970rr — the platform's ProOS sign-in program: the box's own sign-in key, then Core asks Connect (or, with
            # Connect unreachable, its own one-way copy). The answer is yes/no and a display name — never why to the caller.
            from proos import accountsignin as _acs
            if not _acs.key_ok(self.headers.get(_acs.HEADER) or ""):
                return self._send(403, {"ok": False})
            _sb = self._body()
            _sr = _acs.check(_sb.get("u"), _sb.get("pw"))
            print("  accounts · ProOS sign-in %s: %s" % ("let in" if _sr.get("ok") else "refused",
                                                        _sr.get("by") or _sr.get("why")), flush=True)
            return self._send(200, {"ok": True, "name": _sr.get("name")} if _sr.get("ok") else {"ok": False})
        if _p in ("nest/link/start", "nest/unlink"):
            # REGISTER 1627 — "nest/link/start": Google's sign-in address for Pro to open (asked of ProOS Connect, which holds
            # ProOS's Google keys); "nest/unlink": this home's sign-in forgotten. The installer's.
            _nu = getattr(self, "_user", None)
            if not (users and _nu and (_nu.get("is_admin") or _nu.get("is_owner") or users.is_tech(_nu.get("id")))):
                return self._send(403, {"error": "installer access required"})
            from proos import nestlink as _nl
            return self._send(200, _nl.start() if _p == "nest/link/start" else _nl.unlink())
        if _p == "ui/stall":
            # 1116 — a DIAGNOSTIC: a page's own note of moments it stopped answering (proos/uistall.py). Any signed-in page.
            from proos import uistall as _uis
            return self._send(200, {"kept": _uis.record(self._body(), self.headers.get("User-Agent") or "")})
        try:
            # ── Avatar write-shim: the ONLY privileged step. The browser has
            # already uploaded the image to HA's native store and passes us the
            # served URL as JSON {"picture": "/api/image/serve/<id>/original"};
            # Core writes it onto the user's HA person over its owner connection
            # (person edits are admin-only, homeowners aren't). Empty/omitted
            # picture clears it. No image bytes pass through Core.
            # REGISTER 700: TWO-WAY TALK through Ubiquiti's official talkback session
            # (proos/protecttalk.py). Any signed-in member of the household may talk
            # through a camera the installer allowed Talk on (the curation's own word).
            # REGISTER 1705: ARM / DISARM ONE OF THE CONSOLE'S SECURITY PROFILES from the dashboard (Dave, 6 Dec 2026: "of
            # course Home owner is the only really using the feature"). Any signed-in member of the household; outside
            # the installer prefixes like Talk. Only a profile the console lists now is sent, and "confirmed" is the
            # console's own read-back (proos/unifi.external_arm). Who asked is written to the log.
            if parts[:2] == ["protect", "security"] and len(parts) == 4 and parts[3] in ("arm", "disarm"):
                from proos import unifi as _u
                try:
                    _who = (getattr(self, "_user", None) or {}).get("name") or (getattr(self, "_user", None) or {}).get("id") or "someone"
                    print("  unifi · %s asked from the dashboard by %s" % (parts[3], _who), flush=True)
                    return self._send(200, _u.external_arm(_u._get_client(_creds), parts[2], parts[3] == "arm"))
                except Exception as _e:                                        # noqa: BLE001
                    return self._send(200, {"ok": False, "why": str(_e)[:160]})
            if parts[:2] == ["protect", "talk"] and len(parts) == 4:
                from proos import protecttalk as _pt
                from proos import unifi as _u
                try:
                    if parts[3] == "start":
                        _cl = _u._get_client(_creds)
                        _cv = _u.curation_view(_cl)
                        _cam = next((c for c in (_cv.get("cameras") or []) if str(c.get("id")) == parts[2]), None)
                        if not _cam:
                            return self._send(404, {"error": "that camera is not on this home's Protect"})
                        if not _cam.get("talkback"):
                            return self._send(403, {"error": "Talk is not turned on for this camera"})
                        return self._send(200, _pt.start(_cl, parts[2]))
                    if parts[3] == "audio":
                        _pcm, _err = self._raw_body(limit=256 * 1024)
                        if _err and _pcm == b"" and "no recording" not in _err:
                            return self._send(413, {"error": _err})
                        _pt.audio(parts[2], _pcm)
                        return self._send(200, {"ok": True})
                    if parts[3] == "stop":
                        return self._send(200, {"ok": True, "stopped": _pt.stop(parts[2])})
                except _pt.TalkError as e:
                    return self._send(e.status, {"error": e.message})
                except _u.ProtectError as e:
                    return self._send(e.status, {"error": "the camera did not open a talk session: %s" % e.message})
                return self._send(404, {"error": "unknown talk route"})
            if parts in (["knx", "add"], ["knx", "import"], ["knx", "create"]):
                # register 1988: each one an installer's press in Pro
                if _knx_mod is None:
                    return self._send(503, {"error": "KNX is not in this Core"})
                body = self._body() or {}
                try:
                    out = _knx_add() if parts[1] == "add" else _knx_import(body) if parts[1] == "import" else _knx_create(body)
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"ok": False, "words": "The platform's KNX did not answer: %s" % str(e)[:200]})
                return self._send(200, out)
            if parts == ["savant", "map"]:
                # Pro's picker (register 635): {"zone", "area"?, "value"?, "target"?}
                body = self._body() or {}
                if _savantfeed_mod is None or not body.get("zone"):
                    return self._send(400, {"error": "zone required"})
                _savantfeed_mod.save_zone_map(body.get("zone"), body.get("area"),
                                              body.get("value"), body.get("target"))
                return self._send(200, _savant_status())
            if parts == ["assist", "standing", "forget"]:
                # 1316: forget one — its record and its platform automation
                from proos import standing as _stnd
                body = self._body() or {}
                return self._send(200, {"forgot": _stnd.forget(_client, str(body.get("id") or ""))})
            if parts == ["share", "config"]:
                # 1311: {"enabled": true|false} — writes or removes the platform automation that publishes.
                from proos import share as _share
                body = self._body() or {}
                try:
                    _share.enable(_client, bool(body.get("enabled")))
                except Exception as e:                           # noqa: BLE001
                    return self._send(409, {"error": str(e)})
                return self._send(200, _share.status(_client, _supervisor_req))
            if parts == ["share", "login"]:
                # 1311: the installer's login for the other system, typed by him in Pro and handed to Mosquitto's own
                # settings. The password is never logged, stored by Core, or sent back.
                from proos import share as _share
                body = self._body() or {}
                try:
                    _share.set_login(_supervisor_req, body.get("username"), body.get("password"))
                except Exception as e:                           # noqa: BLE001
                    return self._send(400, {"error": str(e)})
                return self._send(200, _share.status(_client, _supervisor_req))
            if parts == ["savant", "config"]:
                # Pro's switch (register 630): {"enabled": true|false}. Kept in
                # Core's own store; the feed opens or closes right now.
                body = self._body() or {}
                enabled = bool(body.get("enabled"))
                if _savantfeed_mod is None:
                    return self._send(503, {"error": "Savant feed not available"})
                _savantfeed_mod.save_config(enabled)
                if enabled:
                    _savant_start()
                else:
                    _savant_stop()
                return self._send(200, _savant_status())
            if parts == ["presence"]:
                # Multi-device presence beat: {"id","name","kind","section"}.
                # TTL-expired server-side; every beat fans out to all clients.
                if _journal_mod is None:
                    return self._send(503, {"error": "journal unavailable"})
                b = self._body() or {}
                return self._send(200, {"devices": _journal_mod.presence_beat(
                    b.get("id"), b.get("name"), b.get("kind"), b.get("section"))})
            if parts == ["health", "dismiss"]:
                # Manual clear (2 Aug): dismissal removes the card; if the
                # condition still exists the next scan re-opens it — nothing
                # can be suppressed, and the dismissal is journaled.
                if _healthmon_mod is None:
                    return self._send(503, {"error": "healthmon unavailable"})
                b = self._body() or {}
                # REGISTER 926 item 5: dismiss = ACKNOWLEDGED — the card stays, listed under Seen, quiet until its
                # reading changes; it clears only when its condition is gone.
                _did_ = (b.get("id") or "").strip()
                if _did_.startswith("sw-"):                    # a sweep card (969t)
                    from proos import sweep as _sw_
                    inc = _sw_.acknowledge(_did_)
                elif _did_.startswith("pf-"):                  # a platform card (1014)
                    from proos import platformfaults as _pf_
                    inc = _pf_.acknowledge(_did_)
                else:
                    inc = _healthmon_mod.dismiss(_did_)
                if inc is None:
                    return self._send(404, {"error": "no such incident"})
                return self._send(200, {"ok": True, "acknowledged": inc.get("id"),
                                        "note": "acknowledged — it stays quiet until something changes, "
                                                "and clears when the fault is gone"})
            if parts == ["health", "fix"]:
                # One-tap mechanical repair for an incident (reload only —
                # recommit/witness actions are navigation, handled by Pro).
                if _healthmon_mod is None:
                    return self._send(503, {"error": "healthmon unavailable"})
                b = self._body() or {}
                _iid_ = str(b.get("id") or "")
                # FAULT CLASSES, on the WRITE side too (Dave, 16 Aug). A
                # surface that declares itself the homeowner's may only repair
                # a home-class card. Honest about what this is: it prevents the
                # dashboard from ever acting on an installer incident by
                # accident or by a later refactor. It is NOT an access control
                # — anyone on the LAN can omit the field — and the real tier
                # gate for /health/* is finding G-7, still open.
                # 5 Oct 2026 (G-7 closed): a caller who is not an installer is held to
                # the home audience whatever the body says.
                if (_project_caller(getattr(self, "_user", None)) is None
                        or str(b.get("audience") or "").strip().lower()
                        == _healthmon_mod.AUD_HOME):
                    _inc = _healthmon_mod.get(_iid_)
                    if not _inc or _inc.get(
                            "audience", _healthmon_mod.AUD_INSTALLER) \
                            != _healthmon_mod.AUD_HOME:
                        return self._send(403, {"error": "that repair is not "
                                                "available from this surface"})
                # REGISTER 450 (Dave, 14 Sep 2026): a Health card's "reload"
                # repair — the Fix he pressed over and over on 13 Sep while
                # it read back nothing — hands the device to Assist instead.
                # Assist reads what was tried, the physical path, and acts
                # through the platform's controls; the card clears only when
                # the next scan finds the condition gone, as ever.
                if _iid_.startswith("sw-"):                    # a sweep card's button (969t)
                    _o_ = _sweep_fix(_iid_, b.get("action"))
                    return self._send(200 if not _o_.get("error") else 400, _o_)
                if _iid_.startswith("pf-"):                    # a platform card's button (1014)
                    _o_ = _platform_fault_fix(_iid_, b.get("action"))
                    return self._send(200 if not _o_.get("error") else 400, _o_)
                _inc0 = _healthmon_mod.get(_iid_) or {}
                _act0 = next((a for a in (_inc0.get("actions") or [])
                              if b.get("action") in (None, a.get("kind"))), None)
                if (_act0 and _act0.get("kind") == "reload" and _assist is not None
                        and (_act0.get("entity") or _inc0.get("subject"))):
                    _ent0 = _act0.get("entity") or _inc0.get("subject")
                    _res0 = _hand_to_assist(_ent0, reason=str(_inc0.get("title") or ""))
                    return self._send(200, {"ok": True, "did": "assist", "entity": _ent0,
                                            "cleared": bool(_res0.get("recovered")),
                                            "note": _res0.get("message"),
                                            "actions": _res0.get("actions")})
                out = _healthmon_mod.resolve_action(
                    _client, _iid_, b.get("action"))
                return self._send(200 if not out.get("error") else 400, out)
            if parts == ["music", "order"]:
                # STAGE 6 (register 896): Music Services › Service Order — which service a spoken "play X" tries first.
                # {order:[names…]}; [] clears it (then the add-on option, else streaming before radio). Installer access.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                if not isinstance(b.get("order"), list):
                    return self._send(400, {"error": "order must be a list of service names"})
                from proos import musicsearch as _msx
                saved = _msx.save_order(b.get("order"))
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit("site", "music_order", {"order": saved})
                    except Exception:                            # noqa: BLE001
                        pass
                return self._send(200, dict(_music_order_read(), ok=True))
            if parts == ["voice", "phrases"]:
                # STAGE 4 (register 894): a scene's or activity's trigger phrases. {entity_id, phrases:[…]} sets them —
                # written to the platform's own alias field (ProOS keeps no copy), every NEW phrase checked first (a room's
                # name, another thing's name or phrase is refused, as Josh refuses duplicates) — then the one phrases
                # automation is rewritten. {} alone just rewrites it. Installer access, like the voice choice.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                return self._send(*_voice_phrases_set(b.get("entity_id"), b.get("phrases")))
            if parts[:1] == ["network"] and len(parts) in (2, 3) and parts[1] in ("interface", "keep", "putback"):
                # 969z (Dave, 16:05): an installer changes a port — Automatic, Static or Off, its own DNS — through the
                # platform's network control, held for Keep These Settings (proos/netchange.py). Installer only (the
                # floor above, "network/").
                from proos import netchange as _nc

                def _nj(kind, data):
                    if _journal_mod is not None:
                        _journal_mod.emit("site", kind, dict(data, by=(getattr(self, "_user", None) or {}).get("name")))
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "The box's network can only be changed on the ProOS box"})
                try:
                    if parts[1] == "interface" and len(parts) == 3:
                        return self._send(200, _nc.apply(_sv, parts[2], self._body() or {}, _nj))
                    if parts[1] == "keep":
                        return self._send(200, _nc.keep(_nj))
                    if parts[1] == "putback":
                        return self._send(200, _nc.put_back(_sv, _nj, why="put back by the installer"))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                return self._send(404, {"error": "not found"})
            if parts == ["voice", "default"]:
                # The installer chooses the product's voice. An engine the
                # box doesn't have is refused (a choice must be a reading);
                # the change persists and is journaled to the site,
                # attributed to the verified caller.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                engines = _tts_engines()
                if b.get("engine") and b.get("engine") not in engines:
                    return self._send(400, {"error": "that engine is not on "
                                            "the box"})
                if b.get("engine") and str(b.get("engine")).startswith(NEVER_SPEAKS):
                    return self._send(400, {"error": "that engine never speaks "
                                            "for ProOS"})          # register 933
                vs = _voice_load()
                if "engine" in b:
                    if vs.get("engine") != (b.get("engine") or None):
                        vs.pop("language", None)      # a language belongs to an engine's voice
                    vs["engine"] = b.get("engine") or None
                if "voice" in b:
                    _voice = str(b.get("voice")) if b.get("voice") else None
                    vs["voice"] = _voice
                    vs.pop("language", None)
                    if _voice:
                        # A choice must be a reading: the voice is looked up on
                        # the engine and its LANGUAGE saved with it (register
                        # 345 — the engine applies a voice only when told the
                        # language too).
                        _vv, _vl, _why = _tts_voices(vs.get("engine") or _tts_engine())
                        if not any((v.get("voice_id") or v.get("id")) == _voice
                                   for v in _vv if isinstance(v, dict)):
                            return self._send(400, {"error": "that voice is not on "
                                                    "the engine"})
                        vs["language"] = _vl
                _voice_save(vs)
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit("site", "voice_default", {
                            "engine": vs.get("engine"),
                            "voice": vs.get("voice"),
                            "language": vs.get("language"),
                            "by": u.get("name") or u.get("id")})
                    except Exception:                            # noqa: BLE001
                        pass
                return self._send(200, {"ok": True, "engine": vs.get("engine"),
                                        "voice": vs.get("voice"),
                                        "language": vs.get("language")})
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "assist-voice":
                # The room's voice-reply toggle (Dave, 16 Aug): room
                # settings are the trade's — installer/tech/owner only.
                # The change persists on the room record and is journaled
                # to the room, attributed to the verified caller.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                proj = project.load() or {}
                rec, slug = None, parts[1]
                for key, r0 in (proj.get("areas") or {}).items():
                    if r0 and (key == parts[1] or r0.get("area_id") == parts[1]):
                        rec, slug = r0, (r0.get("area_id") or key)
                        break
                if not rec:
                    return self._send(404, {"error": "room not found"})
                rec["assist_voice"] = bool(b.get("enabled"))
                project.save(proj)
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit(slug, "assist_voice", {
                            "enabled": bool(b.get("enabled")),
                            "by": u.get("name") or u.get("id")})
                    except Exception:                            # noqa: BLE001
                        pass
                return self._send(200, {"ok": True,
                                        "enabled": rec["assist_voice"]})
            if parts in (["garage", "save"], ["garage", "remove"]):
                # GARAGE DOORS AND GATES (register 974). Made, changed and undone through the platform's own Template →
                # Cover flow; the trade's only; journaled to the door's room.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                from proos import garage as _gar
                b = self._body() or {}
                doors = _gar.load()
                if parts[1] == "remove":
                    sensor = str(b.get("sensor") or "")
                    d = doors.get(sensor)
                    if not d:
                        return self._send(404, {"error": "no garage door is made from that sensor"})
                    try:
                        if d.get("entry_id"):
                            _gar.remove(_client._req, d["entry_id"])
                    except Exception as e:                       # noqa: BLE001
                        return self._send(502, {"error": "the platform did not remove the door: %s" % str(e)[:160]})
                    doors.pop(sensor, None)
                    _gar.save_all(doors)
                    if _journal_mod is not None:
                        try:
                            _journal_mod.emit("site", "garage_removed", {"sensor": sensor, "cover": d.get("cover"),
                                                                         "by": u.get("name") or u.get("id")})
                        except Exception:                        # noqa: BLE001
                            pass
                    return self._send(200, {"ok": True, "removed": d.get("cover")})
                try:
                    door = _gar.clean(b)
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                try:
                    ents = _client.entity_registry() or []
                    devs = _client.device_registry() or []
                except Exception as e:                           # noqa: BLE001
                    return self._send(503, {"error": "the platform did not answer: %s" % str(e)[:120]})
                se = next((e for e in ents if e.get("entity_id") == door["sensor"]), None)
                if not se:
                    return self._send(400, {"error": "that sensor is not in the platform's registry"})
                if not any(e.get("entity_id") == door["opener"] for e in ents):
                    return self._send(400, {"error": "what opens the door is not in the platform's registry"})
                room = se.get("area_id") or next((d.get("area_id") for d in devs if d.get("id") == se.get("device_id")), None)
                name = door.get("name") or ("Garage Door" if door["kind"] == "garage" else "Gate")
                prev = doors.get(door["sensor"])
                try:
                    if prev and prev.get("entry_id"):
                        _gar.update(_client._req, prev["entry_id"], door, name)
                        entry_id = prev["entry_id"]
                    else:
                        entry_id = _gar.create(_client._req, door, name)
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)[:200]})
                cover = None
                for _ in range(10):
                    try:
                        cover = next((e.get("entity_id") for e in (_client.entity_registry() or [])
                                      if e.get("config_entry_id") == entry_id and str(e.get("entity_id", "")).startswith("cover.")), None)
                    except Exception:                            # noqa: BLE001
                        cover = None
                    if cover:
                        break
                    time.sleep(0.5)
                if cover and room:
                    try:
                        _ws_call("config/entity_registry/update", entity_id=cover, area_id=room)
                    except Exception:                            # noqa: BLE001
                        pass
                if cover and prev and prev.get("kind") != door["kind"]:
                    # the options form cannot change the device class (read on the box) — the entity's own setting does
                    try:
                        _ws_call("config/entity_registry/update", entity_id=cover, device_class=door["kind"])
                    except Exception:                            # noqa: BLE001
                        pass
                door.update({"entry_id": entry_id, "cover": cover, "room": room, "name": name,
                             "at": time.time(), "by": u.get("name") or u.get("id")})
                doors[door["sensor"]] = door
                _gar.save_all(doors)
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit(room or "site", "garage_saved", {k: door.get(k) for k in (
                            "sensor", "opener", "closer", "kind", "invert", "mode", "pulse_s", "contact", "cover", "by")})
                    except Exception:                            # noqa: BLE001
                        pass
                return self._send(200, {"ok": True, "door": door})
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "voice-volume":
                # THE ROOM'S VOICE VOLUME (register 970xx; Dave, 24 Oct): {"volume": 10-100 | null}, or {"test": true}
                # to hear the room's voice at its level. Room settings are the trade's — journaled to the room.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                from proos import roommic as _rmic
                proj = project.load() or {}
                rec, slug = None, parts[1]
                for key, r0 in (proj.get("areas") or {}).items():
                    if r0 and (key == parts[1] or r0.get("area_id") == parts[1]):
                        rec, slug = r0, (r0.get("area_id") or key)
                        break
                if not rec:
                    return self._send(404, {"error": "room not found"})
                if not _rmic.audio_endpoint(rec):
                    return self._send(400, {"error": "this room is not commissioned with an audio endpoint, so it has "
                                                     "no voice volume"})
                if b.get("test"):
                    return self._send(200, {"spoke": _assist_speak(
                        {"area_id": slug}, "This is how loud ProOS will speak in this room.")})
                try:
                    _rmic.set_voice_volume(rec, b.get("volume"))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                project.save(proj)
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit(slug, "voice_volume", {
                            "volume": _rmic.voice_volume(rec), "by": u.get("name") or u.get("id")})
                    except Exception:                            # noqa: BLE001
                        pass
                return self._send(200, {"ok": True, **_room_voice_volume_view(rec)})
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "mic-replies":
                # REPLIES THROUGH, per room mic (register 970vv; Dave, 24 Oct): Room Speakers or This Device.
                # Room settings are the trade's — installer/tech/owner only, journaled to the room.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                from proos import roommic as _rmic
                proj = project.load() or {}
                rec, slug = None, parts[1]
                for key, r0 in (proj.get("areas") or {}).items():
                    if r0 and (key == parts[1] or r0.get("area_id") == parts[1]):
                        rec, slug = r0, (r0.get("area_id") or key)
                        break
                if not rec:
                    return self._send(404, {"error": "room not found"})
                ent = str(b.get("entity") or "")
                try:
                    inroom = {m["entity"] for m in _rmic.mics_in_room(
                        slug, _client.entity_registry() or [], _client.device_registry() or [])}
                except Exception:                                # noqa: BLE001
                    inroom = set()
                if ent not in inroom:
                    return self._send(400, {"error": "that mic is not in this room"})
                try:
                    _rmic.set_replies(rec, ent, str(b.get("replies") or ""))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                project.save(proj)
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit(slug, "mic_replies", {
                            "mic": ent, "replies": _rmic.replies_for(rec, ent),
                            "by": u.get("name") or u.get("id")})
                    except Exception:                            # noqa: BLE001
                        pass
                return self._send(200, {"ok": True, "entity": ent,
                                        "replies": _rmic.replies_for(rec, ent)})
            if parts == ["journal", "note"]:
                # Pro-originated journal entries (commission commits, icon
                # changes, assist actions) — the audit half of the journal.
                if _journal_mod is None:
                    return self._send(503, {"error": "journal unavailable"})
                b = self._body() or {}
                room = str(b.get("room") or "site")
                etype = str(b.get("type") or "note")
                _d = b.get("data") or {}
                # attribution is the verified caller, not whatever the body
                # claims (access audit 3 Aug: the record was forgeable)
                _u = getattr(self, "_user", None)
                if _u and (_u.get("name") or _u.get("id")):
                    _d["by"] = _u.get("name") or _u.get("id")
                _journal_mod.emit(room, etype, _d)
                # COMMAND-TIME integration monitoring (Dave, 9 Aug): a
                # dashboard-reported refused command becomes a healthmon
                # incident at once — integrations that REFUSE are watched,
                # not just integrations that die. See healthmon check #7.
                # A HOUSEHOLD CALLER MAY NOT FORGE THE RECORD (19 Aug 2026,
                # register 237). A note is a note — anyone may write one. But
                # this branch turns a note into a HEALTH INCIDENT, which is
                # the professional's evidence and drives recovery. Left open,
                # a homeowner (or anything holding their token) could
                # manufacture faults for devices that are perfectly well.
                _u = getattr(self, "_user", None)
                _pro_note = bool(users and _u and (_u.get("is_admin")
                                                   or _u.get("is_owner")
                                                   or users.is_tech(_u.get("id"))))
                if etype == "command_failed" and not _pro_note:
                    return self._send(200, {"ok": True, "noted": True,
                                            "incident": False,
                                            "note": "recorded as a note; raising a "
                                                    "health incident is a "
                                                    "professional action"})
                if etype == "command_failed" and _healthmon_mod is not None:
                    try:
                        _healthmon_mod.note_command_failure(
                            str(_d.get("entity") or ""),
                            str(_d.get("domain") or ""),
                            str(_d.get("service") or ""),
                            _d.get("error"), room=room)
                    except Exception:                            # noqa: BLE001
                        pass
                return self._send(200, {"ok": True})
            if parts == ["net", "witnesses"]:
                # Installer commits one source's traffic witness binding:
                # {"source": eid, "sensors": [eids]|null, "min": float}
                if _netev_mod is None:
                    return self._send(503, {"error": "netevidence unavailable"})
                b = self._body() or {}
                srcid = str(b.get("source") or "")
                if not srcid:
                    return self._send(400, {"error": "source required"})
                _netev_mod.save_witness(srcid, b.get("sensors"), b.get("min"))
                return self._send(200, {"ok": True,
                                        "witnesses": _netev_mod.load_witnesses()})
            if parts == ["me", "picture"] or (len(parts) == 3 and parts[0] == "users" and parts[2] == "picture"):
                if not users:
                    return self._send(503, {"error": "user management unavailable"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "authentication required"})
                if parts[0] == "me":
                    target = u.get("id")
                else:
                    target = unquote(parts[1])
                    if target != u.get("id") and not (u.get("is_admin") or u.get("is_owner") or users.is_tech(u.get("id"))):
                        return self._send(403, {"error": "not allowed"})
                body = self._body() or {}
                pic = (body.get("picture") or "").strip()
                try:
                    if not pic:
                        print("[avatar] clear for %s" % target, flush=True)
                        return self._send(200, users.clear_picture(_ws_call, target))
                    print("[avatar] set for %s -> %s" % (target, pic), flush=True)
                    return self._send(200, users.set_picture(_ws_call, target, pic))
                except Exception as e:
                    print("[avatar] FAILED for %s: %r" % (target, e), flush=True)
                    return self._send(500, {"error": str(e)})
            # ── Location report: the Dashboard PWA posts the signed-in user's GPS
            # fix; Core feeds it to HA's native device_tracker.see and attaches
            # the tracker to their person, so zone state (Home/Away) flows free.
            if parts == ["me", "location"]:
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "authentication required"})
                b = self._body() or {}
                lat, lon = b.get("lat"), b.get("lon")
                if lat is None or lon is None:
                    return self._send(400, {"error": "lat and lon required"})
                dev_id = "proos_loc_" + re.sub(r"[^a-z0-9]", "", (u.get("id") or "user"))[:12]
                try:
                    _client._req("POST", "/api/services/device_tracker/see", {
                        "dev_id": dev_id, "gps": [float(lat), float(lon)],
                        "gps_accuracy": int(b.get("accuracy") or 0),
                    })
                    try:
                        if users:
                            users.attach_tracker(_ws_call, u.get("id"), "device_tracker." + dev_id)
                    except Exception as e:
                        print("[location] attach failed for %s: %r" % (u.get("id"), e), flush=True)
                    return self._send(200, {"ok": True, "tracker": "device_tracker." + dev_id})
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if parts == ["dashboard", "publish"]:
                v = _dash_publish()
                return self._send(200, {"ok": True, "version": v})
            if parts == ["dashboard", "ack"]:
                b = self._body() or {}
                qs = parse_qs(urlparse(self.path).query)
                device = (b.get("device") or (qs.get("device", [""])[0]) or "").strip()
                name = (b.get("name") or (qs.get("name", [""])[0]) or "").strip()
                ver = b.get("version", qs.get("version", [None])[0])
                if not device:
                    return self._send(400, {"error": "device required"})
                _dash_ack(device, ver, name)
                return self._send(200, {"ok": True})
            if parts == ["command", "build"]:
                b = self._body() or {}
                ent = (b.get("entity") or "").strip()
                cmd = (b.get("command") or "").strip()
                if not ent or not cmd:
                    return self._send(400, {"error": "entity and command required"})
                return self._send(200, _commands.build_command(_client, ent, cmd, b.get("params") or {}))
            if parts == ["integrations", "remove"]:
                # Installer-facing "remove & re-add" for a certified integration —
                # deletes the native HA config entry (and optionally the stored
                # ProOS credential) so it can be set up fresh from the panel.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "Tech or Developer access required"})
                b = self._body() or {}
                domain = (b.get("domain") or "").strip()
                if domain not in ("unifiprotect", "unifi"):
                    return self._send(400, {"error": "domain must be 'unifiprotect' or 'unifi'"})
                try:
                    removed = _remove_native_integration(domain)
                except Exception as e:
                    return self._send(502, {"error": str(e)})
                cleared = []
                if b.get("clear_creds"):
                    svc = {"unifiprotect": "unifi_protect", "unifi": "unifi_network"}[domain]
                    if _creds.delete(svc):
                        cleared.append(svc)
                _bump_state()
                return self._send(200, {"ok": True, "domain": domain, "removed": removed,
                                        "count": len(removed), "creds_cleared": cleared})
            if parts == ["unifi", "net", "config"]:
                # REGISTER 439: there is nothing to set here any more. The
                # controller's address and login are the UniFi Network
                # integration's own — configured in the integration, read from
                # its entry on every call. The door is the integration's.
                return self._send(410, {"error": "the controller address and login are set in the "
                                                 "UniFi Network integration; reconfigure it there"})
            if parts == ["unifi", "poe", "enable"]:
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "Tech or Developer access required"})
                b = self._body() or {}
                sw = (b.get("switch") or "").strip()
                if not sw:
                    return self._send(400, {"error": "switch required"})
                try:
                    _client.enable_entity(sw)
                    return self._send(200, {"ok": True, "switch": sw})
                except Exception as e:
                    return self._send(502, {"ok": False, "error": str(e)})
            # REGISTER 902 (Dave 16 Oct): POST /auth/qr and the public /auth/claim (register 438) are gone with the
            # sign-in QR — they now answer as any unknown route. Every login is a username and password.
            if parts == ["auth", "login"]:
                # Installer app front door (PUBLIC — you have no token yet).
                # Validates credentials against HA and enforces installer/tech/
                # owner; a homeowner is refused here so their login can't open the
                # installer app. Returns a long-lived token for admins.
                if not proauth:
                    return self._send(503, {"error": "auth module not loaded"})
                b = self._body() or {}
                try:
                    return self._send(200, proauth.login(b.get("username") or "", b.get("password") or ""))
                except proauth.AuthError as e:
                    status = 403 if e.kind == "not_installer" else (502 if e.kind == "unreachable" else 401)
                    return self._send(status, {"error": str(e), "kind": e.kind})
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if len(parts) == 4 and parts[0] == "rooms" and parts[2] == "prove" and parts[3] == "answer":
                # REGISTER 1568: the installer's answer to the question the running proof is standing on. {id, yes}.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                room = unquote(parts[1])
                b = self._body() or {}
                with _proof_lock:
                    a = (_proof_runs.get(room) or {}).get("asking")
                    if not a or a.get("id") != b.get("id"):
                        return self._send(409, {"error": "that question is no longer being asked"})
                    a["_ans"] = "yes" if b.get("yes") is True else "no"
                    a["_ev"].set()
                return self._send(200, {"ok": True})
            if len(parts) == 4 and parts[0] == "rooms" and parts[2] == "prove" and parts[3] == "witness":
                # REGISTER 1343 (Dave 14 Nov 11:46: "there always needs to be a way to get a pass"): the installer saw a
                # failed step working. The activity is marked tested AS THE INSTALLER'S, keeping the readings that
                # disagreed as named overrides (activitytest.witness); the stored proof shows the step passed by them.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                room = unquote(parts[1])
                try:
                    idx = int((self._body() or {}).get("step"))
                except Exception:                        # noqa: BLE001
                    return self._send(400, {"error": "step required"})
                with _proof_lock:
                    st = _proof_runs.get(room) or {}
                    steps = st.get("steps") or []
                    if st.get("state") != "done" or not (0 <= idx < len(steps)):
                        return self._send(400, {"error": "no such step in the last proof"})
                    step = steps[idx]
                if step.get("ok"):
                    return self._send(200, {"ok": True, "already": True})
                from proos import activitytest as _at_w
                disagreed = list(step.get("rest_failed") or []) + list(step.get("failed") or [])
                if step.get("kind") in _at_w.TESTABLE_KINDS and str(step.get("script") or "").startswith("script."):
                    try:
                        _at_w.witness(_client, step["script"], disagreed,
                                      who=(u.get("name") or "installer"))
                    except Exception as e:               # noqa: BLE001
                        return self._send(400, {"error": str(e)})
                with _proof_lock:
                    step.update({"ok": True, "witnessed": True, "tested": step.get("kind") in _at_w.TESTABLE_KINDS})
                    st["passed"] = sum(1 for x in steps if x.get("ok"))
                    st["tested"] = sum(1 for x in steps if x.get("tested"))
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit("site", "proof_witnessed", {"room": room, "step": step.get("alias"),
                                                                      "disagreed": ["%s: %s" % (d.get("what"), d.get("reading"))
                                                                                    for d in disagreed]})
                    except Exception:                    # noqa: BLE001
                        pass
                return self._send(200, {"ok": True, "proof": st})
            if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "prove":
                # THE ROOM PROOF (matrix #7's Stage-4 test-fire, made real):
                # fire every stored activity, judge each by the VERDICT (state
                # + source attribute), record seconds-to-verdict, always end
                # with the off step. Drives real devices for minutes ->
                # background thread, one run per room at a time.
                # PLAN K1 (3 Oct 2026): INSTALLER and above. Proving the room is the
                # last step of commissioning it (T6), and the shipped login is an
                # installer — it was tech-only, so the box's own installer could
                # save a room and never prove it (the button showed; the server 403'd).
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                room = unquote(parts[1])
                try:
                    from proos import proofrun as _proof_mod
                except Exception:
                    return self._send(503, {"error": "proofrun unavailable"})
                acts = project.activities_status(_client, project.load(),
                                                 room).get("activities") or []
                plan = [{"script": a["entity_id"], "alias": a.get("label"),
                         "kind": a.get("kind"), "source": a.get("source_eid")}
                        for a in acts
                        if a.get("kind") in ("watch_source", "watch_tv",
                                             "tv_off")]
                if not plan:
                    return self._send(400, {"error": "no stored activities — "
                                                     "save the room first"})
                rec = project._resolve_rec(project.load(), room) or {}
                slug = rec.get("area_id") or room.lower().replace(" ", "_")
                sensor = "sensor.proos_activity_%s" % slug
                # REGISTER 916: the room's app shortcuts are proved too — each launched the way the dashboard launches
                # it (shortcuts.launch: wake, route, send), after the activities and before Off.
                try:
                    from proos import shortcuts as _sc_mod
                    for _sc in (_sc_mod.room(slug) or []):
                        try:
                            _tn = ((_client._req("GET", "/api/states/%s" % _sc.get("target")) or {})
                                   .get("attributes") or {}).get("friendly_name") or _sc.get("target")
                        except Exception:                # noqa: BLE001
                            _tn = _sc.get("target")
                        plan.append({"script": "shortcut:%s@%s" % (_sc.get("app"), _sc.get("target")),
                                     "alias": "%s on %s" % (_sc.get("name") or _sc.get("app"), _tn),
                                     "kind": "shortcut", "sc": _sc})
                except Exception:                        # noqa: BLE001
                    pass
                with _proof_lock:
                    cur = _proof_runs.get(room)
                    if cur and cur.get("state") == "running":
                        return self._send(409, {"error": "proof already "
                                                         "running"})
                    _proof_runs[room] = {"state": "running",
                                         "started": time.time(),
                                         "plan": [p["alias"] for p in plan]}

                def _launch(step):
                    return _sc_mod.launch(_client, project, slug, step["sc"], power=True)

                def _fire(script_eid):
                    _client._req("POST", "/api/services/script/turn_on",
                                 {"entity_id": script_eid})

                def _read():
                    try:
                        st = _client._req("GET", "/api/states/%s" % sensor) or {}
                        at = st.get("attributes") or {}
                        return {"state": st.get("state"),
                                "source": at.get("source"),
                                "verified": at.get("verified")}
                    except Exception:
                        return {}

                def _progress(step):
                    with _proof_lock:
                        r = _proof_runs.get(room)
                        if r:
                            if "steps" in step:
                                # REGISTER 1568: the steps done so far, as each finishes — the sheet shows the run as it goes
                                r["steps"] = step["steps"]
                                r["passed"] = sum(1 for x in step["steps"] if x.get("ok"))
                            else:
                                r["current"] = step.get("alias")

                _who = ((getattr(self, "_user", None) or {}).get("name") or "installer")

                def _ask(q, step_alias, still_failing):
                    """REGISTER 1568 (Dave 29 Nov 08:00 "go"): the proof stops AT THE MOMENT it cannot confirm a step and
                    asks. The question stands on the running proof (GET …/prove → asking); POST …/prove/answer answers
                    it. While it stands the readings are still read — if they come good the question is withdrawn. No
                    answer in ASK_WAIT_S → None (the step is "not confirmed" and the proof carries on)."""
                    from proos import activitytest as _at_q
                    ev = threading.Event()
                    with _proof_lock:
                        r = _proof_runs.get(room)
                        if not r:
                            return None
                        _n = int(r.get("asked") or 0) + 1
                        r["asked"] = _n
                        r["asking"] = {"id": _n, "question": q, "step": step_alias,
                                       "until": time.time() + _at_q.ASK_WAIT_S, "_ev": ev, "_ans": None}
                    ans, t0 = None, time.time()
                    while time.time() - t0 < _at_q.ASK_WAIT_S:
                        if ev.wait(2.0):
                            with _proof_lock:
                                ans = ((_proof_runs.get(room) or {}).get("asking") or {}).get("_ans")
                            break
                        try:
                            if not still_failing():
                                ans = "seen"
                                break
                        except Exception:                # noqa: BLE001
                            pass
                    with _proof_lock:
                        r = _proof_runs.get(room)
                        if r:
                            r.pop("asking", None)
                    return ans

                def _runner():
                    try:
                        # REGISTER 1340 (Dave 14 Nov 08:52: "prove the room is when it should have this commisioning
                        # process"): each Watch from rest with every device read back AND ProOS's own verdict, then
                        # source-to-source, the shortcuts, TV Off — passes marked tested on the activity itself.
                        # (proofrun.run_proof judged by the verdict alone; its verdict check rides inside each step now.)
                        from proos import activitytest as _at_mod
                        _disp = rec.get("display") if isinstance(rec.get("display"), str) else None
                        if not _disp:
                            raise RuntimeError("this room has no committed display to read back")
                        out = _at_mod.prove(_client, plan, _disp, verdict=sensor, launch=_launch,
                                            progress=_progress, ask=_ask, who=_who)
                        out.update({"state": "done", "room": room, "area_id": slug,
                                    "finished": time.time()})
                    except Exception as e:               # noqa: BLE001
                        out = {"state": "error", "error": str(e)}
                    with _proof_lock:
                        _proof_runs[room] = out
                    try:
                        from proos import journal as _j
                        _j.emit(slug, "proof_run",
                                {"passed": out.get("passed"),
                                 "total": out.get("total"),
                                 "tested": out.get("tested"),
                                 "steps": [{k: s.get(k) for k in
                                            ("alias", "ok", "seconds", "phase")}
                                           for s in out.get("steps") or []]})
                    except Exception:
                        pass

                threading.Thread(target=_runner, daemon=True,
                                 name="proofrun-%s" % slug).start()
                return self._send(200, {"ok": True, "state": "running",
                                        "steps": len(plan),
                                        "watch": "GET /rooms/%s/prove"
                                                 % parts[1]})
            if parts and parts[0] == "project":
                # Commissioning project (AV orchestration model) — tech/owner only.
                #   POST /project/suggest -> merged preview (stored ∪ fresh discover_av),
                #                            NOT saved; the installer reviews then commits.
                #   POST /project         -> save the posted project, then mirror every
                #                            COMMITTED area's membership/role to HA labels
                #                            (the dashboard reads those labels).
                #   POST /project/mirror  -> re-reconcile HA labels to the stored project.
                u = getattr(self, "_user", None)
                _who = _project_caller(u)          # 'tech' | 'installer' (register 338)
                if not _who:
                    return self._send(403, {"error": "installer access required"})
                if project is None:
                    return self._send(503, {"error": "project module not loaded"})
                if parts == ["project", "preview"]:
                    # READ-ONLY twin of /project/suggest (trust audit,
                    # 2 Aug: opening a room must NEVER write). Same merged
                    # view; the identity repair and record self-heal run
                    # only on the EXPLICIT scan below.
                    return self._send(200, _veil_for(u, project.merge(
                        project.load(), project.suggest(_client))))
                if parts == ["project", "suggest"]:
                    # Matrix #12: before suggesting, repair committed rooms
                    # whose anchored entities were renamed by a re-pair (the
                    # registry's platform+unique_id is the stable key). The
                    # repair persists and is journalled loudly — silent repair
                    # is how trust dies. Fail-open on any registry problem.
                    try:
                        _reg = _client.entity_registry()
                        _stored = project.load()
                        _all_renames = {}
                        for _k, _rec in (_stored.get("areas") or {}).items():
                            if not (isinstance(_rec, dict)
                                    and _rec.get("committed")):
                                continue
                            _rec2, _rn = project.reconcile_identities(_rec, _reg)
                            if _rn:
                                _stored["areas"][_k] = _rec2
                                _all_renames[_k] = _rn
                        if _all_renames:
                            project.save(_stored)
                            try:
                                from proos import journal as _j
                                for _k, _rn in _all_renames.items():
                                    _j.emit(_k, "identity_reconciled",
                                            {"renames": _rn,
                                             "note": "re-pair renamed committed "
                                                     "entities; record repaired "
                                                     "on rescan — recommit the "
                                                     "room to regenerate scripts"})
                            except Exception:
                                pass
                            print("  [project] identity reconcile: %s"
                                  % _all_renames, flush=True)
                    except Exception:
                        pass
                    # SELF-HEAL (4 Aug 2026): a room whose LABELS show a full
                    # commission but whose record is missing is rebuilt from
                    # those labels — the labels ARE the commission. Explicit
                    # scan only (navigation never writes). Also reachable as
                    # POST /project/heal from the Health incident.
                    try:
                        project.heal_records(_client)
                    except Exception as _e2:                 # noqa: BLE001
                        print("  [project] self-heal skipped: %s" % _e2,
                              flush=True)
                    return self._send(200, _veil_for(u, project.merge(project.load(), project.suggest(_client))))
                if parts == ["project", "adopt"]:
                    # 2c (23 Aug 2026, register 260): the one-tap repair for
                    # a room whose identity died BETWEEN commits. The tap is
                    # the consent (a write, gated like every project write);
                    # the repair is the SAME proven reconciler the commit
                    # runs — never a second mechanism. The incident clears on
                    # the next sweep because the record is fixed, not
                    # because anyone dismissed it.
                    _padopt = project.load()
                    try:
                        from proos import netmap as _nmp3
                        _, _dv3, _en3 = _nmp3.load_registries(client=_client)
                        _adopted = project.reconcile_area_ids(
                            _padopt, _client.area_registry(), _en3, _dv3)
                    except Exception:                        # noqa: BLE001
                        return self._send(503, {
                            "error": "the home's registry could not be "
                                     "read — nothing was changed"})
                    if _adopted:
                        project.save(_padopt)
                        print("[project] adopt: %r" % _adopted, flush=True)
                    return self._send(200, {"rekeyed": _adopted})
                if parts == ["project", "heal"]:
                    # Rebuild any room whose labels show a commission but
                    # whose record is missing — the repair the record_fault
                    # incident offers. A write, so it lives on POST and is
                    # gated like every other project write.
                    return self._send(200, project.heal_records(_client))
                if parts == ["project", "mirror"]:
                    return self._send(200, project.mirror(_client, project.load()))
                if parts == ["project", "verify"]:
                    # Stage-4 proof: reachability of every committed room's members.
                    _v = project.verify(_client, project.load())
                    if _who == "installer" and _visibility:
                        _g, _p = _installer_gate(), _platform_resolver()
                        for _a in (_v.get("areas") or {}).values():
                            for _k in ("reachable", "unreachable"):
                                _a[_k] = [e for e in (_a.get(_k) or []) if _g(_p(e))]
                            _a["ok"] = not _a.get("unreachable")
                    return self._send(200, _v)
                if parts == ["project", "activities", "regenerate"]:
                    # Overwrite ONE activity from the room's declared config (popup 'Reset').
                    b = self._body() or {}
                    _out = project.regenerate_activity(_client, project.load(), b.get("area"), b.get("object_id"))
                    _bump_state()
                    return self._send(200, _out)
                if parts == ["project", "assign"]:
                    # Place (or un-place) a device in a room by writing its entity area
                    # OVERRIDE — the explicit-placement signal the no-auto-room quarantine
                    # treats as pinned (so it won't clear a device the installer is placing).
                    # {entity_id, area_id}. Empty/absent area_id clears the room (Unassign).
                    b = self._body() or {}
                    eid, aid = b.get("entity_id"), b.get("area_id")
                    if not eid:
                        return self._send(400, {"error": "entity_id required"})
                    if _who == "installer" and not _installer_gate()(_platform_resolver()(eid)):
                        return self._send(403, {"error": "that device is not published to installers"})
                    try:
                        # REGISTER 817: on the device when the entity stands for it (platform 2026.10.1 refuses the entity).
                        from proos import roomplace as _rp
                        placed = _rp.place(_client, eid, aid or None)
                        return self._send(200, {"ok": True, "entity_id": eid, "area_id": aid or None, "road": placed.get("road")})
                    except Exception as e:
                        return self._send(502, {"ok": False, "error": str(e)})
                if parts == ["project"]:
                    _proj_body = self._body() or {}
                    qs = parse_qs(urlparse(self.path).query)
                    ow = (qs.get("overwrite", ["0"])[0]).lower() in ("1", "true", "yes")
                    if _who == "installer" and _visibility:
                        # AN INSTALLER'S SAVE PUTS BACK WHAT THEY WERE NOT SHOWN
                        # (register 338): every member, input, switch and fold
                        # the veil withheld returns from the stored record
                        # before the save is validated. Overwrite is not
                        # theirs — a room they could not see whole is never
                        # replaced whole.
                        _proj_body = _visibility.unveil(_proj_body, project.load(),
                                                        _installer_gate(), _platform_resolver())
                        ow = False
                    _st, _res = _commit_project(_proj_body, overwrite=ow)
                    if _who == "installer":
                        _res = _veil_for(u, _res) if isinstance(_res, dict) and "areas" in _res else _res
                    return self._send(_st, _res)
                return self._send(404, {"error": "unknown project route"})
            if parts == ["unifi", "setup"]:
                # ProCore owns the native Protect integration: run discovery-flow
                # ownership on demand (idempotent). The API key / local user come
                # from the same store the private-API proxy uses — entered once.
                if not _unifi_layer:
                    return self._send(503, {"error": "UniFi layer not started"})
                # Register 439: Core holds only its own Integration API key.
                # An entry already there is confirmed as it is; with none,
                # the platform's own form asks for what it needs (Pro's
                # connect step supplies host/user/password straight into it
                # through /unifi/protect/config).
                res = _unifi_layer.ensure_integration(
                    api_key=(_creds.get(unifi.SERVICE) if _creds else "") or "")
                return self._send(200, res)
            if parts == ["unifi", "curation"]:
                # Save the installer's exposure model (exposed set + doorbell + talkback).
                return self._send(200, unifi.curation_save(self._body() or {}))
            if parts[:2] == ["tech", "tokens"]:
                # REGISTER 1466: make a token (shown once, kept nowhere by ProOS) or revoke one — the platform's own
                # commands on the caller's own sign-in. Tech Tools' gate; the Master Log says who did what, never the token.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                from proos import accesstokens as _at
                b = self._body() or {}
                if parts == ["tech", "tokens"]:
                    res = _at.create(auth.bearer(self.headers), str(b.get("name") or ""))
                    act = "made"
                elif parts == ["tech", "tokens", "revoke"]:
                    res = _at.revoke(auth.bearer(self.headers), str(b.get("id") or ""))
                    act = "revoked"
                else:
                    return self._send(404, {"error": "unknown token route"})
                if res.get("ok") and _journal_mod is not None:
                    _journal_mod.emit("site", "access_token", {"action": act, "name": res.get("name"),
                                                               "by": u.get("name") or u.get("id")})
                return self._send(200 if res.get("ok") else 409, res)
            if parts and parts[0] == "sysadmin":
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                from proos import sysadmin as _sa
                if parts == ["sysadmin", "self", "info"]:
                    b = self._body() or {}
                    return self._send(200, _sa.self_info(
                        reload_store=bool(b.get("reload"))))
                if parts == ["sysadmin", "self", "update"]:
                    return self._send(200, _sa.self_update())
                if len(parts) == 4 and parts[1] == "addon":
                    return self._send(200, _sa.addon_action(parts[2], parts[3]))
                if len(parts) == 3 and parts[1] == "core":
                    return self._send(200, _sa.core_action(parts[2]))
                if parts == ["sysadmin", "boxname"]:
                    # REGISTER 826: rename the box, the platform's way; reported only when the box itself says so.
                    from proos import boxname as _bn
                    res = _bn.rename(str((self._body() or {}).get("name") or ""), _sa._info, _supervisor_req)
                    if res.get("ok") and _journal_mod is not None:
                        _journal_mod.emit("site", "box_name", {"name": res.get("name"), "was": res.get("was"),
                                                               "by": u.get("name") or u.get("id")})
                    return self._send(200 if res.get("ok") else 409, res)
                if parts == ["sysadmin", "updates", "apply"]:
                    # REGISTER 813: one part of the box to ITS APPROVED version, only when a person presses Update.
                    from proos import platformupdates as _pu
                    res = _pu.apply(str((self._body() or {}).get("kind") or ""), _sa._info, _supervisor_req)
                    if res.get("ok") and _journal_mod is not None:
                        _journal_mod.emit("site", "platform_update", {"action": "started", "by": u.get("name") or u.get("id"),
                                                                       "words": res.get("words")})
                    return self._send(200 if res.get("ok") else 409, res)
                return self._send(404, {"error": "unknown sysadmin route"})
            if parts[:2] == ["unifi", "console"]:
                return self._unifi_console(parts, "POST", self._body())  # register 1215
            if parts and parts[0] == "unifi":
                return self._unifi(parts, "POST", self._body())
            if parts == ["watchers", "audit", "clear"]:
                # Wipe the awareness/recovery activity history. Installer surface, so
                # tech/owner only. Truncates the audit log the Activity feed reads; the
                # watcher recreates it on the next event. Useful after a factory reset,
                # since this log lives in the add-on's /data and survives the HA wipe.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                path = getattr(_watcher, "audit_path", "/data/watcher_audit.log") if _watcher else "/data/watcher_audit.log"
                try:
                    open(path, "w", encoding="utf-8").close()   # truncate to empty
                except FileNotFoundError:
                    pass
                except Exception as e:
                    return self._send(200, {"ok": False, "error": str(e)})
                return self._send(200, {"ok": True, "cleared": True})
            # Execution routes (/intent, /heal, /recover) retired: Core no longer
            # drives rooms; activities run as HA scripts fired from the dashboard.
            if parts == ["reachability", "refresh"]:
                # Re-derive device-IP signals from HA's registries and re-merge
                # under manual config. Call after commissioning a new device so
                # its second signal appears without a Core restart.
                res = apply_auto_reachability()
                res["witness"] = ensure_witness_evidence("commission")
                # ...and re-discover the watch list, so a newly-added always-on
                # device is actually watched too (state of existing watches kept).
                try:
                    w = discover_watches(client=_client)
                    if w and _watcher is not None:
                        _watcher.set_watches(w)
                        res["watches"] = len(w)
                        print(f"  watches · re-discovered {len(w)} device(s)", flush=True)
                except Exception as e:
                    res["watches_error"] = str(e)
                return self._send(200, res)
            if parts == ["sync"]:
                # Whole-home provision: walk every room with a display and create
                # its activity scripts. create-if-absent by default (installer edits
                # survive); POST /sync?overwrite=1 force-regenerates.
                qs = parse_qs(urlparse(self.path).query)
                overwrite = (qs.get("overwrite", ["0"])[0]).lower() in ("1", "true", "yes")
                return self._send(200, sync.sync_all(_client, overwrite=overwrite))
            if len(parts) == 2 and parts[0] == "credentials":
                # Mint/store, rotate or revoke a service token in the unified store.
                #   {token, name?, host?, port?}  -> store (records rotation if changed)
                #   {clear:true}                  -> revoke locally
                # Music Assistant is intentionally managed via the /music routes and
                # is read-only here, so its live connection is never disturbed.
                svc = parts[1]
                if svc == "music_assistant":
                    return self._send(409, {"error": "Manage ProOS Music via the /music routes"})
                b = self._body()
                if b.get("clear"):
                    _creds.delete(svc)
                    return self._send(200, {"ok": True, "set": False})
                tok = (b.get("token") or "").strip()
                if not tok:
                    return self._send(400, {"error": "token required"})
                st = _creds.put(svc, tok, name=b.get("name"),
                                host=b.get("host"), port=b.get("port"))
                return self._send(200, {"ok": True, **st})
            if parts == ["push", "config"]:
                # Store the account-wide Apple .p8 push key. {clear:true} removes it.
                b = self._body()
                server = (b.get("server") or "both").strip()
                if server not in _APNS_SLOTS:
                    return self._send(400, {"error": "server must be both, production or sandbox"})
                if b.get("clear"):
                    _creds.delete(_APNS_SLOTS[server])
                    return self._send(200, {"ok": True, **_apns_config_status()})
                p8 = (b.get("p8") or "").strip()
                key_id = (b.get("key_id") or "").strip()
                team_id = (b.get("team_id") or "").strip()
                topic = (b.get("topic") or "").strip()  # app bundle id
                env = (b.get("env") or "production").strip()
                # topic is optional since register 309: each phone's own bundle
                # id is the topic; a value given here is kept for the record.
                miss = [k for k, v in (("p8", p8), ("key_id", key_id),
                        ("team_id", team_id)) if not v]
                if miss:
                    return self._send(400, {"error": "missing: " + ", ".join(miss)})
                if "PRIVATE KEY" not in p8:
                    return self._send(400, {"error": "p8 must be the .p8 private-key PEM"})
                _creds.put(_APNS_SLOTS[server], p8,
                           name={"both": "Apple Push (APNs)", "production": "Apple Push (APNs) · live server",
                                 "sandbox": "Apple Push (APNs) · test server"}[server], kind="apns_key",
                           extra={"key_id": key_id, "team_id": team_id,
                                  "topic": topic, "env": server if server != "both" else env})
                return self._send(200, {"ok": True, **_apns_config_status()})
            if parts == ["notify", "devices"]:
                # REGISTER 1022: switch one device's notifications on or off. {device_id, on}. Installer access.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b_ = self._body() or {}
                did_ = str(b_.get("device_id") or "").strip()
                if not did_ or _proactive_mod is None:
                    return self._send(400, {"error": "device_id required"})
                return self._send(200, {"ok": True, "on": _proactive_mod.set_device_optin(did_, bool(b_.get("on")))})
            if parts == ["people", "homeaway", "primary"]:
                # REGISTER 1358: choose a person's Primary Device — a tech or the owner for anyone, a person for
                # themselves; only one of that person's own app sign-ins. The record follows it at once.
                u = getattr(self, "_user", None)
                if not (users and u):
                    return self._send(403, {"error": "sign in first"})
                from proos import presence as _pr
                b_ = self._body() or {}
                pid, eid = str(b_.get("person_id") or ""), str(b_.get("entry_id") or "")
                persons, entries, trackers, states = _presence_read()
                me = next((x for x in _pr.people(persons, entries, trackers, states) if x["person_id"] == pid), None)
                if not me:
                    return self._send(404, {"error": "no such person"})
                if not (u.get("is_owner") or users.is_tech(u.get("id")) or me.get("user_id") == u.get("id")):
                    return self._send(403, {"error": "only your own Primary Device"})
                if not any(d["entry_id"] == eid and d["tracker"] for d in me["devices"]):
                    return self._send(400, {"error": "that is not one of this person's devices"})
                _pr.choose(pid, eid)
                try:
                    changed = _pr.keep(_presence_read, _presence_write, _presence_users, _presence_create)
                except Exception as ex:  # noqa: BLE001
                    return self._send(502, {"error": "saved, but the platform could not be updated yet: %s" % str(ex)[:120]})
                return self._send(200, {"ok": True, "changed": changed})
            if parts == ["people", "homeaway", "home"]:
                # REGISTER 1358: the home's radius — the platform's own home zone (config/core/update), tech/owner.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_owner") or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "tech access required"})
                try:
                    r_ = int((self._body() or {}).get("radius") or 0)
                except (TypeError, ValueError):
                    r_ = 0
                if not 50 <= r_ <= 2000:
                    return self._send(400, {"error": "a radius between 50 and 2000 metres"})
                try:
                    _ws_call("config/core/update", radius=r_)
                except Exception as ex:  # noqa: BLE001
                    return self._send(502, {"error": "the platform did not take it: %s" % str(ex)[:120]})
                return self._send(200, {"ok": True, "radius": r_})
            if parts == ["push", "signins", "remove"]:
                # REGISTER 1354 (Dave 15 Nov 13:25 "yes"): a tech removes a stale sign-in from Toolbox › Notifications.
                # Only an app sign-in (mobile_app), named by the list the page was shown; the platform's own delete.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_owner") or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "tech access required"})
                eid = str((self._body() or {}).get("entry_id") or "").strip()
                if not eid or not any(r["entry_id"] == eid for r in _push_signins()):
                    return self._send(404, {"error": "no such sign-in"})
                try:
                    _client._req("DELETE", "/api/config/config_entries/entry/%s" % eid)
                except Exception as ex:  # noqa: BLE001
                    return self._send(502, {"error": "the box could not remove it: %s" % str(ex)[:120]})
                print("  push · sign-in removed by a tech from Toolbox › Notifications", flush=True)
                return self._send(200, {"ok": True})
            if parts == ["push", "forget"]:
                # A phone signing out (register 313): verified exactly like an
                # alert — webhook id + device token must match a ProOS
                # registration — then that registration is removed, so the
                # box does not keep a ghost of every sign-in.
                _bp = getattr(self, "_box_push", None)
                if _bp is None:
                    b = self._body()
                    reg = _push_registration(b)
                    if reg is None:
                        return self._send(403, {"errorMessage": "not a registered ProOS phone"})
                else:
                    b, reg = _bp
                return self._send(200, {"ok": _push_forget(reg)})
            if parts == ["push"]:
                # SENDING TO ANY DEVICE TOKEN IS NOT A HOUSEHOLD POWER
                # (19 Aug 2026, register 237). Nothing in either app calls
                # this; it is the box's own notification channel.
                _u = getattr(self, "_user", None)
                _bp = getattr(self, "_box_push", None)
                if _bp is None and not (users and _u and (_u.get("is_admin") or _u.get("is_owner")
                                                          or users.is_tech(_u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                # HA's mobile_app notify platform POSTs notifications here.
                # Contract: 201 queued, 429 rate-limited, else error JSON.
                # The box's body was verified at the floor (register 309); an
                # installer's own test post is verified the same way here.
                if push is None:
                    return self._send(503, {"errorMessage": "push module not deployed on Core"})
                if _bp is not None:
                    b, reg = _bp
                else:
                    b = self._body()
                    reg = _push_registration(b)
                    if reg is None:
                        return self._send(403, {"errorMessage": "not a registered ProOS phone"})
                who = "%s (%s)" % (reg["device_name"], reg["app_id"])
                # which Apple server this phone's app needs: a development build (…ProOS.dev, signed for the
                # sandbox) the test server; a TestFlight / App Store build the live server — then that server's key
                _env = "sandbox" if reg["app_id"].endswith(".dev") else "production"
                cred = _apns_cred(_env)
                try:                        # REGISTER 1347: ProOS Connect signs with ProOS's one Apple key, when it holds it
                    from proos import connectkeys as _ck
                    if _ck.holds("push"):
                        cred = {"via": "connect", "env": _env, "key_id": "ProOS Connect"}
                except Exception:  # noqa: BLE001
                    pass
                if not cred:
                    # REGISTER 897 (read on the box 16 Oct, Dave 12:31 "B"): with a live-server key loaded, the developer
                    # builds were told "no Apple push key is loaded" — untrue; what is missing is THIS server's key.
                    _words = _no_key_words(_env)
                    print(f"  push · {who} → no Apple push key loaded in Core for {_env} ({_words})", flush=True)
                    _push_note(reg, False, _words)
                    return self._send(500, {"errorMessage": "Apple push key not loaded in ProOS Core"})
                # The app names its own bundle id at registration; that IS the
                # Apple topic. A development build (…ProOS.dev, signed for the
                # sandbox) goes to Apple's sandbox; a shop build to production.
                cred = dict(cred, topic=reg["app_id"], env=_env)
                token = b.get("push_token")
                if not _push_rate_ok(token):
                    print(f"  push · {who} → rate limit reached", flush=True)
                    return self._send(429, {"message": "rate limit reached", "errorMessage": "rate limit reached"})
                try:
                    if cred.get("via") == "connect":
                        if not token:
                            raise push.PushError("no push_token in notification")
                        res = _ck.push(token, push.build_apns_payload(b), cred["topic"], _env == "sandbox")
                    else:
                        res = push.send(cred, b)
                except push.PushError as e:
                    print(f"  push · {who} → failed: {e}", flush=True)
                    _push_note(reg, False, "the alert could not be sent: %s" % e)
                    return self._send(500, {"errorMessage": str(e)})
                if res.get("ok"):
                    print(f"  push · {who} → delivered to Apple ({cred['env']})", flush=True)
                    _push_note(reg, True, "delivered to Apple", _env, cred.get("key_id"), res.get("receipt"))
                    _push_prune_ghosts(reg)
                    return self._send(201, {"queued": True})
                print(f"  push · {who} → Apple rejected: {res.get('reason') or res.get('status')}", flush=True)
                _why = res.get("reason") or res.get("status")
                if str(_why).startswith("BadEnvironmentKey"):
                    # Apple's own word for "this key is not allowed on this server" — say it so it can be acted on
                    _srv = "live" if _env == "production" else "test"
                    _push_note(reg, False, ("Apple refused it: %s — the push key (Key ID …%s) is not allowed on Apple's %s server. "
                                            % (_why, _last4(cred.get("key_id")) or "?", _srv))
                               + ("Replace the push key on ProOS Connect with one made for Sandbox & Production."
                                  if cred.get("via") == "connect" else
                                  "Load a key for the %s server in Pro › System Setup › Notifications." % _srv),
                               _env, cred.get("key_id"))
                else:
                    _push_note(reg, False, "Apple refused it: %s" % _why)
                return self._send(500, {"errorMessage": "APNs rejected: " + (res.get("reason") or str(res.get("status"))),
                                        "unregistered": res.get("unregistered", False)})
            if parts == ["music", "setup"]:
                # Re-run integration ownership on demand (idempotent): confirm the
                # MA add-on discovery flow if the integration isn't up yet.
                if not _music:
                    return self._send(503, {"error": "Music layer not started"})
                return self._send(200, _music.ensure_integration())
            if parts == ["music", "connect"]:
                # Headless connect: read the token HA already stored for its
                # music_assistant integration, validate it against a reachable
                # host, and persist. No login, no MA UI. Idempotent + re-runnable.
                st = _ma_token_from_storage()
                # The HA entry may carry no token (auto-confirmed post-reset).
                # The Supervisor discovery message from the ProOS Music add-on
                # is the token's source of truth — merge it in whenever the
                # entry is missing or tokenless.
                if not st or not st[1]:
                    disc = _ma_from_discovery()
                    if disc:
                        st = ((st[0] if st else None) or disc[0],
                              (st[1] if st else None) or disc[1])
                if not st:
                    return self._send(503, {"error": "ProOS has no Music "
                                            "integration yet — make sure the Music server "
                                            "add-on is running, then try again."})
                conn = _ma_validate_and_persist(st[1], st[0])
                if not conn:
                    return self._send(503, {"error": "Found the Music link but couldn't "
                                            "connect to the Music server. If the server has "
                                            "authentication enabled, ProOS has no "
                                            "token for it — open the Music integration once in "
                                            "ProOS so it saves one, then retry."})
                print(f"  MA · connected (host {conn[0]}:{conn[1]})", flush=True)
                return self._send(200, {"ok": True, "connected": True, "host": conn[0]})
            if parts == ["music", "speakers"]:
                # Replace the curated room-speaker allowlist (ProOS-side only).
                b = self._body()
                ids = b.get("player_ids")
                if not isinstance(ids, list):
                    return self._send(400, {"error": "player_ids must be a list"})
                saved = mastore.save_speakers(ids)
                return self._send(200, {"ok": True, "player_ids": saved, "count": len(saved)})
            if parts == ["music", "sync"]:
                # Re-read the home's music services. Installer-only: it reshapes
                # the library every resident sees.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body()
                try:
                    return self._send(200, {"result": _ma.sync(**(b or {}))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"result": None, "error": str(e)})
            if len(parts) == 3 and parts[:2] == ["music", "users"]:
                # Change one engine login's role: POST /music/users/<id> {role}.
                # Installer-only, and the role is allowlisted in ma.user_set_role.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body()
                try:
                    return self._send(200, {"result": _ma.user_set_role(
                        unquote(parts[2]), str(b.get("role") or ""))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"result": None, "error": str(e)})
            if parts == ["music", "genre-picks"]:
                # Replace the shown-genre list. Installer-only: it decides what
                # every resident in the home sees.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body()
                g = b.get("genres")
                if not isinstance(g, list):
                    return self._send(400, {"error": "genres must be a list"})
                saved = mastore.save_genres(g)
                return self._send(200, {"ok": True, "genres": saved,
                                        "count": len(saved)})
            if len(parts) == 4 and parts[:2] == ["music", "players"] and parts[3] == "enabled":
                b = self._body()
                return self._send(200, _ma.set_player_enabled(
                    unquote(parts[2]), bool(b.get("enabled"))))
            if len(parts) == 4 and parts[:2] == ["music", "queue"] and parts[3] == "move":
                # Reorder a queue item: {item: queue_item_id, pos_shift: N}
                b = self._body()
                item = b.get("item")
                if not item:
                    return self._send(400, {"error": "item required"})
                return self._send(200, _ma.queue_move(
                    unquote(parts[2]), item, int(b.get("pos_shift") or 0)))
            if len(parts) == 4 and parts[:2] == ["music", "queue"] and parts[3] == "remove":
                # Remove a queue item: {item: queue_item_id}
                b = self._body()
                item = b.get("item")
                if not item:
                    return self._send(400, {"error": "item required"})
                return self._send(200, _ma.queue_delete(unquote(parts[2]), item))
            if len(parts) == 4 and parts[:2] == ["music", "queue"] and parts[3] == "play":
                # Jump to a queue entry: {item: queue_item_id}
                b = self._body()
                item = b.get("item")
                if item is None:
                    return self._send(400, {"error": "item required"})
                return self._send(200, _ma.queue_play_index(unquote(parts[2]), item))
            if parts == ["music", "favorite"]:
                # Add an item (by uri) to the library / favourites: {item: uri}
                b = self._body()
                item = b.get("item")
                if not item:
                    return self._send(400, {"error": "item required"})
                return self._send(200, _ma.favorite_add(item))
            if parts == ["music", "favorite", "remove"]:
                # Remove an item (by uri) from favourites: {item: uri}
                b = self._body()
                item = b.get("item")
                if not item:
                    return self._send(400, {"error": "item required"})
                try:
                    return self._send(200, _ma.favorite_remove(item))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)})
            # ── Stage 1 Music Mirror: PLAY and TRANSPORT through Core ──────────
            # (Audit 2026-08-09.) These REPLACE the Home Assistant service calls
            # the dashboard used to make. The old media_player.play_media path
            # raised "No playable items found" and ProOS hid it behind "answering
            # slowly" — a day lost (register 35). Here a failure answers 502 WITH
            # the engine's own reason, so the tap can be told exactly why.
            if parts == ["music", "play"]:
                # Play content on a player's queue: {queue_id, media, option?, …}.
                # media is a uri or a list of uris; extra keys ride through.
                b = self._body()
                qid = b.get("queue_id"); media = b.get("media")
                if not qid or media is None:
                    return self._send(400, {"error": "queue_id and media required"})
                opts = {k: v for k, v in b.items()
                        if k not in ("queue_id", "media")}
                try:
                    return self._send(200, _ma.queue_play_media(qid, media, **opts))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)})
            # /music/cmd/<cmd> is gone (register 445): transport goes through
            # the platform's media_player services, and nothing called it.
            if len(parts) == 3 and parts[:2] == ["music", "genres"]:
                # Stage 6: a genre CURATOR action (music/genres/<cmd>) — merge,
                # aliases, media mappings, exclusions, restore defaults, scanner.
                # These reshape the engine's genre taxonomy, so they are
                # INSTALLER-ONLY; the homeowner dashboard only reads genres.
                _cmd = unquote(parts[2])
                if _cmd not in _ma.GENRE_WRITES:
                    return self._send(404, {"error": "unknown genre action: %s" % _cmd})
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body()
                try:
                    # Genre writes are admin-only in the engine: the platform's
                    # own link, and a refusal said plainly (register 445).
                    return self._send(200, {"result": _ma.genre(_cmd, **(b or {}))})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"result": None, "error": str(e)})
            if parts == ["music", "playlists", "add"]:
                # Append an item to a playlist: {playlist: playlist_id, item: uri}
                b = self._body()
                pid = b.get("playlist"); item = b.get("item")
                if not pid or not item:
                    return self._send(400, {"error": "playlist and item required"})
                return self._send(200, _ma.playlist_add(pid, item))
            if parts == ["music", "browse"]:
                # Browse the MA tree by service/provider: {path: <folder path or null>}
                b = self._body()
                return self._send(200, {"items": _ma.browse(b.get("path") or None)})
            if len(parts) == 4 and parts[:2] == ["music", "providers"] and parts[3] == "enabled":
                b = self._body()
                return self._send(200, _ma.set_provider_enabled(
                    unquote(parts[2]), bool(b.get("enabled"))))
            if len(parts) == 4 and parts[:2] == ["music", "providers"] and parts[3] == "remove":
                # Remove a service instance outright. config/providers/remove is
                # admin-required in the engine: the platform's own link, and a
                # refusal said plainly (register 445). parts[2] is the INSTANCE id.
                try:
                    return self._send(200, _ma.remove_provider(unquote(parts[2])))
                except Exception as e:  # noqa: BLE001
                    return self._send(502, {"error": str(e)})
            if len(parts) == 4 and parts[:2] == ["music", "providers"] and parts[3] == "entries":
                b = self._body()
                return self._send(200, {"entries": _ma.provider_entries(
                    unquote(parts[2]), b.get("instance_id"), b.get("action"),
                    b.get("values"), session_id=b.get("session_id"))})
            if parts == ["music", "admin-token"]:
                # One-time admin handoff: store a long-lived MA token so Core can
                # authenticate as an admin for provider writes. {clear:true} removes it.
                b = self._body()
                if b.get("clear"):
                    _clear_ma_admin_token()
                    return self._send(200, {"ok": True, "set": False})
                tok = (b.get("token") or "").strip()
                if not tok:
                    return self._send(400, {"error": "token required"})
                if _ma_validate_admin_token(tok):
                    return self._send(200, {"ok": True, "set": True})
                return self._send(400, {"error": "ProOS Music rejected that token — "
                                        "check it's a valid access token from User Management"})
            if len(parts) == 4 and parts[:2] == ["music", "providers"] and parts[3] == "probe":
                # Diagnostic for the OAuth relay: fire a provider 'auth' action and
                # capture the frame shapes MA returns (confirms AUTH_SESSION event).
                b = self._body()
                secs = float(b.get("seconds") or 12)
                return self._send(200, _ma.provider_auth_probe(unquote(parts[2]), seconds=secs))
            if len(parts) == 4 and parts[:2] == ["music", "providers"] and parts[3] == "oauth":
                # Start the OAuth relay for a provider. Spawns a background worker
                # that holds one MA connection through the whole login, captures
                # the auth URL, and returns it here so ProHost can open the popup.
                b = self._body()
                sid = b.get("session_id")
                if not sid:
                    return self._send(400, {"error": "session_id required"})
                domain = unquote(parts[2])
                action = b.get("action") or "auth"   # provider's auth action (Apple Music: CONF_ACTION_AUTH)
                values = b.get("values") if isinstance(b.get("values"), dict) else None
                # Apple Music's sign-in page (served by MA during the flow) builds its
                # glue script with values["music_user_token"] and
                # values["music_user_token_timestamp"] accessed DIRECTLY — if either
                # is missing the glue route KeyErrors, the script never loads, and the
                # page shows a dead 'Sign In' button + 'v[object HTMLSpanElement]'.
                # MA's own frontend always sends them; Core must too. Seed empties.
                if domain == "apple_music":
                    values = dict(values or {})
                    values.setdefault("music_user_token", "")
                    values.setdefault("music_user_token_timestamp", 0)
                _oauth_reap()
                with _OAUTH_LOCK:
                    job = _OAUTH_JOBS.get(sid)
                    if job is None or job.get("status") == "error":
                        job = {"status": "starting", "auth_url": None, "entries": None,
                               "error": None, "ts": time.time(), "domain": domain}
                        _OAUTH_JOBS[sid] = job
                        threading.Thread(target=_oauth_run, args=(domain, sid, action, values),
                                         name="proos-oauth", daemon=True).start()
                # Wait briefly for MA to emit the auth URL (it fires near-instantly).
                for _ in range(60):
                    with _OAUTH_LOCK:
                        j = _OAUTH_JOBS.get(sid) or {}
                        if j.get("auth_url") or j.get("status") in ("error", "done"):
                            break
                    time.sleep(0.25)
                with _OAUTH_LOCK:
                    j = dict(_OAUTH_JOBS.get(sid) or {})
                return self._send(200, {"status": j.get("status"),
                                        "auth_url": j.get("auth_url"),
                                        "error": j.get("error")})
            if len(parts) == 4 and parts[:2] == ["music", "providers"] and parts[3] == "save":
                b = self._body()
                # The save runs on the platform's own link (register 445): the
                # engine's admin gate answers there, and a refusal is said
                # plainly. NOTE: if the engine then errors 'refresh_token' on a
                # Spotify GLOBAL-app login, that is an UPSTREAM provider bug on
                # the shared-app path; entering an own Spotify Client ID avoids it.
                try:
                    return self._send(200, _ma.save_provider(
                        unquote(parts[2]), b.get("values") or {}, b.get("instance_id"),
                        session_id=b.get("session_id")))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)})
            if parts == ["players", "area"]:
                # Assign a player (any HA media_player entity) to a room, or clear
                # it (area_id=""). The only ProOS-native way to place an MA player;
                # writes the HA entity-registry area override over the socket.
                if not _client:
                    return self._send(503, {"error": "state client not started"})
                b = self._body()
                eid = (b.get("entity_id") or "").strip()
                if not eid:
                    return self._send(400, {"error": "entity_id required"})
                area = b.get("area_id")
                try:
                    # REGISTER 817: the room goes where the platform wants it (the device, for an entity with no name
                    # of its own — platform 2026.10.1 refuses it on the entity).
                    from proos import roomplace as _rp
                    placed = _rp.place(_client, eid, area)
                except Exception as e:
                    return self._send(502, {"error": f"area assign failed: {e}"})
                return self._send(200, {
                    "ok": True, "entity_id": eid,
                    "area_id": placed.get("area_id"), "road": placed.get("road"),
                })
            if parts == ["frontdoor", "only_proos"]:
                # REGISTER 1261 — ProOS ONLY, step 3 of 3 (Dave 8 Nov: "my app is discovered by my app no other app will
                # see it at all"). ONE switch: Core writes (or removes) the quiet file in the platform's config folder.
                # Present: the platform stops announcing itself (door build 6, within a minute) and the front door lets
                # only ProOS's apps and pages sign in. Removed: both come back. Developer or tech only. {"on": bool}
                u = getattr(self, "_user", None)
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                from proos import door as _dr, frontdoor as _fd
                on = bool((self._body() or {}).get("on"))
                try:
                    # register 1263: on by default — off is remembered as a tech's choice, so Core never undoes it
                    _fd.set_choice(on, _dr.HA_CONFIG, _dr.QUIET_FILE, os.environ.get("PROOS_DATA_DIR", "/data"))
                except Exception as e:                              # noqa: BLE001
                    return self._send(502, {"error": "could not change it: %s" % str(e)[:120]})
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit("site", "only_proos", {"on": on, "by": u.get("name") or u.get("id")})
                    except Exception:                               # noqa: BLE001
                        pass
                return self._send(200, {"ok": True, "only_proos": _fd.only_proos_on(_dr.HA_CONFIG, _dr.QUIET_FILE)})
            if parts == ["assist", "open"]:
                # REGISTER 1258 — EVERYBODY THE SAME, FOR TESTING (Dave 8 Nov 18:37: "Everybody same at the moment as I
                # need to just test and believe the system is fuctioning the way I would use it then we can put
                # restrictions in if needed"). Flips Core's own assist_open option (register 851 — every signed-in person
                # holds the Developer's Assist surface), merged into the add-on's options SERVER-SIDE so nothing else in
                # them leaves the box. Developer or tech only. {"on": true|false}; answers only the new value.
                u = getattr(self, "_user", None)
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "only on the ProOS box"})
                on = bool((self._body() or {}).get("on"))
                try:
                    opts = {}
                    if os.path.exists("/data/options.json"):
                        with open("/data/options.json") as fp:
                            opts = json.load(fp)
                    opts["assist_open"] = on
                    _sv("POST", "/addons/self/options", {"options": opts})
                    # the platform writes /data/options.json only when Core starts — Assist reads that file, so the
                    # same merged options are written there now (measured 8 Nov: saved, but read "off" until a restart)
                    _tmp = "/data/options.json.tmp"
                    with open(_tmp, "w") as fp:
                        json.dump(opts, fp)
                    os.replace(_tmp, "/data/options.json")
                    if _assist is not None:
                        _assist._OPEN.update(at=0.0)                # read again on the next turn
                except Exception as e:                              # noqa: BLE001
                    return self._send(502, {"error": "could not save it: %s" % str(e)[:120]})
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit("site", "assist_open", {"on": on, "by": u.get("name") or u.get("id")})
                    except Exception:                               # noqa: BLE001
                        pass
                return self._send(200, {"ok": True, "assist_open": on})
            if parts == ["music", "enabled"]:
                # Flip Core's own music_assistant option so the MA connection is
                # auto-restored on every boot (persisted to the add-on options) —
                # add sets true, remove sets false. Survives HA restarts.
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "Enable-flag is only available on the ProOS box"})
                b = self._body()
                enabled = bool(b.get("enabled"))
                try:
                    opts = {}
                    if os.path.exists("/data/options.json"):
                        with open("/data/options.json") as fp:
                            opts = json.load(fp)
                    opts["music_assistant"] = enabled
                    _sv("POST", "/addons/self/options", {"options": opts})
                    if _cfg is not None:
                        _cfg["music_assistant"] = enabled
                except Exception as e:
                    return self._send(502, {"error": f"could not persist: {e}"})
                # TURNING IT OFF FORGETS IT (register 134). Until now nothing
                # in ProOS cleared its own MA state — the connection, the admin
                # identity, the curated speaker allowlist and the genre picks
                # all survived removal and only died at a factory reset. The
                # allowlist was the trap: player_ids from the OLD instance,
                # silently filtering the wrong set on the NEXT install. A thing
                # installers add and remove must add and remove cleanly.
                cleared = []
                if not enabled:
                    cleared = mastore.forget()
                    if cleared:
                        print("  MA · unlinked, forgot: %s" % ", ".join(cleared),
                              flush=True)
                return self._send(200, {"ok": True, "music_assistant": enabled,
                                        "forgot": cleared})
            if parts == ["music", "install"]:
                # Fresh-box provision: register the MA add-on store repo (idempotent),
                # install the image, set boot=auto, start it. Long-running, so it runs
                # in the background; ProHost polls /integrations (installed→running).
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "Install is only available on the ProOS box"})
                if _addon_state(_MA_ADDON_SLUG) == "started":
                    return self._send(200, {"ok": True, "already_running": True})
                threading.Thread(target=_ma_provision, daemon=True).start()
                return self._send(200, {"ok": True, "installing": True})
            if parts == ["backups", "new"]:
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "Backups are only available on the ProOS box"})
                b = self._body()
                name = (b.get("name") or "").strip() or time.strftime("ProOS %Y-%m-%d %H-%M")
                if b.get("scope") == "ha":
                    data = _sv("POST", "/backups/new/partial",
                               _enc({"name": name, "homeassistant": True, "compressed": True}), timeout=600)
                else:
                    data = _sv("POST", "/backups/new/full",
                               _enc({"name": name, "compressed": True}), timeout=600)
                return self._send(200, data)
            if len(parts) == 3 and parts[0] == "backups" and parts[2] == "restore":
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "Backups are only available on the ProOS box"})
                b = self._body()
                if b.get("confirm") != "RESTORE":
                    return self._send(400, {"error": "restore requires confirm=RESTORE"})
                slug = parts[1]
                info = _sv("GET", f"/backups/{slug}/info")
                is_full = info.get("type") == "full"
                pw = {"password": BACKUP_PASSWORD} if (info.get("protected") and BACKUP_PASSWORD) else {}
                self._send(200, {"ok": True, "restarting": True})
                try:
                    if is_full:
                        _sv("POST", f"/backups/{slug}/restore/full", dict(pw), timeout=900)
                    else:
                        _sv("POST", f"/backups/{slug}/restore/partial",
                            {"homeassistant": True, **pw}, timeout=900)
                except Exception:
                    pass
                return
            if len(parts) == 3 and parts[0] == "backups" and parts[2] == "delete":
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "Backups are only available on the ProOS box"})
                _sv("DELETE", f"/backups/{parts[1]}")
                return self._send(200, {"ok": True})
            if parts in (["sweep", "run"], ["sweep", "config"], ["sweep", "acted"]):
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                from proos import sweep as _sw
                if parts == ["sweep", "acted"]:
                    # Pro's Pair finished and the platform said it worked: that integration's
                    # earlier log words are history (register 665). Recorded only on success.
                    eid = str((self._body() or {}).get("entry_id") or "")
                    if not eid:
                        return self._send(400, {"error": "entry_id required"})
                    _sw.mark_acted(eid)
                    return self._send(200, {"ok": True})
                if parts == ["sweep", "config"]:
                    try:
                        return self._send(200, _sw.save_cfg(self._body() or {}))
                    except ValueError as e:
                        return self._send(400, {"error": str(e)})
                if _sw._running["on"]:
                    return self._send(409, {"error": "a sweep is already running"})
                threading.Thread(target=_sweep_run, args=("manual",), daemon=True,
                                 name="proos-sweep").start()
                return self._send(200, {"ok": True, "state": "running", "watch": "GET /sweep"})
            if parts == ["backups", "config"]:
                # Edit the PLATFORM'S backup schedule (register 662): Pro's partial edit
                # is translated to backup/config/update; the platform keeps everything
                # else it owns (where backups go, the encryption key, which add-ons).
                if not os.environ.get("SUPERVISOR_TOKEN"):
                    return self._send(503, {"error": "Backups are only available on the ProOS box"})
                from proos import platform_backup as _pb
                from proos.ha_ws import ws_command
                try:
                    fields = _pb.update_fields(self._body() or {}, _platform_backup_cfg(), _backup_local_agent())
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": "The box did not say its backup schedule: %s" % e})
                try:
                    if fields:
                        ws_command(_client.base_url, _client._token, "backup/config/update",
                                   timeout=15, **fields)
                    return self._send(200, _platform_backup_cfg())
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": "The box refused the change: %s" % e})
            if parts == ["reset"]:
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                # Destructive: restore the clean baseline. Requires an explicit
                # confirm token in the body (the dashboard also makes the installer
                # type the home name). Recovery backup is taken before anything is
                # touched; the restore runs after the response so the dashboard gets
                # confirmation even though HA Core restarts mid-restore.
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode()) if raw else {}
                except Exception:
                    body = {}
                if body.get("confirm") != "RESET":
                    return self._send(400, {"error": "reset requires confirm=RESET"})
                baseline = reset_prepare()
                self._send(200, {"ok": True, "restarting": True})
                try:
                    reset_restore(baseline)
                except Exception:
                    pass
                return
            if parts == ["factory-reset"]:
                # Destructive: wipe to a brand-new install. OWNER (Developer) only
                # — an installer must not be able to wipe their own commission.
                # Explicit confirm token; recovery backup taken inside factory_reset.
                u = getattr(self, "_user", None)
                if not (u and u.get("is_owner")):
                    return self._send(403, {"error": "Developer access required"})
                body = self._body() or {}
                if body.get("confirm") != "FACTORY":
                    return self._send(400, {"error": "factory reset requires confirm=FACTORY"})
                clear_data = bool(body.get("clear_proos_data"))
                keep_auth = bool(body.get("keep_auth"))  # test only: keep logins/tokens
                self._send(200, {"ok": True, "restarting": True})
                try:
                    factory_reset(clear_proos_data=clear_data, keep_auth=keep_auth)
                except Exception:
                    pass
                return
            if parts == ["homekit", "brand"]:
                # White-label the HomeKit bridge to 'ProOS' (see _homekit_brand).
                # The dashboard calls this right after publishing a bridge so the
                # customer pairs with 'ProOS', not 'HASS Bridge'. Renames in the
                # config-entries store, then restarts HA so the change loads.
                body = self._body()
                # 968w: let the platform's own pending save land first. Publish creates the bridge and retitles it a
                # moment before this call; the platform saves its entries a beat later and again as it stops, from
                # memory — a write made inside that beat was overwritten and the bridge kept "HASS Bridge" (seen on
                # Dave's box, 20 Oct: the first brand did not stick, the second did).
                time.sleep(3)
                try:
                    res = _homekit_brand(
                        name=(body.get("name") or "ProOS"),
                        title=(body.get("title") or "ProOS Apple Home"),
                        entry_id=body.get("entry_id"),
                    )
                except FileNotFoundError:
                    return self._send(503, {"error": "config-entries store not visible"})
                except PermissionError:
                    return self._send(503, {"error": "config dir is read-only — set "
                                                     "homeassistant_config:rw and rebuild Core"})
                except Exception as e:
                    return self._send(500, {"error": str(e)})
                renamed = res["renamed"]
                # Restart if anything changed — a filter clamp with no rename
                # still needs a restart to load (HA reads options at startup).
                do_restart = bool(res["changed"]) and body.get("restart", True)
                self._send(200, {"ok": True, "renamed": renamed, "restarting": do_restart})
                if do_restart:
                    # Response already flushed; restart in the background so the
                    # dashboard isn't held open for the full core boot.
                    threading.Thread(
                        target=lambda: _sv("POST", "/core/restart"), daemon=True
                    ).start()
                return
            if parts == ["homekit", "cameras"]:
                # 970s: Pro's camera choice for ProOS Cameras {cameras:[camera entity ids]} — installs the add-on from
                # this box's ProOS repository if needed (in the background; it builds on the box), sets its list in
                # its own options, starts or restarts it. The list lives in the add-on's options, nowhere else.
                from proos import proscams as _pc
                body = self._body()
                cams = body.get("cameras")
                if not isinstance(cams, list):
                    return self._send(400, {"error": "cameras must be a list"})
                sec = body.get("secure_video")          # 970jj: which are Secure Video; absent = keep the add-on's own
                try:
                    return self._send(200, _pc.apply(_sv, cams, secure=sec if isinstance(sec, list) else None))
                except Exception as e:                               # noqa: BLE001
                    return self._send(502, {"error": str(e)[:200]})
            if parts == ["homekit", "accessories"]:
                # 970p: make each device Apple pairs on its own (TV, receiver, projector, lock, camera, activity
                # remote) its own accessory, through the platform's own setup and Configure flows. Body:
                # {entities:[...], restart?}. The full wanted set: ProOS's own accessories not in it are removed.
                body = self._body()
                ents = body.get("entities")
                if not isinstance(ents, list):
                    return self._send(400, {"error": "entities must be a list"})
                from proos import platform_entries as _pe

                def _attrs(eid):
                    try:
                        st = _client._req("GET", "/api/states/%s" % eid) or {}
                    except Exception:                                # noqa: BLE001
                        return {}
                    return st.get("attributes") or {}
                try:
                    def _entity_of_entry(entry_id):
                        try:
                            from proos.live_ha import registry_written
                            registry_written()          # the group was made through a flow, not _ws_call
                            for r in (_client.entity_registry() or []):
                                if r.get("config_entry_id") == entry_id:
                                    return r.get("entity_id")
                        except Exception:                            # noqa: BLE001
                            pass
                        return None
                    _al = body.get("alerts")
                    res = _hkacc.reconcile(ents, _pe.entries("homekit"), _client._req, _attrs, time.sleep,
                                           _HA_STORAGE_ENTRIES,
                                           alerts=_al if isinstance(_al, dict) else None,
                                           group_entries=_pe.entries("group"), entity_of_entry=_entity_of_entry,
                                           names_for=body.get("names") if isinstance(body.get("names"), dict) else None)
                except FileNotFoundError:
                    return self._send(503, {"error": "config-entries store not visible"})
                except PermissionError:
                    return self._send(503, {"error": "config dir is read-only — set "
                                                     "homeassistant_config:rw and rebuild Core"})
                except Exception as e:                               # noqa: BLE001
                    return self._send(500, {"error": str(e)})
                # "Expose nothing" on the bridge is a direct write too (the Configure steps cannot say it), so it is
                # made HERE, last, in the same pass as the names: any platform save in between would overwrite it.
                clear = body.get("bridge_clear")
                if clear:
                    try:
                        if not res["named"]:
                            time.sleep(3)    # 968w
                        res["bridge_cleared"] = _homekit_expose([], entry_id=clear)
                        res["restart"] = True
                    except Exception as e:                           # noqa: BLE001
                        res["errors"]["bridge"] = str(e)[:200]
                do_restart = res["restart"] and body.get("restart", True)
                self._send(200, dict(res, ok=not res["errors"], restarting=bool(do_restart)))
                if do_restart:
                    threading.Thread(target=lambda: _sv("POST", "/core/restart"), daemon=True).start()
                return
            if parts == ["homekit", "expose"]:
                # Opt-in allow-list: set exactly which entities the bridge
                # exposes. Body: {entities:[...], entry_id?, restart?}. An empty
                # list exposes NOTHING. The dashboard calls this on publish (with
                # []) and on every Save of the device switchboard (with the
                # enabled set), so step 3 is the single source of truth.
                body = self._body()
                ents = body.get("entities")
                if not isinstance(ents, list):
                    return self._send(400, {"error": "entities must be a list"})
                time.sleep(3)   # 968w: the platform's pending save lands first (see homekit/brand)
                try:
                    updated = _homekit_expose(ents, entry_id=body.get("entry_id"))
                except FileNotFoundError:
                    return self._send(503, {"error": "config-entries store not visible"})
                except PermissionError:
                    return self._send(503, {"error": "config dir is read-only — set "
                                                     "homeassistant_config:rw and rebuild Core"})
                except Exception as e:
                    return self._send(500, {"error": str(e)})
                do_restart = bool(updated) and body.get("restart", True)
                self._send(200, {"ok": True, "updated": updated,
                                 "count": len(ents), "restarting": do_restart})
                if do_restart:
                    threading.Thread(
                        target=lambda: _sv("POST", "/core/restart"), daemon=True
                    ).start()
                return
            if parts == ["users"]:
                if not users:
                    return self._send(503, {"error": "user module not loaded"})
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body()
                name = (b.get("name") or "").strip()
                if not name:
                    return self._send(400, {"error": "name required"})
                try:
                    return self._send(200, users.create_user(
                        _ws_call, name=name, role=b.get("role") or "homeowner",
                        password=(b.get("password") or None), caller_id=u.get("id")))
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            if parts == ["users", "first-password"]:
                # REGISTER 901: the first sign-in's password, set from the app or the browser alike. Only the login
                # Core gave the starter password, only while its flag says it must change; then the SAME confirmation
                # as change-password (the starter must be refused) before the flag is cleared.
                u = getattr(self, "_user", None)
                if not (users and u and provision and proauth is not None):
                    return self._send(403, {"error": "authentication required"})
                if not provision.installer_must_change(u.get("id")):
                    return self._send(409, {"error": "this login has no starter password to replace"})
                b = self._body() or {}
                try:
                    proauth.first_password(u.get("id"), provision.INSTALLER_USERNAME, provision.INSTALLER_DEFAULT_PW,
                                           str(b.get("new_password") or ""))
                except proauth.AuthError as _ae:
                    _k = getattr(_ae, "kind", "")
                    return self._send(400 if _k in ("bad_input", "bad_credentials", "not_you") else 503, {"error": str(_ae)})
                try:
                    proauth.login(provision.INSTALLER_USERNAME, provision.INSTALLER_DEFAULT_PW)
                    return self._send(500, {"error": "the starter password still signs this login in — not changed"})
                except proauth.AuthError as _ae2:
                    if getattr(_ae2, "kind", "") != "bad_credentials":
                        return self._send(503, {"error": "password set, but it can't be confirmed right now — sign in with the new one"})
                provision.clear_installer_must_change(u.get("id"))
                return self._send(200, {"ok": True})
            if parts == ["users", "change-password"]:
                # The password itself is changed client-side via HA's self-service
                # flow (the caller's OWN session — ProCore's admin connection can't
                # call the owner-only admin_change_password). This endpoint only
                # clears the forced-change flag once that has succeeded.
                u = getattr(self, "_user", None)
                if not (users and u):
                    return self._send(403, {"error": "authentication required"})
                # PLAN K3 (3 Oct 2026): CONFIRM, DON'T ASSUME. Any signed-in caller used
                # to clear the flag without the password having changed — the shipped
                # default would then stand on a box in a client's home. If the default
                # still signs this login in, the flag stays.
                # 5 Oct 2026: ONLY a refused password counts as "changed". Any other
                # failure (the platform not answering, Core's auth module missing) is
                # "could not confirm", and the flag stays — unknown is never read as done.
                if not (provision and proauth is not None):
                    return self._send(503, {"error": "can't confirm the password has changed right now — try again"})
                try:
                    _still = proauth.login(provision.INSTALLER_USERNAME, provision.INSTALLER_DEFAULT_PW)
                    if (_still or {}).get("id") == u.get("id"):
                        return self._send(409, {"error": "the default password still signs this login in — "
                                                         "set a new password first"})
                except proauth.AuthError as _ae:
                    if getattr(_ae, "kind", "") != "bad_credentials":
                        return self._send(503, {"error": "can't confirm the password has changed right now — try again"})
                    # the default is refused: the password has changed
                except Exception:                                # noqa: BLE001
                    return self._send(503, {"error": "can't confirm the password has changed right now — try again"})
                if provision:
                    provision.clear_installer_must_change(u.get("id"))
                return self._send(200, {"ok": True})
            if len(parts) == 3 and parts[0] == "users" and parts[2] == "password":
                if not users:
                    return self._send(503, {"error": "user module not loaded"})
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                try:
                    pw = users.set_password(_ws_call, unquote(parts[1]),
                                            (self._body().get("password") or None))
                    return self._send(200, {"ok": True, "password": pw})
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            if len(parts) == 3 and parts[0] == "users" and parts[2] == "role":
                if not users:
                    return self._send(503, {"error": "user module not loaded"})
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                try:
                    _rb = self._body()
                    return self._send(200, users.set_role(
                        _ws_call, unquote(parts[1]), _rb.get("role") or "", caller_id=u.get("id")))
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            if len(parts) == 3 and parts[0] == "areas" and parts[2] == "devices":
                # Pro areas page saves the room-device overlay: a list of
                # {entity_id, excluded?, role?, name?}. Installer-gated. A
                # `name` is the device's REAL name (register 328) — it goes to
                # the registry through roomdevices.rename(), never the overlay.
                u = self._user
                if not (u and (u.get("is_admin") or u.get("is_owner")
                               or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                if not _roomdevices:
                    return self._send(503, {"error": "room devices unavailable"})
                b = self._body() or {}
                _ups = b.get("updates") or []
                if _project_caller(u) == "installer" and _visibility:
                    # an installer may only change what they can see (register 338)
                    _g, _p = _installer_gate(), _platform_resolver()
                    _ups = [x for x in _ups if isinstance(x, dict) and _g(_p(x.get("entity_id")))]
                res = _roomdevices.set_devices(parts[1], _ups,
                                               client=_client)
                if res.get("error"):
                    return self._send(400, res)
                if res.get("errors"):
                    return self._send(502, {"error": "the platform refused the rename",
                                            "errors": res["errors"]})
                # Return the fresh discovered view so the UI repaints from truth.
                view = _roomdevices.discover(_client, parts[1])
                if res.get("renamed"):
                    view["renamed"] = res["renamed"]
                    _bump_state()
                if _project_caller(u) == "installer" and _visibility:
                    _all = view.get("devices") or []
                    view["devices"] = _visibility.veil_devices(_all, _installer_gate())
                    view["withheld"] = len(_all) - len(view["devices"])
                return self._send(200, view)
            if parts == ["rename"]:
                # ONE NAME, from either side (register 328). Pro's device page
                # (Systems › Integrations) and entity page save through here
                # rather than writing the registry themselves, so a bulb renamed
                # anywhere reads the same on its room page, its device page and
                # the platform. Body {entity_id, name} or {device_id, name}.
                # Installer-gated.
                u = self._user
                if not (u and (u.get("is_admin") or u.get("is_owner")
                               or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                if not _roomdevices:
                    return self._send(503, {"error": "rename unavailable"})
                b = self._body() or {}
                if b.get("entity_id"):
                    res = _roomdevices.rename(_client, b.get("entity_id"), b.get("name"))
                elif b.get("device_id"):
                    res = _roomdevices.rename_device(_client, b.get("device_id"), b.get("name"))
                else:
                    return self._send(400, {"error": "entity_id or device_id required"})
                if res.get("error"):
                    return self._send(502 if "refused" in res["error"] else 400, res)
                _bump_state()
                return self._send(200, res)
            if parts == ["widgets", "shared"]:
                # REGISTER 1766 (Dave 9 Dec 2026: adding a widget "needs to be like the App shortcuts and ask if it wants
                # just this device or all devices"). Body: {page, widget} adds it for all dashboards;
                # {page, share, remove:true} takes it off them all. Every open dashboard is told at once.
                from proos import sharedwidgets as _sw
                b = self._body() or {}
                if b.get("remove"):
                    done = _sw.remove(b.get("page"), b.get("share"))
                    if done:
                        _dash_ping("widgets", str(b.get("page") or ""))
                    return self._send(200, {"ok": bool(done)})
                res = _sw.add(b.get("page"), b.get("widget"))
                if res.get("ok"):
                    _dash_ping("widgets", str(b.get("page") or ""))
                return self._send(200 if res.get("ok") else 400, res)
            if len(parts) == 3 and parts[0] == "areas" and parts[2] == "appfavs":
                # Homeowner press-and-hold favourite (add) or widget removal
                # (remove:true). Any signed-in user — same tier as app-launch.
                # register 1045: written to the room's App Shortcuts (Pro's list), built exactly as Pro builds one
                if not _shortcuts:
                    return self._send(503, {"error": "favourites unavailable"})
                try:
                    _fold_old_favourites()
                except Exception:                                    # noqa: BLE001
                    pass
                b = self._body() or {}
                area, app, dev = parts[1], (b.get("app") or "").strip(), (b.get("device") or "").strip()
                if not app or not dev:
                    return self._send(400, {"error": "app and device required"})
                if b.get("remove"):
                    sc = _shortcuts.find(area, app, dev)
                    res = _shortcuts.remove(area, sc["app"], dev) if sc else {"ok": True, "removed": 0}
                else:
                    sc, err = _shortcut_from_device({"app": app, "target": dev, "token": b.get("appid") or ""})
                    if err:
                        return self._send(400, {"error": err})
                    res = _shortcuts.add(area, sc)
                if not res.get("error"):
                    _voice_after_shortcuts(res)                 # register 879: the voice sentences follow the shortcuts
                    _dash_ping("appfavs", area)                 # instant cross-panel sync
                    res["favourites"] = _shortcuts.as_favourites(area)
                return self._send(400 if res.get("error") else 200, res)
            if len(parts) == 3 and parts[0] == "areas" and parts[2] == "app-launch":
                # Dashboard app button: launch an app in the room. Any signed-in
                # user. Body {app, device?}. Returns needs_choice when >1 device
                # can run it (the dashboard then shows a chooser), else launches.
                if not (_appctl and project):
                    return self._send(503, {"error": "app launch unavailable"})
                b = self._body() or {}
                app = (b.get("app") or "").strip()
                if not app:
                    return self._send(400, {"error": "app required"})
                res = _appctl.launch(_client, project, parts[1], app,
                                     device=(b.get("device") or "").strip() or None)
                return self._send(200, res)
            if parts == ["androidtv", "apps", "copy"]:
                # Installer asserts these boxes carry the same apps.
                u = self._user
                if not (u and (u.get("is_admin") or u.get("is_owner")
                               or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                res = _atv_copy_apps((b.get("from") or "").strip(), b.get("to") or [])
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["androidtv", "apps"]:
                # Save the learned app list into the integration's own options.
                u = self._user
                if not (u and (u.get("is_admin") or u.get("is_owner")
                               or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                res = _atv_write_apps((b.get("entity_id") or "").strip(), b.get("apps") or [])
                return self._send(400 if res.get("error") else 200, res)
            # REGISTER 1350 (Dave 15 Nov 08:22: "Only from Connect as it keeps the dashboard our premium look not cheap
            # logos thrown on buttons by an installer"): app tiles, channel logos and the app records are made ONLY on
            # ProOS Connect, and every box mirrors them (proos/tilesync.py). Nothing is added, fetched, changed or
            # removed on a box — each of the box's old write doors answers so, in words.
            if parts in (["apps", "art", "source"], ["apps", "art", "import"], ["apps", "art", "upload"],
                         ["apps", "art", "clear"], ["apps", "art", "restore"], ["apps", "art", "delete"],
                         ["apps", "brands", "add"], ["apps", "brands", "remove"], ["apps", "brands", "restore"]):
                return self._send(410, {"error": "App tiles, channel logos and apps are managed on ProOS Connect "
                                                  "(App Tiles) — every box receives them from there.",
                                        "managed_on": "ProOS Connect"})
            if parts == ["apps", "art", "want"]:
                # 1350: a room page met an app ProOS doesn't know — it goes on ProOS Connect's list, with what was typed
                u = self._user
                if not (u and (u.get("is_admin") or u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                try:
                    from proos import tilesync as _ts
                    res = _ts.ask_for_app(b.get("name") or "", b.get("domain") or "", b.get("ids") or [],
                                          b.get("alias") or "")
                except Exception as e:                           # noqa: BLE001
                    res = {"error": "ProOS Connect could not be reached: %s" % str(e)[:120]}
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "art", "offer"]:
                # 1350: for the move, once — this box's own tiles go to ProOS Connect and wait there for Dave. Owner/tech.
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                try:
                    from proos import tilesync as _ts
                    res = _ts.offer()
                except Exception as e:                           # noqa: BLE001
                    res = {"error": "ProOS Connect could not be reached: %s" % str(e)[:120]}
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "art", "source"]:
                # Look a brand's artwork up by domain. Fetched ONCE here; the
                # finished tile is stored locally and served from the box, so
                # dashboards never depend on an internet connection.
                u = self._user
                # REGISTER 918: getting an app's artwork is commissioning (an installer teaches an app on the room page
                # mid-job) — the same tier as /apps/brands/add. Deleting and clearing artwork stay tech/owner.
                if not (u and (u.get("is_admin") or u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                b = self._body() or {}
                cid = (_appart.client_id(_opt("brandfetch_client_id", "")) if _appart else (_opt("brandfetch_client_id", "") or "").strip())
                res = _appart.fetch_source(b.get("app") or b.get("slug") or "", cid,
                                           domain=(b.get("domain") or "").strip(),
                                           kind=(b.get("kind") or "logo"),
                                           theme=(b.get("theme") or "dark"))
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "art", "import"]:
                # Bulk-add a ZIP of brand logos — how the pack grows quickly.
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                b = self._body() or {}
                res = _appart.import_zip(b.get("zip") or b.get("image") or "")
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "art", "export"]:
                # Pull this install's uploaded tiles back out, to fold into the
                # shipped pack so every future install carries them.
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                res = _appart.export_zip()
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "art", "upload"]:
                # Tile manager upload. Body {name, image:<data-url|b64>}.
                u = self._user
                # REGISTER 918: getting an app's artwork is commissioning (an installer teaches an app on the room page
                # mid-job) — the same tier as /apps/brands/add. Deleting and clearing artwork stay tech/owner.
                if not (u and (u.get("is_admin") or u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                b = self._body() or {}
                res = _appart.save_upload(b.get("name") or b.get("slug") or "",
                                          b.get("image") or "",
                                          origin=(b.get("origin") or "uploaded"))
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "art", "clear"]:
                # Wipe stored artwork. Reversible in one click — every fetched
                # tile can be pulled again.
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                b = self._body() or {}
                res = _appart.clear_all((b.get("what") or "all").strip())
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "art", "restore"]:
                # Bring back a shipped tile that was hidden on this system.
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                b = self._body() or {}
                res = _appart.restore_tile(b.get("slug") or b.get("name") or "")
                return self._send(400 if res.get("error") else 200, res)
            # ── App catalogue on the box (8 Aug 2026) ─────────────────────
            # Everything ProOS knows about an app (name, sort rank, brand
            # domain, device ids) shipped inside the read-only image, so an app
            # ProOS had never heard of needed a Core release before it could be
            # named, matched or auto-fetched. These teach the box on site.
            #
            # TIERS ARE DELIBERATE (Dave, 8 Aug): ADD is reachable by an
            # INSTALLER — they meet unknown apps on the room page mid-commission
            # and must not have to leave the job. REMOVE/RESTORE stay tech/owner
            # (Toolbox) — retiring an app is curation, and an installer mid-job
            # must not remove a brand other rooms rely on. Enforced HERE, not in
            # the UI: the endpoint is the truth.
            if parts == ["apps", "brands", "add"]:
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                b = self._body() or {}
                res = _appart.add_brand(
                    b.get("name") or "", b.get("domain") or "",
                    packages=b.get("packages") or [],
                    aliases=b.get("aliases") or [],
                    ids=b.get("ids") or [])
                if not res.get("error") and _journal_mod:
                    _journal_mod.emit("site", "app_brand", {
                        "action": "added", "slug": res.get("slug"),
                        "domain": res.get("domain"),
                        "by": (self._user or {}).get("name")})
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "brands", "remove"]:
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                b = self._body() or {}
                res = _appart.remove_brand(b.get("slug") or b.get("name") or "")
                if not res.get("error") and _journal_mod:
                    _journal_mod.emit("site", "app_brand", {
                        "action": res.get("action"), "slug": res.get("slug"),
                        "by": (self._user or {}).get("name")})
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "brands", "restore"]:
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                b = self._body() or {}
                res = _appart.restore_brand(b.get("slug") or b.get("name") or "")
                if not res.get("error") and _journal_mod:
                    _journal_mod.emit("site", "app_brand", {
                        "action": "restored", "slug": res.get("slug"),
                        "by": (self._user or {}).get("name")})
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["apps", "art", "delete"]:
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _appart:
                    return self._send(503, {"error": "artwork unavailable"})
                b = self._body() or {}
                res = _appart.delete_tile(b.get("slug") or b.get("name") or "")
                return self._send(400 if res.get("error") else 200, res)
            # ── REGISTER 1059: CAST LINKS (change) ── installer or owner only (ruling 1: linked once by the installer)
            if parts == ["cast_links"]:
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _castlinks:
                    return self._send(503, {"error": "cast links unavailable"})
                b = self._body() or {}
                op = b.get("op") or ""
                if op == "link":
                    seen = _cast_devices()
                    return self._send_res(_castlinks.link(b.get("box") or "", b.get("cast") or "", u.get("name") or u.get("id") or "",
                                                          [x["entity_id"] for x in seen["boxes"]],
                                                          [x["entity_id"] for x in seen["cast_players"]]))
                if op == "unlink":
                    return self._send_res(_castlinks.unlink(b.get("box") or ""))
                return self._send(400, {"error": "unknown cast link action"})
            # ── REGISTER 1053: THE LIVE TV PAGE SENDS A CHANNEL ── any signed-in person (it is the TV's remote). Only a
            # CONFIRMED channel from the TV's own list, or a typed number (digits only), and only to a TV that uses a
            # channel list. The answer is Sent — the TV does not report its channel (register 1047).
            if len(parts) == 4 and parts[0] == "areas" and parts[2] == "channels" and parts[3] == "send":
                if not self._user:
                    return self._send(401, {"error": "sign in first"})
                if not _channels:
                    return self._send(503, {"error": "channels unavailable"})
                b = self._body() or {}
                dev = (b.get("device") or "").strip()
                lid = _channels.list_for_device(dev)
                if not lid:
                    return self._send(400, {"error": "This TV has no channel list yet"})
                name = ""
                if b.get("channel"):
                    c = next((x for x in _channels.confirmed(lid, shown_only=False) if x.get("id") == b.get("channel")), None)
                    if not c:
                        return self._send(400, {"error": "That channel hasn\u2019t been confirmed on this TV"})
                    number, name = c["number"], c["name"]
                else:
                    number = str(b.get("number") or "").strip()
                call, err = _channels.send_command(dev, number, _shortcuts.platform_of(_client, dev) if _shortcuts else "")
                if err:
                    return self._send(400, {"error": err})
                # REGISTER 1107 (Dave 31 Oct 07:41 "make sure all the TVs channels are setup like the streaming apps …
                # turning the TV on if not on like the apps do and if already on then changes"): the room's power step
                # first — the SAME one an app shortcut runs (Watch TV unless the TV confirms it is already on it).
                if _shortcuts:
                    try:
                        _shortcuts.power_room(_client, project, parts[1], dev)
                    except Exception:                            # noqa: BLE001 — power is best-effort, as for apps
                        pass
                try:
                    _client.call_service(call[0], call[1], dev, {k: v for k, v in call[2].items() if k != "entity_id"})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": "The TV didn\u2019t take the command: %s" % e})
                return self._send(200, {"ok": True, "sent": number, "name": name})
            # ── REGISTER 1051: A ROOM'S FAVOURITE CHANNELS (change) ── installer or owner, like App Shortcuts
            if len(parts) == 3 and parts[0] == "areas" and parts[2] == "channels":
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _channels:
                    return self._send(503, {"error": "channels unavailable"})
                b = self._body() or {}
                area, op = parts[1], (b.get("op") or "")
                args = (area, b.get("list") or "", b.get("channel") or "", b.get("device") or "")
                if op == "add":
                    res = _channels.add_fav(*args)
                elif op == "remove":
                    res = _channels.remove_fav(*args)
                elif op == "move":
                    res = _channels.move_fav(*args, step=int(b.get("step") or 0))
                else:
                    return self._send(400, {"error": "unknown favourite action"})
                if not res.get("error"):
                    _dash_ping("channels", area)                # every dashboard and Pro (the live bus) hear it at once
                return self._send_res(res)
            # ── REGISTER 1049: CHANNEL LISTS (change) ── installer (tech) or owner only, like App Shortcuts
            if parts and parts[0] == "channels" and len(parts) in (2, 3):
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _channels:
                    return self._send(503, {"error": "channels unavailable"})
                b = self._body() or {}
                who = (u.get("name") or u.get("id") or "")
                if parts == ["channels", "new"]:
                    return self._send_res(_channels.create(b.get("service") or "", b.get("region") or "",
                                                           b.get("name") or "", b.get("used_by") or [],
                                                           b.get("start") or "empty", by=who))
                lid = parts[1]
                act = parts[2] if len(parts) == 3 else (b.get("op") or "")
                if act == "used_by":
                    return self._send_res(_channels.set_used_by(lid, b.get("used_by") or []))
                if act == "rename":
                    return self._send_res(_channels.rename(lid, b.get("name") or ""))
                if act == "remove_list":
                    return self._send_res(_channels.remove_list(lid))
                if act == "undo_remove":                       # register 1097: Undo a deleted list
                    return self._send_res(_channels.undo_remove(lid))
                if act == "add":
                    return self._send_res(_channels.add_channel(lid, b))
                cid = (b.get("channel") or "").strip()
                if act == "update":
                    return self._send_res(_channels.update_channel(lid, cid, b.get("fields") or {}))
                if act == "remove":
                    return self._send_res(_channels.remove_channel(lid, cid))
                if act == "unconfirm":
                    return self._send_res(_channels.unconfirm(lid, cid))
                if act in ("send", "confirm"):
                    lst = _channels.get(lid)
                    c = next((x for x in (lst or {}).get("channels", []) if x.get("id") == cid), None)
                    dev = (b.get("device") or "").strip()
                    if not c:
                        return self._send(400, {"error": "No such channel"})
                    if dev not in (lst.get("used_by") or []):
                        return self._send(400, {"error": "That TV doesn\u2019t use this list"})
                    key = (lid, cid, dev, c["number"])
                    if act == "confirm":
                        return self._send_res(_channels.confirm(lid, cid, who, dev, sent=key in _CH_SENT))
                    call, err = _channels.send_command(dev, c["number"], _shortcuts.platform_of(_client, dev) if _shortcuts else "")
                    if err:
                        return self._send(400, {"error": err})
                    try:
                        _client.call_service(call[0], call[1], dev, {k: v for k, v in call[2].items() if k != "entity_id"})
                    except Exception as e:                       # noqa: BLE001
                        return self._send(502, {"error": "The TV didn\u2019t take the command: %s" % e})
                    _CH_SENT[key] = time.time()
                    # SENT, never "on": the TV does not report its channel (register 1047), so nothing is claimed
                    return self._send(200, {"ok": True, "sent": c["number"], "note": "Sent %s to the TV — look, then confirm" % c["number"]})
                return self._send(400, {"error": "unknown channel action"})
            if len(parts) == 3 and parts[0] == "shortcuts" and parts[2] == "launch":
                # Dashboard app tile: launch a room's shortcut. Any signed-in user
                # (homeowner surface). Uses the STORED shortcut so an installer's
                # token override is honoured; builds one only if not yet saved.
                if not _shortcuts:
                    return self._send(503, {"error": "shortcuts unavailable"})
                area = parts[1]
                b = self._body() or {}
                app = (b.get("app") or "").strip()
                target = (b.get("target") or "").strip()
                sc = next((x for x in _shortcuts.room(area)
                           if x.get("app") == app and x.get("target") == target), None)
                # REGISTER 918: an app tile pinned to a room page carries the app's NAME ("Netflix"), not its slug — find
                # the room's stored shortcut by name too, so the tile launches exactly what the installer set up and tested.
                if not sc and app and target:
                    sc = _shortcuts.find(area, app, target)
                if not sc:
                    sc, err = _shortcuts.from_request(_client, b)
                    if err:
                        return self._send(400, {"error": err})
                return self._send(200, _shortcuts.launch(_client, project, area, sc))
            if len(parts) == 3 and parts[0] == "shortcuts" and parts[2] == "learn":
                # REGISTER 918: Learn from Device. The installer opens the app on an Android TV box with its remote;
                # this reads what the box says it is on (app_id = the package) and teaches the platform's own entry,
                # exactly as the watching loop does (register 442) — only now, on demand, with the answer said.
                u = self._user
                if not (u and (u.get("is_admin") or u.get("is_owner")
                               or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "installer access required"})
                tgt = ((self._body() or {}).get("target") or "").strip()
                return self._send(200, _atv_learn_now(tgt))
            if len(parts) == 3 and parts[0] == "shortcuts" \
                    and parts[2] in ("add", "remove", "reorder", "test"):
                # Room app-shortcut setup (Pro). Tech/owner only. 'test' fires the
                # launch on the device now — the same path a widget tap runs.
                u = self._user
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if not _shortcuts:
                    return self._send(503, {"error": "shortcuts unavailable"})
                area = parts[1]
                action = parts[2]
                b = self._body() or {}
                if action == "reorder":
                    res = _shortcuts.reorder(area, b.get("order") or [])
                    _dash_ping("appfavs", area)                 # register 1045: every dashboard's room page follows Pro
                    return self._send(200, res)
                if action == "remove":
                    res = _shortcuts.remove(area, (b.get("app") or "").strip(), (b.get("target") or "").strip())
                    _voice_after_shortcuts(res)                 # register 879: the sentences follow the shortcuts
                    _dash_ping("appfavs", area)                 # register 1045: off every dashboard's room page too
                    return self._send(200, res)
                # REGISTER 918 / 1045: only what the device itself has, built the one way a dashboard favourite is too
                sc, err = _shortcut_from_device(b)
                if err:
                    return self._send(400, {"error": err})
                if action == "test":
                    return self._send(200, _shortcuts.launch(_client, project, area, sc))
                res = _shortcuts.add(area, sc)
                if not res.get("error"):
                    _voice_after_shortcuts(res)                 # register 879: a shortcut added in Pro is a voice command now
                    _dash_ping("appfavs", area)                 # register 1045: on every dashboard's room page at once
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["scenes", "photo"]:
                # Set/remove a scene's photo + display-name override. Homeowner
                # editing (dashboard) and the assistant both write here. Body:
                #   {entity_id, photo:<url|catalog-key>} — pick a curated style
                #   {entity_id, upload:<data-url|b64>} — homeowner's own photo
                #   {entity_id, generate:<mood>} — AI-generate (if key set)
                #   {entity_id, name:<str>} — rename override
                #   {entity_id, remove:true} — clear
                if not _scenephotos:
                    return self._send(503, {"error": "scene photos unavailable"})
                b = self._body() or {}
                eid = (b.get("entity_id") or "").strip()
                if not eid:
                    return self._send(400, {"error": "entity_id required"})
                if b.get("remove"):
                    return self._send(200, _scenephotos.remove(eid))
                slug = re.sub(r"[^a-z0-9_]+", "_", eid.split(".", 1)[-1].lower()) or "scene"
                photo = b.get("photo")
                # "" is Remove — it clears the override so the curated photo
                # matched to the scene's name shows again. Matching an empty
                # string would hand back the catch-all and call it a choice.
                if photo is not None and str(photo).strip() and \
                        not str(photo).startswith(("http", "/local/", "/api/image/serve/")):
                    photo = _scenephotos.match(photo)   # a catalog key
                if photo is None and b.get("upload"):
                    photo = _scenephotos.save_upload(slug, b.get("upload"))
                    if not photo:
                        return self._send(400, {"error": "couldn't read the uploaded image"})
                if photo is None and b.get("generate"):
                    # MIRRORS /rooms/art (Dave, 19 Aug: "mirror the room
                    # background editor"). No image key is not a failure — the
                    # room editor answers with a matched curated style and says
                    # so, and this now does the same. A scene that asked for a
                    # picture gets a picture.
                    ik = _assist._image_key(None) if _assist else ""
                    if not ik:
                        _c = _scenephotos.match(b.get("generate")
                                                or b.get("name") or "scene")
                        return self._send(200, dict(
                            _scenephotos.set_photo(eid, photo=_c,
                                                   name=b.get("name")),
                            origin="curated",
                            error="no image key configured"))
                    png, err = _scenephotos.generate(
                        _scenephotos.build_prompt(b.get("name") or "scene", b.get("generate")), ik)
                    photo = _scenephotos.save_generated(slug, png) if png else None
                    if not photo:
                        return self._send(502, {"error": "generation failed: %s" % err})
                    return self._send(200, dict(
                        _scenephotos.set_photo(eid, photo=photo,
                                               name=b.get("name")),
                        origin="generated"))
                return self._send(200, _scenephotos.set_photo(eid, photo=photo, name=b.get("name")))
            if parts == ["scenes", "art"]:
                # THE SAME ENDPOINT AS /rooms/art, FOR A SCENE. Generates and
                # hands the PNG back as base64 — IT STORES NOTHING. That is the
                # whole point of mirroring the room editor: the picture is
                # staged in the preview and only written when the person
                # presses Save, so backing out costs nothing.
                #   {name, describe}          -> generate
                # No image key is not a failure: it answers with the matched
                # curated style and says so, exactly as /rooms/art does.
                if not _scenephotos:
                    return self._send(503, {"error": "scene photos unavailable"})
                b = self._body() or {}
                nm = (b.get("name") or "").strip()
                desc = (b.get("describe") or "").strip()
                if not nm and not desc:
                    return self._send(400, {"error": "name or describe required"})
                ik = _assist._image_key(None) if _assist else ""
                if not ik:
                    return self._send(200, {
                        "url": _scenephotos.match(desc or nm),
                        "origin": "curated",
                        "error": "no image key configured"})
                png, err = _scenephotos.generate(
                    _scenephotos.build_prompt(nm or "scene", desc), ik)
                if not png:
                    return self._send(502, {"error": "generation failed: %s" % err})
                import base64 as _b64s
                return self._send(200, {"b64": _b64s.b64encode(png).decode(),
                                        "origin": "generated"})
            if parts == ["photos", "used"]:
                # REGISTER 1282 — Unsplash's rule: when a person picks a photo, tell Unsplash (it counts the use).
                from proos import photosearch as _ps
                b = self._body() or {}
                return self._send(200, _ps.track_use((b.get("track") or ""), _assist._photo_key(None) if _assist else ""))
            if parts == ["rooms", "art"]:
                # Generate a room background from the room's NAME and hand the
                # PNG back as base64. Pro uploads it to HA and writes it to the
                # area picture — so the dashboard serves it like any other room
                # image, and any later upload simply replaces it.
                #   {area_id, name}            -> generate
                #   {area_id, name, curated:1} -> keyless: return the curated URL
                if _roomart is None:
                    return self._send(503, {"error": "roomart unavailable"})
                b = self._body() or {}
                nm = (b.get("name") or "").strip()
                if not nm:
                    return self._send(400, {"error": "name required"})
                if b.get("curated"):
                    return self._send(200, {"url": _roomart.photo_for(nm),
                                            "icon": _roomart.icon_for(nm),
                                            "origin": "curated"})
                ik = _assist._image_key(None) if _assist else ""
                if not ik:
                    return self._send(400, {"error": "no image key configured",
                                            "url": _roomart.photo_for(nm),
                                            "icon": _roomart.icon_for(nm),
                                            "origin": "curated"})
                if not _scenephotos:
                    return self._send(503, {"error": "image engine unavailable"})
                png, err = _scenephotos.generate(
                    _roomart.build_prompt(nm, b.get("describe")), ik)
                if not png:
                    return self._send(502, {"error": "generation failed: %s" % err})
                import base64 as _b64
                if _journal_mod is not None:
                    _journal_mod.emit(b.get("area_id") or "site", "room_art",
                                      {"room": nm, "origin": "generated"})
                return self._send(200, {"b64": _b64.b64encode(png).decode(),
                                        "icon": _roomart.icon_for(nm),
                                        "origin": "generated"})
            if parts == ["speaker", "apple-token"]:
                # Music design stage 4 (register 759; Dave's ruling 3: "installer pasted now, ProOS Connect
                # later"). The installer pastes the token made on their Mac from the Protech key; Core reads
                # what it says (whose key, when it ends), refuses one that isn't a token or has expired, and
                # stores only the token. {"token": ""} clears it. Installer only.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner") or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                from proos import applemusic as _am
                try:
                    if not str(b.get("token") or "").strip():
                        return self._send(200, _am.clear_token())
                    return self._send(200, _am.save_token(b.get("token")))
                except _am.AppleMusicError as e:
                    return self._send(400, {"error": str(e)})
            if parts[:3] == ["speakers", "music", "connect"] and len(parts) in (3, 4) and parts[3:] in ([], ["finish"]):
                # SIGN-INS OF PROOS'S OWN (registers 775–778). Dave, 12 Oct: "I want any signins to be on
                # both" — so a household power, like play: any signed-in person may start one from the Music
                # page or Pro. The person signs in on the service's OWN page; ProOS never sees a password.
                # connect → the page to open; connect/finish → kept once they've signed in, else waiting.
                b = self._body() or {}
                _eid = str(b.get("entity_id") or "")
                if not _eid.startswith("media_player.") or not b.get("service_id"):
                    return self._send(400, {"error": "entity_id and service_id required"})
                try:
                    from proos import speakermusic as _spm0
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    if not hasattr(_spm, "connect_begin"):
                        return self._send(400, {"error": "this speaker's services are signed in from its own app"})
                    if parts[3:] == ["finish"]:
                        return self._send(200, _spm.connect_finish(_sp, int(b["service_id"])))
                    return self._send(200, _spm.connect_begin(_sp, int(b["service_id"])))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"ok": False, "error": str(e)[:300]})
            if parts[:3] == ["speakers", "music", "queue"] and len(parts) == 4 and parts[3] in ("remove", "move", "play", "clear"):
                # register 790: change the speaker's own queue — remove, move one item, or play from it;
                # register 792: clear it (stopping Core's own fill first)
                b = self._body() or {}
                _eid = str(b.get("entity_id") or "")
                if not _eid.startswith("media_player.") or (parts[3] != "clear" and not b.get("item")):
                    return self._send(400, {"error": "entity_id and item required"})
                try:
                    from proos import speakermusic as _spm0
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    if parts[3] == "clear":
                        return self._send(200, _spm.queue_clear(_sp))
                    if parts[3] == "remove":
                        return self._send(200, _spm.queue_remove(_sp, b["item"]))
                    if parts[3] == "move":
                        return self._send(200, _spm.queue_move(_sp, b["item"], int(b.get("pos_shift") or 0)))
                    return self._send(200, _spm.queue_play(_sp, b["item"]))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"ok": False, "error": str(e)[:300]})
            if parts in (["speakers", "apple", "me"], ["speakers", "apple", "me", "signout"]):
                # register 843: keep (or forget) THIS person's Apple Music sign-in, handed over by the ProOS app.
                u = getattr(self, "_user", None)
                if not (u and u.get("id")):
                    return self._send(403, {"error": "sign in to ProOS first"})
                from proos import applemusic as _am
                try:
                    if len(parts) == 4:
                        return self._send(200, _am.clear_person(u.get("id")))
                    st = _am.save_person(u.get("id"), (self._body() or {}).get("user_token"))
                    if _journal_mod is not None:
                        try:
                            _journal_mod.emit("site", "apple_music_signin", {"by": u.get("name") or u.get("id")})
                        except Exception:                        # noqa: BLE001
                            pass
                    return self._send(200, st)
                except Exception as e:                           # noqa: BLE001
                    return self._send(400, {"error": str(e)[:300]})
            if parts == ["speakers", "music", "favourites", "add"]:
                # register 841: add an item to the speaker's own favourites (Sonos). Household power, like the queue;
                # said added only when the speaker returns the new favourite AND it is in the speaker's own list.
                b = self._body() or {}
                _eid = str(b.get("entity_id") or "")
                if not _eid.startswith("media_player.") or not (b.get("service_id") and b.get("item")):
                    return self._send(400, {"error": "entity_id, service_id and item required"})
                try:
                    from proos import speakermusic as _spm0
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    _acct = b.get("account")
                    return self._send(200, _spm.add_favourite(_sp, int(b["service_id"]), str(b["item"]),
                                                              int(_acct) if _acct not in (None, "") else None,
                                                              _home_time_zone()))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"ok": False, "error": str(e)[:300]})
            if parts[:3] == ["speakers", "music", "playlists"] and len(parts) == 4 and parts[3] in ("add", "save_queue"):
                # register 828: add a song/album/playlist to one of the speaker's own playlists (Sonos), or save the
                # whole queue as a new playlist (HEOS). Household power, like the queue. The answer is the speaker's.
                b = self._body() or {}
                _eid = str(b.get("entity_id") or "")
                if not _eid.startswith("media_player.") or (parts[3] == "add" and not (b.get("service_id") and b.get("item"))):
                    return self._send(400, {"error": "entity_id (and for add: service_id and item) required"})
                try:
                    from proos import speakermusic as _spm0
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    if parts[3] == "save_queue":
                        return self._send(200, _spm.save_queue(_sp, str(b.get("title") or "")))
                    _acct = b.get("account")
                    return self._send(200, _spm.add_to_playlist(
                        _sp, int(b["service_id"]), str(b["item"]), str(b.get("playlist_id") or "") or None,
                        str(b.get("title") or ""), int(_acct) if _acct not in (None, "") else None, _home_time_zone()))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"ok": False, "error": str(e)[:300]})
            if parts == ["speakers", "group", "volume"]:
                # REGISTER 1592: set the group's own volume through the speaker's own group control — one of
                # {"step": ±1…5} (a press of − / +), {"volume": 0-100} (a slide), {"mute": true|false}. Household power.
                b = self._body() or {}
                _eid = str(b.get("entity_id") or "")
                if not _eid.startswith("media_player."):
                    return self._send(400, {"error": "entity_id (a speaker) required"})
                try:
                    from proos import speakermusic as _spm0, speakergroup as _sg
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    if "step" in b:
                        return self._send(200, _sg.step(_sp, b.get("step")))
                    if "volume" in b:
                        return self._send(200, _sg.set_volume(_sp, b.get("volume")))
                    if "mute" in b:
                        return self._send(200, _sg.set_mute(_sp, bool(b.get("mute"))))
                    return self._send(400, {"error": "one of step, volume or mute required"})
                except Exception as e:                           # noqa: BLE001
                    return self._send(200, {"ok": False, "reason": str(e)[:200]})
            if parts == ["speakers", "music", "play"]:
                # Music design stage 1 (register 748): play an item on the speaker with the
                # home's own account. Household power, like music/play. The answer is the
                # SPEAKER's own state; a refusal is the speaker's or the service's words.
                b = self._body() or {}
                _eid = str(b.get("entity_id") or "")
                if not _eid.startswith("media_player.") or not b.get("service_id") or not b.get("item"):
                    return self._send(400, {"error": "entity_id, service_id and item required"})
                try:
                    from proos import speakermusic as _spm0
                    _spm, _sp = _spm0.for_speaker(_client, _speaker_net_info(), _eid)
                    _acct = b.get("account")
                    # register 785: "next" / "add" put it in the speaker's own queue; anything else plays now.
                    _mode = b.get("mode") if b.get("mode") in ("next", "add") else "now"
                    with _spm0.as_person((getattr(self, "_user", None) or {}).get("id")):     # register 843
                        return self._send(200, _spm.play(_sp, int(b["service_id"]), str(b["item"]),
                                                         int(_acct) if _acct not in (None, "") else None,
                                                         _home_time_zone(), mode=_mode))
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"ok": False, "error": str(e)[:300]})
            if parts == ["speaker", "proof"]:
                # REGISTER 741: the speaker's own music services, proved from Core on the box.
                # Installer only; reads unless "play" is asked for.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                try:
                    from proos import speakermusic as _spm
                    _ni = _speaker_net_info()
                    res = _spm.proof(_client, _ni, str(b.get("entity_id") or "").strip(),
                                     time_zone=_home_time_zone(),
                                     service=str(b.get("service") or "Spotify"),
                                     account=(str(b.get("account") or "").strip() or None),
                                     term=str(b.get("term") or "relaxing"),
                                     play=bool(b.get("play")),
                                     say=lambda m: print(m, flush=True))
                    return self._send(200, res)
                except Exception as e:  # noqa: BLE001
                    return self._send(200, {"ok": False, "lines": ["STOP: %s" % e]})
            if parts and parts[0] == "matterhub":
                # 1330 (plan item 24): make or remove the ProOS Bridge on the Matter Hub, from inside the box.
                if _project_caller(getattr(self, "_user", None)) is None:
                    return self._send(403, {"error": "installer access required"})
                from proos import matterhub as _mh
                from proos import platformaddr as _pa
                _hub = _mh.Hub(_sv, _pa.base)
                b = self._body() or {}
                try:
                    if parts == ["matterhub", "test"]:
                        return self._send(200, {"made": _mh.make_test_bridge(_hub, b.get("area_id"))})
                    if len(parts) == 3 and parts[2] == "remove":
                        return self._send(200, {"removed": _mh.remove_bridge(_hub, parts[1])})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                except Exception as e:                               # noqa: BLE001
                    return self._send(502, {"error": "the Matter Hub did not take it: %s" % str(e)[:160]})
                return self._send(404, {"error": "unknown"})
            if parts and parts[0] == "triggers":
                # 1328 (plan F23): make, remove or test an Outside Trigger — a platform automation with a webhook trigger.
                if _project_caller(getattr(self, "_user", None)) is None:
                    return self._send(403, {"error": "installer access required"})
                from proos import triggers as _trg
                b = self._body() or {}
                try:
                    if parts == ["triggers"]:
                        return self._send(200, {"made": _trg.create(_client, b.get("name"), b.get("target"))})
                    if len(parts) == 3 and parts[2] == "remove":
                        return self._send(200, {"removed": _trg.remove(_client, parts[1])})
                    if len(parts) == 3 and parts[2] == "test":
                        _t = next((t for t in _trg.listing(_client) if t["id"] == parts[1]), None)
                        if not _t:
                            return self._send(404, {"error": "no such Outside Trigger"})
                        _trg.test(_client, _t["webhook_id"])
                        return self._send(200, {"tested": True, "target": _t.get("target")})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                except Exception as e:                               # noqa: BLE001
                    return self._send(502, {"error": "the platform did not take it: %s" % str(e)[:160]})
                return self._send(404, {"error": "unknown"})
            # ── A CLIENT'S VOICE BECOMES TEXT (register 240) ──────────────
            # Dave's ruling, 19 Aug: the platform's own transcriber — the one
            # his box is already set up for, reading en-AU, which we read off
            # the box before offering it. Core holds the audio only for as
            # long as it takes to stream it through and never writes it down.
            #
            # OPEN TO EVERYONE SIGNED IN. Speaking to Assist is a household
            # power in every tier; the tool gates decide what the words may
            # then DO, exactly as they do for typing.
            if parts == ["assist", "transcribe"]:
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                audio, err = self._raw_body()
                if err:
                    return self._send(400, {"error": err})
                try:
                    from proos.ha_ws import stt_transcribe as _stt
                    out = _stt(_cfg["base_url"], _cfg["token"], audio)
                except Exception as e:                           # noqa: BLE001
                    # THE REASON TRAVELS. A voice button that just goes grey
                    # teaches an installer nothing; "no speech-to-text engine
                    # set" sends him to the right screen.
                    return self._send(502, {"error": str(e)})
                # THE AUDIT TRAIL SAYS AUDIO LEFT THE HOUSE — and says it
                # WITHOUT the words. Where a client's voice went is the
                # installer's business; what they said is not. Seconds are
                # computed from the format, not guessed.
                try:
                    if _journal_mod is not None:
                        _journal_mod.emit("site", "transcribe", {
                            "engine": out.get("engine"),
                            "language": out.get("language"),
                            "seconds": round(len(audio) / 32000.0, 1),
                            "heard_words": len((out.get("text") or "").split()),
                            "by": u.get("name") or u.get("id")})
                except Exception:                                # noqa: BLE001
                    pass
                return self._send(200, out)
            # ── THE HOME'S VOICE FOR A SCREEN (register 346) ─────────────
            # Dave: one voice, decided in Pro, never set on a device. The
            # page asks for the answer as audio; Core makes it with the
            # product's engine/voice/language and hands the bytes back.
            # OPEN TO EVERYONE SIGNED IN, like transcribe. The audit trail
            # says the words went to the voice engine — count, not words.
            if parts == ["assist", "speak"]:
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                b = self._body() or {}
                try:
                    # REGISTER 487: from the head start when Assist already
                    # began making it, otherwise made now, exactly as before.
                    ctype, data, _early, out = _speak_take(b.get("text"))
                    out = dict(out or {}, early=_early)
                except ConnectionError as e:
                    return self._send(502, {"error": str(e)})
                except Exception as e:                           # noqa: BLE001
                    return self._send(502, {"error": str(e)[:200]})
                try:
                    if _journal_mod is not None:
                        _journal_mod.emit("site", "speak_glass", {
                            "engine": out.get("engine"), "voice": out.get("voice"),
                            "language": out.get("language"), "words": out.get("words"),
                            "early": out.get("early"),
                            "by": u.get("name") or u.get("id")})
                except Exception:                                # noqa: BLE001
                    pass
                return self._send_bytes(200, ctype, data)
            # ── Pro Assist AI gateway ──
            if parts == ["assist", "tryit"]:
                # REGISTER 736: Pro's Try a Command box — a dry run, nothing is switched.
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                b = self._body() or {}
                try:
                    return self._send(200, _assist.try_it(
                        _client, _ws_call, project,
                        {"id": u.get("id"), "name": u.get("name"),
                         "is_admin": bool(u.get("is_admin")), "is_owner": bool(u.get("is_owner"))},
                        str(b.get("text") or "")))
                except Exception as e:  # noqa: BLE001
                    return self._send(200, {"error": str(e)})
            if parts == ["assist", "realtime", "trace"]:
                # REGISTER 1154: a Talk Live press's trace from the phone — kept in memory (last 400 lines), never on disk.
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                b = self._body() or {}
                import collections as _col
                tr = globals().get("_RT_TRACE")
                if tr is None:
                    tr = globals()["_RT_TRACE"] = _col.deque(maxlen=400)
                stamp = time.strftime("%H:%M:%S")
                who = str(u.get("name") or u.get("id") or "?")[:24]
                for ln in (b.get("lines") or [])[:60]:
                    tr.append("%s %s | %s" % (stamp, who, str(ln)[:400]))
                return self._send(200, {"ok": True})
            if parts == ["assist", "realtime", "clip"]:
                # REGISTER 1204 — WHAT THE PROVIDER ACTUALLY HEARD: the app's last 30 s of exactly the audio it sent,
                # as a WAV, handed over when a Live press ends. Memory only, the last three, never on disk.
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                raw, err = self._raw_body()
                if err:
                    return self._send(400, {"error": err})
                if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE" or len(raw) < 44:
                    return self._send(400, {"error": "not a WAV recording"})
                import collections as _col
                cl = globals().get("_RT_CLIPS")
                if cl is None:
                    cl = globals()["_RT_CLIPS"] = _col.deque(maxlen=3)
                rate = int.from_bytes(raw[24:28], "little") or 24000
                cl.append({"at": time.strftime("%H:%M:%S"), "who": str(u.get("name") or u.get("id") or "?")[:24],
                           "seconds": round((len(raw) - 44) / 2.0 / rate, 1), "wav": raw})
                return self._send(200, {"ok": True})
            if parts == ["assist", "realtime", "usage"]:
                # REGISTER 1151: the page hands Core each finished response's token counts (and a session's seconds);
                # Core keeps the day's line. REGISTER 1153: anyone Talk Live is on for (the home's minutes, one ledger).
                u = getattr(self, "_user", None)
                from proos import realtime as _rtu
                if not (u and _assist and _rtu.available_for(_assist.load_config(), u)[0]):
                    return self._send(403, {"error": "Talk Live is not on for you"})
                b = self._body() or {}
                from proos import aiusage as _aiu
                row = _aiu.record("realtime", usage=b.get("usage") or None, seconds=float(b.get("seconds") or 0),
                                  session=bool(b.get("session")))
                return self._send(200, {"ok": True, "today": row})
            if parts == ["assist", "realtime", "say"]:
                # REGISTER 1157 — Dave 20:43: "no voice through the speakers only on my phone" → "Both": each finished
                # Talk Live answer is ALSO spoken in the room, through the room's own voice road (_assist_speak: the
                # commissioned audio endpoint, the room's voice volume, the home's voice) — the same one the room mic's
                # replies use. Nothing new is built; the reason it did not speak is returned in words.
                u = getattr(self, "_user", None)
                from proos import realtime as _rts2
                if not (u and _assist and _rts2.available_for(_assist.load_config(), u)[0]):
                    return self._send(403, {"error": "Talk Live is not on for you"})
                b = self._body() or {}
                aid = (b.get("area_id") or "").strip()
                return self._send(200, {"spoke": _assist_speak({"area_id": aid} if aid else {}, str(b.get("text") or ""))})
            if parts in (["assist", "realtime", "session"], ["assist", "realtime", "tool"]):
                # REGISTER 1148: the realtime voice prototype — the provider hears and speaks, ProOS Assist is the brain.
                # Owner and tech only while it is a prototype. The home's key never leaves the box: the session route
                # hands the browser a short-lived key; every tool the model calls comes back here and runs through
                # Assist's own ToolRunner (consent, house rules, hidden-from-Assist, a TV's own switches, read-back).
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                from proos import realtime as _rt
                _cfg = _assist.load_config()
                _ok, _why = _rt.available_for(_cfg, u or {})
                if not (u and _ok):                              # register 1153: everyone, unless switched off
                    return self._send(403, {"error": _why or "sign in first"})
                b = self._body() or {}
                uinfo = {"id": u.get("id"), "name": u.get("name"), "is_admin": bool(u.get("is_admin")),
                         "is_owner": bool(u.get("is_owner")), "tech": bool(users and users.is_tech(u.get("id")))}
                where = {}
                aid = (b.get("area_id") or "").strip()
                if aid:
                    where = {"area_id": aid, "confidence": "certain", "area_name": aid}
                    try:
                        for a in (_client.area_registry() or []):
                            if a.get("area_id") == aid:
                                where["area_name"] = a.get("name") or aid
                        _c = _assist._room_contents(_client, project, aid)
                        if _c is not None:
                            where["contents"] = _c
                    except Exception:                            # noqa: BLE001
                        pass
                rnr = _assist.ToolRunner(_client, _ws_call, project, uinfo, ma=_ma,
                                         awareness=_assist_awareness(), mcp=_mcp_client())
                if parts[2] == "session":
                    try:
                        _hints = []                              # register 1158: the home's own words, for the caption
                        try:
                            _hints = [a.get("name") for a in (_client.area_registry() or []) if a.get("name")]
                        except Exception:                        # noqa: BLE001
                            _hints = []
                        _hints += [d.get("name") for d in (where.get("contents") or []) if isinstance(d, dict)]
                        return self._send(200, _rt.new_session(_assist, _cfg, rnr, uinfo,
                                                               globals().get("_ASSIST_HOME_NAME") or "", where,
                                                               voice=(b.get("voice") or "ryan"), hints=_hints))
                    except Exception as e:                       # noqa: BLE001
                        return self._send(502, {"error": str(e)[:300]})
                # REGISTER MIC-2054f — THE FRONT DESK HANDS OVER. The live voice's ask_assist is answered by a typed
                # Assist turn — the same chat(), the whole of Assist, every rule — in this person's own Talk Live
                # session, so a follow-up ("yes, fix it") lands in the same conversation. The answer goes back as
                # plain speech for the voice to say.
                if b.get("name") == "ask_assist":
                    # MIC-2054h: a yes reaches Assist only if the person said it (the caption the app sends as heard)
                    return self._send(200, _talklive_ask(uinfo, where, b.get("arguments") or {}, b.get("heard")))
                rnr.consent_ok = _rt.consent_from(_assist, b.get("asked"), b.get("heard"))   # register 1213: the yes, proven
                out = _rt.run_tool(rnr, b.get("name") or "", b.get("arguments") or {},
                                   allowed=_rt.allowed_names(_assist, rnr),   # register 1153: this person's tools only
                                   assist_mod=_assist, cfg=_cfg)               # register 1159: web_search
                # REGISTER 1179: what this tool started in a room is watched until the room's own verdict says
                _outcome_watch(uinfo, list(rnr.actions or []), json.dumps(b.get("arguments") or {}, default=str))
                print("  [assist] REALTIME tool %s(%s) → %s in %s ms" % (b.get("name"), str(b.get("arguments"))[:80],
                      "error" if out.get("error") else "ok", out.get("_ms")), flush=True)
                # REGISTER 1256 — TALK LIVE IS ON THE RECORD. Measured 8 Nov: Dave's four Talk Live sessions left nothing on
                # the box — no history, nothing in the service record. Each tool call is now written to the service
                # record like every other road, and the words it answered (heard) go into the person's history once per
                # turn. The spoken answer itself never reaches Core, and the history line says so rather than inventing it.
                try:
                    _assist_journal_turn(uinfo, {"trace": list(getattr(rnr, "trace", None) or [])})
                except Exception:                                # noqa: BLE001
                    pass
                try:
                    _heard = str(b.get("heard") or "").strip()
                    _k = str(uinfo.get("id"))
                    if _heard and _rt_last_heard.get(_k) != _heard:
                        _rt_last_heard[_k] = _heard
                        _assist._hist_append(uinfo, "talk-live", _heard,
                                             "(Talk Live — the spoken answer is not kept on the box)",
                                             where=where, how={"road": "live", "tools": [b.get("name")]})
                except Exception:                                # noqa: BLE001
                    pass
                return self._send(200, out)
            if parts == ["assist", "tool"]:
                # 1325 (plan D17): ONE read-only Pro Assist tool, called by the platform's own AI through the door's
                # "ProOS" tool set. The caller is whoever signed in (the door's panel user); the list is enforced in
                # assist.run_platform_tool, so nothing outside PLATFORM_AI_TOOLS runs here.
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                b = self._body() or {}
                uinfo = {"id": u.get("id"), "name": u.get("name"), "is_admin": bool(u.get("is_admin")),
                         "is_owner": bool(u.get("is_owner")), "tech": bool(users and users.is_tech(u.get("id")))}
                rnr = _assist.ToolRunner(_client, _ws_call, project, uinfo, ma=_ma,
                                         awareness=_assist_awareness(), mcp=_mcp_client())
                t0 = time.time()
                out = _assist.run_platform_tool(rnr, str(b.get("name") or ""), b.get("args") or {})
                print("  platform AI · %s %s → %s (%d ms)" % (b.get("name"), b.get("args") or {},
                      "error" if out.get("error") else "answered", int((time.time() - t0) * 1000)), flush=True)
                return self._send(200, out)
            if parts == ["assist", "chat"]:
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                b = self._body() or {}
                # THE WHOLE LADDER TRAVELS (register 106). This dict used to
                # drop is_owner, so _tier() could never name the Developer (then "owner") through
                # chat — the audit's D2. An owner was silently an installer,
                # and any future owner-only capability would have failed
                # without a symptom. Dave's tiers (developer > tech >
                # installer > homeowner) only mean anything if the identity
                # arrives intact; the filtering happens in _TOOL_GATES, never
                # by losing who is asking.
                uinfo = {"id": u.get("id"), "name": u.get("name"),
                         "is_admin": bool(u.get("is_admin")),
                         "is_owner": bool(u.get("is_owner")),
                         "tech": bool(users and users.is_tech(u.get("id")))}
                global _ASSIST_HOME_NAME
                try:
                    if not _ASSIST_HOME_NAME:
                        _ASSIST_HOME_NAME = ((_client._req("GET", "/api/config") or {})
                                             .get("location_name") or "")
                except Exception:  # noqa: BLE001
                    pass
                # WHERE the person is asking from. A request without a room is
                # only answerable by interrogation; with one, "the lights"
                # means the lights in front of them.
                # CONFIDENCE TRAVELS WITH THE ROOM. A microphone knows its room
                # by definition; an app does not. The caller says which it is,
                # and anything that is not explicitly "certain" is treated as a
                # guess — so a hurried caller gets the safe form, not the
                # permissive one. (Register 103.)
                where = {}
                aid = (b.get("area_id") or b.get("area") or "").strip()
                if aid:
                    where["area_id"] = aid
                    where["confidence"] = ("certain"
                                           if b.get("area_confidence") == "certain"
                                           else "probable")
                    try:
                        for a in (_client.area_registry() or []):
                            if a.get("area_id") == aid:
                                where["area_name"] = a.get("name") or aid
                                break
                    except Exception:
                        pass
                    where.setdefault("area_name", aid)
                # REGISTER 1763: one memory for the home — Assist is told the home's people by name (their ids are what
                # its memory is kept under), read from the Users list at most every ten minutes.
                global _ASSIST_PEOPLE_AT
                try:
                    if users and time.time() - (globals().get("_ASSIST_PEOPLE_AT") or 0) > 600:
                        _ASSIST_PEOPLE_AT = time.time()
                        _assist.know_people({x.get("id"): x.get("name") for x in (users.list_users(_ws_call) or [])})
                    _assist.know_people({uinfo.get("id"): uinfo.get("name")})
                except Exception:                                # noqa: BLE001
                    pass
                _sess = b.get("session") or "default"
                _text = b.get("text") or ""
                # REGISTER 1289 — A ROOM MIC HOLDS A CONVERSATION when Assist is on Claude (the same switch as the apps'
                # hands-free mode, realtime.conversation_for): its mic opens again after every answer, and a goodbye
                # ends it — answered "Okay." by the mic itself, nothing said through the room, nothing reopened.
                _cv_room = False
                if str(_sess).startswith("panel-"):
                    try:
                        from proos import realtime as _rts_cv
                        _cv_room = bool(_rts_cv.conversation_for(_assist.load_config(), uinfo)[0])
                    except Exception:                            # noqa: BLE001 — no conversation, the old road
                        _cv_room = False
                    if _cv_room:
                        from proos import roommic as _rmic_cv
                        if _rmic_cv.is_goodbye(_text):
                            return self._send(200, {"reply": "Okay.", "goodbye": True,
                                                    "spoke": {"sent": False, "why": "the conversation ended"}})

                # REGISTER 1316 — STANDING INSTRUCTIONS: a yes or no to the offer Assist just made ("want me to do it
                # automatically…?") is answered here, by Core, without the model: yes writes the platform automation.
                try:
                    from proos import standing as _stnd
                    if _stnd.pending_for(uinfo, _sess):
                        _sa = _stnd.answer(_client, uinfo, _sess, _text, _standing_names())
                        if _sa:
                            _assist_journal_turn(uinfo, {"reply": _sa, "actions": [{"tool": "standing_instruction"}]})
                            return self._send(200, {"reply": _sa, "spoke": _assist_speak(where, _sa)})
                except Exception as _se:                         # noqa: BLE001 — the turn runs as before
                    print("  [standing] answer skipped: %s" % _se, flush=True)

                # EVERYTHING A FINISHED TURN OWES, whether it was waited on or
                # watched (register 466). This used to sit inline under the one
                # blocking call; it is a function now because a background turn
                # finishes on its own thread and owes exactly the same things —
                # the journal stamp, the room speaking, and the provider named
                # only to the tiers that may know it (register 425).
                def _finish(_res):
                    # 1316: the second asking earns one line — the offer to make it standing
                    try:
                        if _res.get("calls_made") and not _res.get("error"):
                            from proos import standing as _stnd
                            _off = _stnd.observe(uinfo, _sess, _text, _res.get("calls_made"), _standing_area_of,
                                                 _standing_activity_of, _standing_names())
                            if _off:
                                _res["reply"] = (str(_res.get("reply") or "").rstrip() + "\n\n" + _off).strip()
                                _res["standing_offer"] = True
                    except Exception as _se:                     # noqa: BLE001
                        print("  [standing] observe skipped: %s" % _se, flush=True)
                    # Core stamps the turn itself — reads and acts alike; the
                    # glass renders the record, it no longer writes it.
                    _assist_journal_turn(uinfo, _res)
                    # …and speaks the reply in the caller's room (or says why
                    # not) — the room toggle and every capability gap answer
                    # honestly inside `spoke`.
                    # ROOM MICS (register 970vv): a turn from a room mic arrives as session "panel-<device id>".
                    # The room says where that mic's answers are heard — Room Speakers (default) or This Device;
                    # This Device = nothing is said here and the door hands the words to the mic to say itself.
                    _mic = ""
                    if str(_sess).startswith("panel-"):
                        try:
                            _mic = next((e.get("entity_id") for e in (_client.entity_registry() or [])
                                         if e.get("device_id") == str(_sess)[6:]
                                         and str(e.get("entity_id", "")).startswith("assist_satellite.")), "") or ""
                        except Exception:                        # noqa: BLE001
                            _mic = ""
                    from proos import roommic as _rmic
                    _mrec = _assist_room_rec(where.get("area_id")) if where.get("area_id") else None
                    if _mic and _rmic.replies_for(_mrec, _mic) == "device":
                        _res["spoke"] = {"sent": False, "why": "replies through the room mic itself",
                                         "device": _mic}
                    else:
                        _res["spoke"] = _assist_speak(where, _res.get("reply"))   # 1289/1290: said whole, for every caller
                        _t_said = time.monotonic()
                        _sp = _res["spoke"] or {}
                        if _mic and _sp.get("sent") and _rmic.listens_again(_res.get("reply"), _cv_room):
                            # 970ww: the question's real length, measured from the audio the speaker was given
                            # (the platform's cache — same engine, voice, language, words); the door holds the
                            # mic's turn that long instead of its words-per-second estimate.
                            try:
                                _ct, _au, _ = _glass_voice_audio(_res.get("reply"), whole=True)
                                _secs = _rmic.audio_seconds(_ct, _au)
                                if _rmic.hold_seconds(_secs):
                                    _sp["say_s"] = _rmic.hold_seconds(_secs)
                                    _sp["audio_s"] = round(_secs, 2)
                                    _sp["until"] = _rmic.wait_until(_secs, _t_said)   # 1289: the whole answer
                            except Exception:                    # noqa: BLE001 — the door's estimate stands
                                pass
                            threading.Thread(target=_mic_reopen, args=(_sp.get("via"), _mic, where,
                                                                       dict(_sp)), daemon=True).start()
                    # THE PANEL'S SCREEN SHOWS WHAT IT HEARD AND WHAT WAS SAID (register 932, panel build 3).
                    # A turn from a room's own microphone arrives through ProOS Assist with session
                    # "panel-<the satellite's device id>" (928). Every open dashboard is told, over the live
                    # wire it already holds (_dash_ping); a wall panel shows it if the microphone is its own.
                    try:
                        if str(_sess).startswith("panel-"):
                            _pdev = str(_sess)[6:]
                            _pent = ""
                            try:
                                _pent = next((e.get("entity_id") for e in (_client.entity_registry() or [])
                                              if e.get("device_id") == _pdev
                                              and str(e.get("entity_id", "")).startswith("assist_satellite.")), "") or ""
                            except Exception:                    # noqa: BLE001
                                _pent = ""
                            _dash_ping("panel_said", json.dumps({
                                "device": _pdev, "entity": _pent, "heard": _text,
                                "reply": _res.get("reply") or _res.get("error") or "",
                                "spoke": bool((_res.get("spoke") or {}).get("sent")),
                                "via": (_res.get("spoke") or {}).get("via") or "",
                                "room": (_res.get("spoke") or {}).get("room") or where.get("area_name") or "",
                                "at": time.time()}))
                    except Exception:                            # noqa: BLE001
                        pass
                    if not (uinfo.get("is_owner") or uinfo.get("tech")):
                        _res.pop("provider", None)
                    # REGISTER 1992 (Dave 16 Dec, CarPlay: the voice "was still reading the asterisk"): a voice session
                    # (ProOS Assist, "panel-…") hands this reply straight to the platform's speech — so it leaves as
                    # speech, never markdown. The journal, the room speaker and the panel's screen had it above.
                    if str(_sess).startswith("panel-") and _res.get("reply"):
                        _res["reply"] = _speak_plain(_res["reply"])
                    return _res

                def _turn(on_runner=None):
                    # REGISTER 979: a room mic's turn has no page to show "Let me look that up." — the room's speakers
                    # say it, the moment the web search starts (the runner's on_say), unless that mic's answers are
                    # heard through the mic itself (then only the answer is said, by the mic).
                    def _hand(rnr):
                        if str(_sess).startswith("panel-") and where.get("area_id"):
                            try:
                                from proos import roommic as _rmic2
                                _m = next((e.get("entity_id") for e in (_client.entity_registry() or [])
                                           if e.get("device_id") == str(_sess)[6:]
                                           and str(e.get("entity_id", "")).startswith("assist_satellite.")), "") or ""
                                if not (_m and _rmic2.replies_for(_assist_room_rec(where.get("area_id")), _m) == "device"):
                                    rnr.on_say = lambda line: threading.Thread(
                                        target=_assist_speak, args=(where, line), daemon=True).start()
                            except Exception:                    # noqa: BLE001 — a notice never stops the turn
                                pass
                        if on_runner is not None:
                            on_runner(rnr)
                    return _assist.chat(
                        _client, _ws_call, project, uinfo, _text, session=_sess,
                        home_name=_ASSIST_HOME_NAME, ma=_ma, where=where,
                        awareness=_assist_awareness(), mcp=_mcp_client(),
                        on_runner=_hand,
                        # 1341: a tap on Pro's "Fix and Test Again" is the installer's yes — installer and above only
                        tapped_yes=(b.get("consent") == "tapped" and bool(uinfo.get("is_admin") or uinfo.get("is_owner")
                                                                           or uinfo.get("tech"))))

                # THE TURN IS STARTED, NOT WAITED ON (register 466). The app
                # asks for this by saying so, and an older app that does not —
                # or a Core running without the job registry — still gets the
                # blocking answer it expects, unchanged. Nothing about the turn
                # itself differs between the two paths; only who is holding the
                # connection while it runs.
                if b.get("background") and _assistjobs is not None:
                    _job = _assistjobs.start(
                        uinfo.get("id"), _sess, _text,
                        lambda hand: _finish(_turn(on_runner=hand)))
                    return self._send(200, _job)
                return self._send(200, _finish(_turn()))
            if parts == ["assist", "notes", "forget"] or parts == ["assist", "notes", "correct"]:
                # A PERSON PUTS RIGHT OR STRIKES WHAT WAS KEPT (register 1759). Their own: a sign-in is enough, and it is
                # always THEIR store — the request cannot name somebody else's. The house's: the installer's.
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                b = self._body() or {}
                scope = "house" if b.get("scope") == "house" else "mine"
                if scope == "house" and not (u.get("is_admin") or u.get("is_owner")
                                             or (users and users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                from proos import quietwriter as _qw
                if parts[-1] == "forget":
                    done = _qw.forget(u.get("id"), scope, b.get("text") or "")
                else:
                    done = _qw.correct(u.get("id"), scope, b.get("text") or "", b.get("to") or "")
                return self._send(200 if done else 404, {"ok": bool(done)})
            if parts == ["assist", "memory", "forget"]:
                # A forget is the person's own act on their own record — no
                # tier may strike another person's memory (register 428).
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                b = self._body() or {}
                return self._send(200, _assist.memory_forget(
                    u.get("id"), fact=(b.get("fact") or ""), ts=b.get("ts")))
            if parts == ["assist", "suggestions", "answer"]:
                # THE YES IS THE YES (register 431). Yes / Not now / Never on
                # the card. Core records the answer; on Never it also lands in
                # this person's declines, the same store the model reads, so
                # neither the card nor the assistant re-offers it. Yes does
                # NOT build anything here — the app hands the offer's `ask`
                # to Pro Assist, which builds it under the consent law it
                # already has (read → write → read back → say so).
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(401, {"error": "sign in required"})
                b = self._body() or {}
                try:
                    from proos import suggestions as _sg
                except Exception as e:                           # noqa: BLE001
                    return self._send(503, {"error": "suggestions unavailable: %s" % e})
                _conf = None                                     # 1315: the offer's confidence when answered
                try:
                    from proos import habits as _hbx
                    _conf = next((x["evidence"].get("confidence") for x in _sg.derive(_hbx.load() or {})
                                  if x["id"] == b.get("id")), None)
                except Exception:                                # noqa: BLE001
                    _conf = None
                res = _sg.answer(b.get("id") or "", b.get("answer") or "",
                                 by=u.get("name") or "", text=b.get("text") or "", confidence=_conf)
                if res.get("error"):
                    return self._send(400, res)
                if res.get("answer") == "never" and b.get("text"):
                    _assist.memory_decline(u.get("id"), b.get("text"))
                return self._send(200, res)
            if parts == ["assist", "config"] or parts == ["assist", "test"]:
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                u = getattr(self, "_user", None)
                if not (u and (u.get("is_owner") or (users and users.is_tech(u.get("id"))))):
                    return self._send(403, {"error": "tech access required"})
                if parts[1] == "test":
                    return self._send(200, _assist.test_provider())
                return self._send(200, _assist.save_config(self._body() or {}))
            if len(parts) == 3 and parts[0] == "users" and parts[2] == "rename":
                if not users:
                    return self._send(503, {"error": "user module not loaded"})
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                try:
                    return self._send(200, users.rename_user(
                        _ws_call, unquote(parts[1]), (self._body() or {}).get("name") or ""))
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            if len(parts) == 3 and parts[0] == "users" and parts[2] == "delete":
                if not users:
                    return self._send(503, {"error": "user module not loaded"})
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                try:
                    return self._send(200, users.delete_user(_ws_call, unquote(parts[1])))
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            if parts == ["provision", "claim"]:
                b = self._body()
                out = provision.mark_claimed((b.get("site_name") or "").strip() or None) if provision else {}
                name = (b.get("homeowner") or "").strip()
                if name and users:
                    try:
                        out["homeowner"] = users.create_homeowner(
                            _ws_call, name=name, password=(b.get("password") or None))
                    except Exception as e:
                        out["homeowner_error"] = str(e)
                return self._send(200, out)
            if parts == ["consent"]:
                if not consent:
                    return self._send(503, {"error": "consent module not loaded"})
                u = getattr(self, "_user", None)
                if not u:
                    return self._send(403, {"error": "authentication required"})
                # CONSENT BELONGS TO THE HOMEOWNER (access audit C5, 3 Aug;
                # G-19/G-30; fixed 16 Aug, Core 1.0.436 — Stage 0 of the
                # approved rescue). This switch governs whether the installer
                # and tech can reach the home, so the people it governs may
                # never flip it: an admin or tech who is not the owner is
                # refused. A homeowner (no admin/tech flags) sets it; the
                # owner may act on the homeowner's behalf. Three sources said
                # so (the audit, the MCP tool's own description, Dave's law)
                # and the code disagreed with all three until now. Benched by
                # consent_tier_bench.py — the product's first route bench.
                if ((u.get("is_admin") or (users and users.is_tech(u.get("id"))))
                        and not u.get("is_owner")):
                    return self._send(403, {"error": "consent belongs to the homeowner"})
                b = self._body()
                return self._send(200, consent.set_grant(
                    _ws_call, installer=b.get("installer_access"), tech=b.get("tech_access")))
            if parts == ["terminal"]:
                u = getattr(self, "_user", None)
                if not (terminal and users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                b = self._body() or {}
                uname = (u.get("name") or u.get("id"))
                if b.get("shell"):
                    return self._send(200, terminal.run_shell(
                        b.get("command", ""), user=uname, cwd=b.get("cwd")))
                return self._send(200, terminal.run(b.get("command", ""), user=uname))
            if parts == ["navconfig"]:
                u = getattr(self, "_user", None)
                if not (navconfig and u and u.get("is_admin")):
                    return self._send(403, {"error": "installer access required"})
                return self._send(200, navconfig.save(self._body() or {}, _live_areas()))
            if parts == ["navcaps"]:
                return self._send(200, navconfig.save_caps(self._body() or {}, _live_areas()) if navconfig else {})
            if parts[:1] == ["remote"] or parts == ["remotes"]:
                return self._remote_post(parts, self._body() or {})
            if parts == ["layouts"]:
                # REGISTER 960. Body: {kind, screen, page, widgets, scope:"screen"|"default", name}
                #   adopt:{page: widgets}  -> copy a device's own layouts up (never overwrites anything on the box)
                #   clear:true (+ page)    -> drop this screen's own layout so it follows its kind's default
                # Household class, like room order: a person signed in to this home arranges its screens.
                if not _layouts:
                    return self._send(503, {"error": "layouts unavailable"})
                b = self._body() or {}
                if b.get("register"):
                    return self._send(200, _layouts.register(b.get("kind"), b.get("screen"), b.get("name") or "",
                                                             b.get("shot") or ""))
                if b.get("rename"):
                    return self._send(200, _layouts.rename(b.get("screen"), b.get("name") or ""))
                if isinstance(b.get("settings"), dict) or b.get("forget"):
                    # 964: a wall panel's settings, and forgetting a panel — set in Pro only (installer)
                    _u = getattr(self, "_user", None)
                    if not (_u and _u.get("is_admin")):
                        return self._send(403, {"error": "installer access required"})
                    if b.get("forget"):
                        return self._send(200, _layouts.forget(b.get("screen")))
                    return self._send(200, _layouts.set_settings(b.get("screen"), b.get("settings")))
                if isinstance(b.get("adopt"), dict):
                    return self._send(200, _layouts.adopt(b.get("kind"), b.get("screen"), b.get("adopt"), b.get("name") or ""))
                if b.get("clear"):
                    return self._send(200, _layouts.clear(b.get("screen"), b.get("page") or ""))
                return self._send(200, _layouts.save(b.get("kind"), b.get("screen"), b.get("page"), b.get("widgets"),
                                                     "default" if b.get("scope") == "default" else "screen",
                                                     b.get("name") or ""))
            if parts == ["room_order"]:
                # Save dashboard room order. Body: {device, order, scope, clear}.
                #   scope "device" (default) -> this screen's override
                #   scope "default"         -> home-wide order for all screens
                #   clear:true              -> drop this screen's override
                # Homeowner preference — not admin-gated (any screen can rearrange
                # itself; the token gate on the API is the security layer).
                if not roomorder:
                    return self._send(503, {"error": "room order unavailable"})
                b = self._body() or {}
                dev = str(b.get("device") or "")
                if b.get("clear"):
                    return self._send(200, roomorder.clear_device(dev))
                if str(b.get("scope") or "device") == "default":
                    res = roomorder.save_default(b.get("order"))
                    _dash_ping("room_order", "default")   # register 1932: every open dashboard follows at once
                    return self._send(200, res)
                return self._send(200, roomorder.save_device(dev, b.get("order")))
            if parts == ["catalog", "sync"]:
                u = getattr(self, "_user", None)
                if not (catalog and users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                return self._send(200, catalog.sync())
            if parts == ["devices", "confirm"]:
                # PLAN A3 (Dave's ruling L-18, 3 Oct 2026): the answer to an UNCONFIRMED
                # device — {entity, answer: test|normal|not_working}. The answer is both
                # the confirmation and the consent (12 Aug law); any signed-in person in
                # the home may give it (the card is the household's).
                if getattr(self, "_user", None) is None:
                    return self._send(403, {"error": "authentication required"})
                b = self._body() or {}
                ent = (b.get("entity") or "").strip()
                ans = (b.get("answer") or "").strip()
                if not ent or ans not in ("test", "normal", "not_working"):
                    return self._send(400, {"error": "entity and answer (test|normal|not_working) required"})
                if _watcher is None:
                    return self._send(503, {"error": "device watch is not running"})
                # 5 Oct 2026: an answer is only taken for a device that is ASKING for
                # one — a person can't use this door to send commands to any device.
                try:
                    _waiting = any(i.get("entity") == ent and i.get("unconfirmed")
                                   for i in ((_watcher.report() or {}).get("items") or []))
                except Exception:                                    # noqa: BLE001
                    _waiting = False
                if not _waiting:
                    return self._send(409, {"error": "that device isn't waiting for a confirmation"})
                who = (self._user or {}).get("name") or "someone in the home"
                if ans == "normal":
                    got = _watcher.confirm_answer(ent, "normal")
                    _clear_unconfirmed_card(ent)
                    _journal_confirm(ent, "normal", who, got)
                    return self._send(200, {"ok": True, "recorded": got})
                threading.Thread(target=_confirm_run, args=(ent, ans, who), daemon=True,
                                 name="proos-confirm").start()
                return self._send(202, {"ok": True, "running": ans})
            if parts == ["watchers", "recovery"]:
                # Assign or clear a smart-plug POWER-CYCLE recovery for a device.
                # Installer-gated. Body: {entity, plug, off_time?, tier?} to set;
                # {entity, clear:true} to remove. Re-discovers so it takes effect live.
                u = getattr(self, "_user", None)
                if not (users and u and u.get("is_admin")):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                entity = (b.get("entity") or "").strip()
                if not entity:
                    return self._send(400, {"error": "entity required"})
                cfg = _recovery_cfg_read()
                if b.get("clear"):
                    cfg.pop(entity, None)
                else:
                    method = b.get("method") if b.get("method") in ("power_cycle", "poe_cycle") else "power_cycle"
                    tier = b.get("tier") if b.get("tier") in ("safe", "risky") else "risky"
                    if method == "poe_cycle":
                        sw = (b.get("poe_switch") or b.get("plug") or "").strip()
                        if not sw:
                            return self._send(400, {"error": "poe_switch required"})
                        cfg[entity] = {"method": "poe_cycle", "poe_switch": sw,
                                       "off_time": int(b.get("off_time", 8)), "tier": tier}
                    else:
                        plug = (b.get("plug") or "").strip()
                        if not plug:
                            return self._send(400, {"error": "plug required"})
                        cfg[entity] = {"method": "power_cycle", "plug": plug,
                                       "off_time": int(b.get("off_time", 25)), "tier": tier}
                _recovery_cfg_write(cfg)
                try:
                    if _watcher is not None:
                        _watcher.set_watches(discover_watches(client=_client))   # pick up the change now
                except Exception as _e:
                    print("[watcher] recovery-config re-discover failed: %s" % _e, flush=True)
                return self._send(200, {"ok": True, "overrides": cfg})
            if parts == ["watchers", "rediscover"]:
                # Re-derive the awareness watch list from the CURRENT device/entity
                # registry NOW. Called right after the installer removes a device or
                # integration so its watch drops off immediately, instead of leaving
                # a stale "offline / missing" aura until the 5-min self-heal loop.
                # allow_empty force-clears the old list even when nothing remains to
                # watch. Reconcile-only (no destructive capability), so ungated like
                # /sync.
                try:
                    w = discover_watches(client=_client) or []
                    if _watcher is not None:
                        _watcher.set_watches(w, allow_empty=True)
                    return self._send(200, {"ok": True, "watches": len(w)})
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if parts == ["assist", "scenes", "apply"]:
                # The ONE apply path for a scene + its music companion. The
                # dashboard's scene tap posts here so a moment behaves the same
                # from chat and from a tile. Any signed-in resident.
                if not _assist:
                    return self._send(503, {"error": "assist module not loaded"})
                b = self._body() or {}
                res = _assist.apply_scene(_client, _ws_call, project, _ma,
                                          (b.get("scene_entity_id") or b.get("entity_id") or ""),
                                          getattr(self, "_user", None))
                return self._send(400 if res.get("error") else 200, res)
            if parts == ["assist", "flags"]:
                # Issues escalated to the Pro, diagnosis attached. Installer+.
                u = getattr(self, "_user", None)
                if not (users and u and (u.get("is_admin") or u.get("is_owner")
                                         or users.is_tech(u.get("id")))):
                    return self._send(403, {"error": "installer access required"})
                b = self._body() or {}
                if b.get("resolve"):
                    rows = _flags_load()
                    for r in rows:
                        if r.get("id") == b.get("resolve"):
                            r["resolved"] = True
                    _flags_save(rows)
                    return self._send(200, {"ok": True})
                return self._send(200, {"flags": [r for r in reversed(_flags_load())
                                                  if not r.get("resolved") or b.get("all")]})
            if parts == ["proactive", "sweep"]:
                # Run one proactive pass now and report what it did — the test
                # button for "would this fault have notified?". Tech/owner only.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                if _proactive is None:
                    return self._send(503, {"error": "proactive module not running"})
                return self._send(200, _proactive.sweep())
            if parts == ["watchers", "test-recovery"]:
                # Prove the live recovery path on demand (certification checklist
                # 8.5) without inducing a real wedge. Runs the exact reload the
                # Watcher would, audits it. Tech-gated; reload is a SAFE action.
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                body = self._body() or {}
                entity = (body.get("entity") or "").strip()
                entry_id = (body.get("entry_id") or "").strip()
                if not entity and not entry_id:
                    return self._send(400, {"error": "entity or entry_id required"})
                ok = False
                try:
                    if entry_id:
                        ok = _reload_entry(entry_id)
                    else:
                        ok = bool(_reload_integration(entity, "reload_integration"))
                except Exception as e:
                    return self._send(200, {"ok": False, "target": entity or entry_id, "error": str(e)})
                try:
                    if _watcher:
                        _watcher._audit(entity or entry_id, "test_recovery", "ok" if ok else "failed")
                except Exception:
                    pass
                return self._send(200, {"ok": ok, "target": entity or entry_id,
                                        "message": ("Integration reloaded — recovery path works" if ok
                                                    else "Reload could not run")})
            if parts == ["watchers", "recover"]:
                # On-demand self-heal for ONE device using its CONFIGURED recovery method:
                # a config-entry reload by default, or the installer-assigned smart-plug
                # power-cycle when one is set. Runs the SAME executor the Watcher uses, so
                # chat-driven recovery and auto-recovery behave identically. Non-destructive;
                # installer / tech / owner only (the homeowner never triggers a repair).
                u = getattr(self, "_user", None)
                if not (users and u and (users.is_tech(u.get("id")) or u.get("is_owner") or u.get("is_admin"))):
                    return self._send(403, {"error": "installer or tech access required"})
                body = self._body() or {}
                entity = (body.get("entity") or "").strip()
                if not entity:
                    return self._send(400, {"error": "entity required"})
                # REGISTER 450 (Dave, 14 Sep 2026): Fix hands the fault to
                # Assist. The answer is Assist's own words and the device's
                # read-back; "ok" is the device reporting again.
                try:
                    out = _hand_to_assist(entity, reason="Fix pressed in Pro")
                except Exception as e:
                    return self._send(200, {"ok": False, "target": entity, "method": "assist", "error": str(e)})
                try:
                    if _watcher:
                        _watcher._audit(entity, "recover",
                                        "assist:%s" % ("recovered" if out.get("recovered") else "not_recovered"))
                except Exception:
                    pass
                return self._send(200, {"ok": bool(out.get("recovered")), "target": entity, "method": "assist",
                                        "message": out.get("message"), "actions": out.get("actions"),
                                        "read_back": out.get("read_back")})
            if parts == ["catalog", "published"]:
                u = getattr(self, "_user", None)
                if not (catalog and users and u and (users.is_tech(u.get("id")) or u.get("is_owner"))):
                    return self._send(403, {"error": "tech access required"})
                return self._send(200, catalog.save_published(self._body() or []))
            return self._send(404, {"error": "not found"})
        except MaAuthFailed as e:
            return self._send(401, {"error": str(e)})
        except MaUnavailable as e:
            _forget_ma_conn()          # register 439: proven no longer
            return self._send(503, {"error": str(e)})
        except KeyError as e:
            return self._send(400, {"error": f"unknown activity {e}"})
        except Exception as e:
            return self._send(500, {"error": str(e)})


def _opt(key, default=None):
    """Read a single add-on option from /data/options.json (Supervisor-managed).
    Cheap file read; options change rarely and only via the add-on config UI. Returns
    `default` when not packaged as an add-on or the key is absent."""
    try:
        with open("/data/options.json") as f:
            o = json.load(f) or {}
        return o.get(key, default)
    except Exception:
        return default


def load_config(path="config.json"):
    # --- Add-on mode --------------------------------------------------------
    # When packaged as an HA add-on, the Supervisor injects SUPERVISOR_TOKEN and
    # proxies HA at http://supervisor/core. No manual long-lived token, no
    # base_url -- the seam that always treated HA as a remote endpoint pays off
    # here: same Core, different endpoint. UI options arrive at /data/options.json.
    if os.environ.get("SUPERVISOR_TOKEN"):
        opts = {}
        if os.path.exists("/data/options.json"):
            with open("/data/options.json") as f:
                opts = json.load(f)
        # Add-on schema can't express a free dict, so reachability is a list of
        # {entity, sensor?, ip?} -- fold it back into the map Core expects.
        # Register 448: `sensor` is the witness; `ip` is an address only.
        reach = {}
        for item in (opts.get("reachability") or []):
            spec = {}
            if item.get("sensor"):
                spec["sensor"] = item["sensor"]
            if item.get("ip"):
                spec["ip"] = item["ip"]
            if spec and item.get("entity"):
                reach[item["entity"]] = spec
        return {
            "home_id": opts.get("home_id", "home"),
            "base_url": "http://supervisor/core",
            "token": os.environ["SUPERVISOR_TOKEN"],
            "area": opts.get("area") or "",      # register 441: no room is assumed
            "port": int(opts.get("port", 8770)),
            "monitor_interval": opts.get("monitor_interval", 20),
            "auto_heal": bool(opts.get("auto_heal", False)),
            "reachability": reach,
            "backup_password": opts.get("backup_password", ""),
        }

    # --- Standalone mode (e.g. on a Mac) ------------------------------------
    if not os.path.exists(path):
        sys.exit("No config.json. Run: cp config.example.json config.json")
    with open(path) as f:
        cfg = json.load(f)
    if "PASTE" in cfg.get("token", ""):
        sys.exit("config.json still has the placeholder token.")
    return cfg


def _ma_provision():
    """Background install of the Music server add-on on a fresh box.

    Registers the store repo (idempotent), installs the image, sets boot=auto,
    and starts it. Runs off-thread because the image pull can take minutes;
    ProHost watches /integrations (installed→running) for progress. Best-effort:
    each step is logged, and an already-present repo/add-on is not an error.
    """
    # THE WORK IS DECIDED BY WHAT THE BOX ALREADY HAS (register 136). This ran
    # one fixed sequence and always tried to INSTALL first; on a box where the
    # add-on was already installed and merely STOPPED, the install failed, the
    # exception escaped, and the START WAS NEVER REACHED — Pro sat on
    # "Starting…" forever and no retry could ever work, while the Supervisor
    # started that same add-on first time when asked directly. Starting is now
    # the one REQUIRED step, and it is always last: it can never be the
    # casualty of a step that did not matter.
    installed = _addon_state(_MA_ADDON_SLUG) != "unknown"
    bodies = {"repo": {"repository": MA_ADDON_REPO},
              "boot": {"boot": "auto"}}
    for st in mastore.provision_steps(installed):
        body = bodies.get(st["step"])
        last = None
        done = False
        for p in st["paths"]:
            try:
                _sv(st["method"], p.format(slug=_MA_ADDON_SLUG), body,
                    timeout=st["timeout"])
                done = True
                break
            except Exception as e:                               # noqa: BLE001
                last = e
        if not done:
            if st["required"]:
                print("  MA · %s failed: %s" % (st["step"], last), flush=True)
                return
            print("  MA · %s skipped (%s)" % (st["step"], last), flush=True)
    print("  MA · %s complete (started)"
          % ("start" if installed else "install"), flush=True)


def _integrations_report():
    """ProOS's certified-integrations catalog with live status. Everything ProOS
    needs is native; the one optional, certified integration today is Music
    Assistant (cross-brand speaker grouping). ProHost renders this as the
    integrations screen. Status is derived, never cached."""
    enabled = bool((_cfg or {}).get("music_assistant", False))
    addon = _addon_state(_MA_ADDON_SLUG)        # 'started' / 'stopped' / 'unknown'
    installed = addon != "unknown"
    running = addon == "started"
    connected = bool(_load_ma_conn())
    if not enabled:
        status = "disabled"
        summary = "Optional. Enable for cross-brand speaker grouping."
    elif not installed:
        status = "not_installed"
        summary = "Enabled, but the Music server add-on isn't installed."
    elif not running:
        status = "stopped"
        summary = "Enabled, but the Music server add-on is stopped."
    elif connected:
        status = "connected"
        summary = "Connected to the Music server."
    else:
        status = "running"
        summary = "Music server running; not yet connected."
    return {
        "integrations": [
            {
                "id": "music_assistant",
                "name": "ProOS Music",
                "certified": True,
                "category": "music",
                "optional": True,
                "enabled": enabled,
                "installed": installed,
                "running": running,
                "connected": connected,
                "status": status,
                "summary": summary,
            }
        ]
    }


def main():
    global _client, _monitor, _watcher, _music, _ma, _cfg, _unifi_layer
    cfg = load_config()
    _cfg = cfg
    _client = RestHAClient(cfg["home_id"], cfg["base_url"], cfg["token"])
    print(f"ProOS Core API  home={_client.home_id}  ha={cfg['base_url']}")
    print(f"  HA says: {_client.ping()}")
    # ── STAGE 1 (16 Aug 2026): Core LISTENS to HA. One persistent websocket
    # subscribed to state_changed feeds a live cache; every snapshot() reads
    # it while healthy and falls back to the REST poll the moment it isn't.
    # Fail-open: a failure to start changes nothing — today's polling stands.
    global _ha_stream
    try:
        from proos.ha_stream import HaStream
        _ha_stream = HaStream(cfg["base_url"], cfg["token"])
        _ha_stream.start()
        _client.stream = _ha_stream
        auth.watch(_ha_stream)        # register 447: a revoked login is heard

        def _voice_event(data):
            # REGISTER 853: a sentence the home was given ("open netflix in the bedroom") — the platform matched
            # it and answered at once; Core now does the act, the same launch the app tiles use, off the stream's thread.
            from proos import voiceapps as _vapps
            t0 = time.time()

            def _go():
                nonlocal data        # register 868: the music branch re-binds it below; without this every voice event died
                before = None
                if data.get("kind") == "favourite" and data.get("entity_id"):
                    try:
                        before = _client._req("GET", "/api/states/%s" % data["entity_id"]) or {}   # 869: what it was playing
                    except Exception:                            # noqa: BLE001
                        before = None
                # REGISTER 855: a favourite or the speaker's own playlist is the platform's own play; an app is appctl's launch.
                if data.get("kind") == "favourite":
                    from proos import voicefavs as _vfavs
                    res = _vfavs.handle(_client, data)
                    what = data.get("name")
                elif data.get("kind") == "plan":
                    # REGISTER 1139: a learned sentence is NEVER replayed — they were the plan road's saved guesses (858/863;
                    # "No 100%" → Bedroom volume 100 %). A copy an installer kept fires into this and nothing happens.
                    res = {"error": "learned sentences are retired — ask Assist instead"}
                    what = data.get("text")
                elif data.get("kind") == "scene":
                    # REGISTER 894: a scene's own phrase — the ONE apply path (the dashboard tap's), companions and all.
                    res = _assist.apply_scene(_client, _ws_call, project, _ma, data.get("entity_id") or "", None)
                    if res.get("ok") is None and not res.get("error"):
                        res["ok"] = True
                    res.setdefault("played", data.get("name"))
                    what = data.get("name")
                elif data.get("kind") == "music":
                    # REGISTER 866: the platform's sentence waits for Core's own words — the one music road, then the reply.
                    from proos import voicemusic as _vmus
                    rnr = _assist.ToolRunner(_client, _ws_call, project, {"id": "learned", "name": "Home"}, ma=_ma,
                                             awareness=_assist_awareness(), mcp=_mcp_client())
                    rooms = [(a.get("area_id"), a.get("name")) for a in (_client.area_registry() or [])]
                    res = _vmus.handle(_client, rnr, rooms, data)
                    _vmus.reply(_client, data.get("cid"), res.get("say"))
                    data = dict(data, room=res.get("area"), entity_id=res.get("playing_on"))
                    what = res.get("picked") or res.get("music")
                    if res.get("ok"):
                        res.setdefault("played", what)
                else:
                    res = _vapps.handle(_client, project, data)
                    what = data.get("app")
                ms = int((time.time() - t0) * 1000)
                print("  voice · %s %s in %s → %s (%d ms)" % (data.get("kind"), what, data.get("room"),
                                                                 ("done " + str(res.get("launched") or res.get("played"))) if res.get("ok")
                                                                 else (res.get("error") or res), ms), flush=True)
                # REGISTER 856: the reply was said at once; the device's own state decides whether it was true.
                from proos import voicecheck as _vck
                if res.get("ok") and data.get("kind") in ("plan", "music"):
                    okc, secs, words = True, 0, "each call answered"       # the tools themselves read back (their own law)
                elif res.get("ok") and data.get("kind") == "scene":
                    # Dave, 14 Oct (register 873): running an existing scene is just running it — nothing is asked after.
                    okc, secs, words = True, 0, "the scene ran"
                elif res.get("ok") and data.get("kind") == "app":
                    # DAVE'S RULING 14 Oct 14:59 (register 873): "assist should not have to confirm if it ran as it's just
                    # running the activity or shortcut" — the shortcut ran (device on, command taken); nothing is asked after.
                    # REGISTER 1084 (Dave 30 Oct: "if a device can not confirm then it can only send"): confirmed only when
                    # the device reports the app in front; otherwise it was SENT — said as such, and no correction raised.
                    okc, secs, words = ((True, 0, "the device shows %s" % res.get("launched")) if res.get("opened") is True
                                        else (None, 0, "sent — the device doesn't show which app is open"))
                elif res.get("ok"):
                    okc, secs, words = _vck.check_play(_client, data.get("entity_id"), what, before=before)
                else:
                    okc, secs, words = False, 0, res.get("error") or "it couldn't be done"
                print("  voice · %s %s %s (%.1f s)" % (what, "confirmed:" if okc else ("sent:" if okc is None else "NOT confirmed:"), words, secs), flush=True)
                if okc is False:
                    _dash_ping("voice", _vck.correction(data.get("room"), words))
                if _journal_mod is not None:
                    try:
                        _journal_mod.emit(str(data.get("area") or "site"), "voice_" + str(data.get("kind") or "act"),
                                          {"what": what, "device": data.get("device") or data.get("entity_id"), "ok": bool(res.get("ok")),
                                           "confirmed": okc, "check_s": secs, "words": words, "error": res.get("error"), "ms": ms})
                    except Exception:                            # noqa: BLE001
                        pass
            threading.Thread(target=_go, daemon=True, name="voice-app").start()
        _ha_stream.on_voice = _voice_event

        def _panel_wake(data):
            # REGISTER 980 (one list 10.18): the panel's wake word stays what a person set it to — the platform's
            # satellite forgets "off" at every restart (measured). Only wake-word selects get past the first test.
            if not str((data or {}).get("entity_id") or "").endswith(("_wake_word", "_wake_word_2")):
                return

            def _go():
                try:
                    from proos import panelwake as _pw
                    from proos import panelsetup as _psu
                    r = _pw.heard(data, lambda: _psu.wake_selects(_ws_call),
                                  lambda d, s, b: _client._req("POST", "/api/services/%s/%s" % (d, s), b))
                    if r:
                        print("  panel · wake word: %s" % r, flush=True)
                except Exception as _pwe:                        # noqa: BLE001
                    print("  panel · wake word keeper failed: %s" % _pwe, flush=True)
            threading.Thread(target=_go, daemon=True, name="panel-wake").start()
        _ha_stream.on_state = _panel_wake
        try:
            from proos import assist as _assist_mod
            _assist_mod.CORRECTION_HOOK = lambda words: _dash_ping("voice", words)   # register 857
        except Exception:                                        # noqa: BLE001
            pass
        print("  HA event stream: starting (state_changed → live cache)")
    except Exception as _hs_e:                                   # noqa: BLE001
        print(f"  HA event stream failed to start — polling stands: {_hs_e}")
    # REGISTER 696: camera events and their pictures, read from the platform's own
    # Protect media by Core, shrunk and remembered (proos/protectmedia.py).
    try:
        from proos import protectmedia as _pm
        _pm.configure(_ws_call, _platform_get_bytes)
        print("  camera events: Core reads the platform's Protect media (shrink tool %s)"
              % ("present" if _pm.shrink_available() else "MISSING — full-size pictures"), flush=True)
    except Exception as _pm_e:                                   # noqa: BLE001
        print(f"  camera events: not started — {_pm_e}", flush=True)
    apply_auto_reachability()      # auto device-IP signals, merged under manual config
    ensure_witness_evidence("boot")   # register 147: turn our own evidence back on
    port = int(cfg.get("port", 8770))
    # register 441: the boot room, if the options name one, is resolved to an
    # id like any other key; a room the platform does not have builds nothing
    area = cfg.get("area") or ""
    if area:
        try:
            get_controller(area)
        except Exception as _e:                                  # noqa: BLE001
            print(f"  rooms · configured area {area!r} not on this box: {_e}", flush=True)
    # Whole-home sync: provision activity scripts for EVERY room with a display,
    # not just the configured area. create-if-absent, so a restart never clobbers
    # edited scripts -- it only fills gaps. This is what makes a fresh install (or a
    # post-delete restart) rebuild every room's activities on its own.
    try:
        _res = sync.sync_all(_client)
        for _r in _res["rooms"]:
            print(f"  sync · {_r['area']}: display={_r['display']} "
                  f"created={len(_r['created'])} kept={len(_r['kept'])}")
        for _s in _res["skipped"]:
            print(f"  sync · {_s['area']}: skipped ({_s['skipped']})")
        _t = _res["totals"]
        print(f"  sync total: {_t['rooms']} room(s), "
              f"{_t['created']} created, {_t['kept']} kept")
    except Exception as _e:
        print(f"  sync skipped: {_e}")
    _monitor = Monitor(_controllers, interval=float(cfg.get("monitor_interval", 20)),
                       auto_heal=bool(cfg.get("auto_heal", False)))
    _monitor.start()
    print(f"  monitor running (interval {_monitor.interval}s, "
          f"auto-heal {'ON' if _monitor.auto_heal else 'off'})")
    try:
        _watches = discover_watches(client=_client)
        print(f"  watches · {len(_watches)} device(s) auto-discovered")
    except Exception as _e:
        # Only a genuine discovery EXCEPTION leaves _watches unknown. An empty result
        # is authoritative (the box really has nothing watchable) and must pass through
        # as [] — never fall back to a hardcoded list, or awareness invents devices.
        _watches = []
        print(f"  watches · discovery failed ({_e}); starting with none")
    _watcher = Watcher(_client, watches=_watches,
                       reachability=(_cfg or {}).get("reachability"),
                       recover_fn=_reload_integration,
                       port_history_path=os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"),
                                                      "port_history.json"))
    _watcher.run_forever(interval=5)
    # STAGE 1 BUILD 2 (16 Aug): the event stream wakes the watcher the
    # moment a watched entity or its witness changes — evaluation is now
    # push-fast end to end. The 5s interval survives as the reconciliation
    # sweep; with no stream, the old cadence stands untouched.
    if _ha_stream is not None:
        # STAGE 7 BUILD 2 (16 Aug, Dave's ruling on the Master Log): the
        # stream now feeds TWO consumers — the watcher's wake, and the
        # activity recorder that writes device transitions into the journal
        # so the Master Log reads like the platform's own activity for
        # everything ProOS is responsible for (watched + committed AV;
        # tech/installer scope). Fail-open each: one consumer breaking
        # never starves the other.
        def _on_state_change(eid, _w=_watcher):
            try:
                _w.poke_if_watched(eid)
            except Exception:                                    # noqa: BLE001
                pass
            if eid == _TALKLIVE_TEST_BUTTON:                     # MIC-2054j: the platform's button runs the Talk Live test
                threading.Thread(target=_talklive_test, daemon=True).start()
            try:
                _activity_record(eid)
            except Exception:                                    # noqa: BLE001
                pass
        _ha_stream.on_change = _on_state_change
        try:
            print("  activity recorder: %d room states seeded from the live stream" % _activity_seed(), flush=True)
        except Exception as _se:                                 # noqa: BLE001
            print("  activity recorder: seeding failed: %s" % _se, flush=True)
        print("  watcher running (event-driven; 5s reconciliation sweep) -> GET /watchers")
        print("  activity recorder: every room device's transitions -> Master Log (register 1028)")
    else:
        print("  watcher running (interval 5s) -> GET /watchers")
    # STAGE 1 BUILD 3 (16 Aug): when the watcher's report changes, Core
    # nudges every connected surface over the SSE bus — the glass refetches
    # NOW instead of on its 15s poll. Fail-open: no journal, no nudge, the
    # polls stand.
    if _journal_mod is not None:
        _watcher.publish_fn = lambda: _journal_mod.publish(
            {"kind": "watchers", "ts": time.time()})
        print("  watcher -> SSE bus: report changes push to the surfaces")
    # STAGE 2 BUILD 2 (16 Aug): ONE health system. monitor relays the
    # watcher's verdicts for every watched device instead of judging with
    # its own older rules; its loop reads this global on every check, so
    # wiring after construction is safe. Fail-open: unset -> monitor's own
    # judgement stands for uncovered devices, exactly as before.
    try:
        from proos import monitor as _mon_wire
        _mon_wire.WATCHERS = (lambda: _watcher.report() if _watcher else {})
        print("  monitor -> watcher: one health system, one voice")
    except Exception:                                            # noqa: BLE001
        pass
    if provision:
        try:
            _pv = provision.ensure_provisioned(ws_call=_ws_call)
            print(f"  provision \u00b7 site={_pv.get('site_id','n/a')} host={_pv.get('hostname','')}")
            try:
                _ob = provision.auto_onboard(ws_call=_ws_call)
                if _ob.get("owner_created"):
                    print(f"  auto-onboard \u00b7 fresh box -> owner+installer via {_ob.get('base')} ({_ob})")
                elif _ob.get("already"):
                    print("  auto-onboard \u00b7 already onboarded (no-op)")
                else:
                    print(f"  auto-onboard \u00b7 FAILED: {_ob}")
            except Exception as _oe:
                print(f"  auto-onboard skipped: {_oe}")
            try:
                provision.ensure_dashboard_helper(ws_call=_ws_call)
            except Exception:
                pass
            try:
                _sa = provision.ensure_services_area(ws_call=_ws_call)
                if _sa.get("created"):
                    print(f"  services area · created standing global room ({_sa.get('area_id')})")
            except Exception:
                pass
            try:
                # REGISTER 1146: anything still Hidden in ProOS's old overlay moves to the platform's own setting, once.
                try:
                    if _roomdevices is not None:
                        _mh = _roomdevices.migrate_hidden(_client)
                        if _mh.get("moved"):
                            print(f"  voice · hidden-from-Assist moved to the platform's setting: {', '.join(_mh['moved'])}")
                except Exception as _mh_e:               # noqa: BLE001
                    print(f"  voice · hidden-from-Assist move skipped: {_mh_e}")
                # REGISTER 730: the platform's voice agent is told exactly what is
                # commissioned, at every start (and every commission, via mirror).
                _vx = project.expose_assist(_client, project.load())
                if _vx.get("ok"):
                    print(f"  voice · told the platform's agent: +{len(_vx['exposed'])} "
                          f"-{len(_vx['hidden'])}")
                    if (_vx["exposed"] or _vx["hidden"]) and _journal_mod is not None:
                        _journal_mod.emit("service", "voice_exposure",
                                          {"exposed": _vx["exposed"], "hidden": _vx["hidden"]})
                else:
                    print(f"  voice · exposure not written: {_vx.get('error')}")
            except Exception as _ve:
                print(f"  voice · exposure skipped: {_ve}")
            try:
                # REGISTER 733: and every committed activity has its own sentences.
                _va = project.voice_activities(_client, project.load())
                if _va.get("ok"):
                    print(f"  voice · activities: {_va.get('action')} "
                          f"({_va.get('sentences', 0)} sentences)")
                    if _va.get("action") in ("written", "removed") and _journal_mod is not None:
                        _journal_mod.emit("service", "voice_activities",
                                          {"action": _va.get("action"),
                                           "activities": _va.get("activities") or []})
                else:
                    print(f"  voice · activities not written: {_va.get('error')}")
            except Exception as _va_e:
                print(f"  voice · activities skipped: {_va_e}")
            try:
                # REGISTER 853: and every app each room's devices carry, as instant sentences.
                from proos import voiceapps as _vapps
                _vp = _vapps.voice_apps(_client, project.load())
                if _vp.get("ok"):
                    print(f"  voice · apps: {_vp.get('action')} ({_vp.get('sentences', 0)} sentences"
                          f"{', ' + ', '.join(_vp.get('apps') or []) if _vp.get('apps') else ''})")
                    if _vp.get("action") in ("written", "removed") and _journal_mod is not None:
                        _journal_mod.emit("service", "voice_apps", {"action": _vp.get("action"), "apps": _vp.get("apps") or []})
                else:
                    print(f"  voice · apps not written: {_vp.get('error')}")
            except Exception as _vp_e:
                print(f"  voice · apps skipped: {_vp_e}")
            try:
                # REGISTER 855: and every room speaker's favourites and own playlists, as instant sentences.
                _vf = _voice_favs_write(project.load())
                if _vf.get("ok"):
                    print(f"  voice · favourites: {_vf.get('action')} ({_vf.get('sentences', 0)} sentences, "
                          f"{_vf.get('favourites', 0)} favourites)")
                    if _vf.get("action") in ("written", "removed") and _journal_mod is not None:
                        _journal_mod.emit("service", "voice_favourites", {"action": _vf.get("action"), "favourites": _vf.get("favourites", 0)})
                else:
                    print(f"  voice · favourites not written: {_vf.get('error')}")
            except Exception as _vf_e:
                print(f"  voice · favourites skipped: {_vf_e}")
            try:
                # REGISTER 894: every scene's and activity's trigger phrases, said on their own ("movie time").
                from proos import voicephrases as _vph
                _vq = _vph.voice_phrases(_client)
                if _vq.get("ok"):
                    print(f"  voice · phrases: {_vq.get('action')} ({_vq.get('sentences', 0)} sentences"
                          f"{'; clashes ' + str(_vq.get('clashes')) if _vq.get('clashes') else ''})")
                else:
                    print(f"  voice · phrases not written: {_vq.get('error')}")
            except Exception as _vq_e:
                print(f"  voice · phrases skipped: {_vq_e}")
            try:
                # REGISTER 978: the weather for today, tomorrow and each weekday, said at once from the home's own
                # forecast — the platform matches the sentence and reads the forecast; no AI (12.1 s → the platform's).
                from proos import voiceweather as _vwx
                _vw = _vwx.voice_weather(_client)
                print(f"  voice · weather: {_vw.get('action')} ({_vw.get('sentences', 0)} sentences, "
                      f"{_vw.get('provider') or 'no weather provider'})" + (f" ({_vw.get('error')})" if _vw.get('error') else ""))
            except Exception as _vw_e:
                print(f"  voice · weather skipped: {_vw_e}")
            try:
                # REGISTER 1133: more ways of saying the platform's own commands ("set the bedroom lights to 50%") —
                # the platform's own sentences file, so they are instant instead of a 10–17 s cloud AI turn.
                from proos import voicephrasebook as _vpb
                _vb = _vpb.write(_client)
                print(f"  voice · phrasebook: {_vb.get('action')}" + (f" ({_vb.get('error')})" if _vb.get('error') else ""))
            except Exception as _vb_e:
                print(f"  voice · phrasebook skipped: {_vb_e}")
            try:
                # REGISTER 866: music by name from ANY voice door — the platform's own wildcard sentence, answered with Core's words.
                from proos import voicemusic as _vmus
                _vm = _vmus.voice_music(_client)
                print(f"  voice · music: {_vm.get('action')}" + (f" ({_vm.get('error')})" if _vm.get('error') else ""))
            except Exception as _vm_e:
                print(f"  voice · music skipped: {_vm_e}")
            try:
                # REGISTER 880: the committed room speakers' service lists are kept warm, so a spoken request never
                # pays the speaker's cold read (3.4 s on the box).
                from proos import musicsearch as _msw
                _msw.start_warmer(_client, _music_speakers)
                print("  voice · music warmer: on for %s" % (", ".join(_music_speakers()) or "no speaker yet"))
            except Exception as _mw_e:
                print(f"  voice · music warmer skipped: {_mw_e}")
            try:
                # REGISTER 1139: the plan road's LEARNED sentences are retired with it. Read on Dave's box 1 Nov: five of
                # its six were saved guesses — "No 100%" → Bedroom volume 100 %, "All of them" → every light on, "Turn on" →
                # Office lights, "And a lot of" → Office lights off, "Turn it up a bit" → always the Office. ProOS's own
                # automation is removed (an installer-edited one is left alone — project.voice_write's rule).
                from proos import project as _pj_l
                from proos import homeplan as _hpl
                _lp = _pj_l.voice_write(_client, _hpl.VOICE_LEARNED_ID, None)
                print(f"  voice · learned sentences retired: {_lp.get('action')}")
            except Exception as _lp_e:
                print(f"  voice · learned skipped: {_lp_e}")
            try:
                # A2 Phase 3 (regs 272-273, Dave's ruling): Core converges
                # www/ to its shipped app copies on every boot \u2014 install
                # when different, leave alone when identical, journaled.
                # The hand-copy ritual ends here.
                _dd = provision.deploy_dashboards()
                if _dd.get("installed"):
                    print(f"  apps \u00b7 installed {_dd['installed']} -> {_dd['dest']}")
                elif _dd.get("current"):
                    print(f"  apps \u00b7 www/ already current ({', '.join(_dd['current'])})")
                if _dd.get("errors"):
                    print(f"  apps \u00b7 deploy errors: {_dd['errors']}")
            except Exception as _de:
                print(f"  apps \u00b7 deploy skipped: {_de}")
            try:
                # THE REMOTE DOOR (register 351, Dave's ruling A): Core
                # installs the ProOS integration into the platform's
                # config folder on every boot (install when different,
                # leave alone when identical) and opens it itself once the
                # platform has loaded it. Until the one restart the state
                # says so \u2014 in /health, in words.
                _di = _door.install()
                if _di.get("installed"):
                    print(f"  remote door \u00b7 installed {_di['installed']} -> {_di['dest']}")
                elif _di.get("current"):
                    print("  remote door \u00b7 files already current")
                if _di.get("errors"):
                    print(f"  remote door \u00b7 install errors: {_di['errors']}")
                _door_installed.update(_di)
                _ds = _door.state(_client, _di, force=True)
                print(f"  remote door \u00b7 {_ds.get('words')}")
            except Exception as _de:
                print(f"  remote door \u00b7 skipped: {_de}")
            try:
                # OUR CERTIFIED DRIVERS (register 969a, Dave 20 Oct: "Ship inside Core"): the ProOS versions of the
                # platform's drivers converge into custom_components on every boot — install when different, leave
                # alone when identical; the platform loads them on its next start, and /health says until it has.
                if _drivers is not None:
                    # 1301: a patch build installs only on the platform release it was built on — asked of the platform
                    try:
                        _pv = (_ws_call("get_config") or {}).get("version")
                    except Exception:                            # noqa: BLE001
                        _pv = None
                    _dv = _drivers.install(platform_version=_pv)
                    for _hb in _dv.get("held_back") or []:
                        print(f"  drivers · {_hb['domain']} held back: built on {_hb['built_on']}, platform is "
                              f"{_hb['platform']} — the platform's own runs until it is rebuilt")
                    if _dv.get("installed"):
                        print(f"  drivers \u00b7 installed {', '.join(_dv['installed'])} -> {_dv['dest']}")
                    else:
                        print(f"  drivers \u00b7 {len(_dv.get('current') or [])} already current")
                    if _dv.get("errors"):
                        print(f"  drivers \u00b7 install errors: {_dv['errors'][:5]}")
                    print(f"  drivers \u00b7 {_drivers.state(_ws_call, force=True).get('words')}")
            except Exception as _dve:
                print(f"  drivers \u00b7 skipped: {_dve}")
            try:
                # A4 (reg 278, Dave's GO): the native door leads to ProOS \u2014
                # the "proos" dashboard is the installation default, every
                # other dashboard admin-only. Converge, don't clobber.
                _nd = provision.ensure_native_door(_ws_call)
                if _nd.get("changed"):
                    print(f"  door \u00b7 converged {_nd['changed']}")
                elif _nd.get("current") and not _nd.get("errors"):
                    # register 763: this line printed beside the refusal for seven weeks — "already
                    # ProOS" is said only when nothing failed.
                    print("  door \u00b7 already ProOS (nothing written)")
                if _nd.get("errors"):
                    print(f"  door \u00b7 errors: {_nd['errors']}")
            except Exception as _ne:
                print(f"  door \u00b7 skipped: {_ne}")
            # THE WALL PANEL SETS ITSELF UP (register 940). Only on a box whose `panel` option is on — the ProOS
            # image's first boot turns it on; a panel is said, never guessed. A pass a minute until everything is
            # in place, then one every half hour (converge, don't clobber: a right box gets no writes).
            if bool(_opt("panel", False)):
                try:
                    from proos import panelsetup as _panelsetup

                    def _panel_loop():
                        while True:
                            try:
                                _ps = _panelsetup.run(
                                    _sv, _ws_call, _client._req,
                                    door_state=lambda: _door.state(_client, _door_installed or None, force=True),
                                    restart_core=lambda: _sv("POST", "/core/restart", None, 300))
                                print(f"  panel · set-up pass: done={_ps.get('done')} errors={_ps.get('errors') or []}",
                                      flush=True)
                                time.sleep(1800 if _ps.get("done") else 60)
                            except Exception as _pe:  # noqa: BLE001
                                print(f"  panel · set-up pass failed: {_pe}", flush=True)
                                time.sleep(60)
                    threading.Thread(target=_panel_loop, name="panel-setup", daemon=True).start()
                    print("  panel · this box is a wall panel: setting itself up (register 940)")
                except Exception as _pse:  # noqa: BLE001
                    print(f"  panel · set-up not started: {_pse}")
            # REGISTER 1253 — ASSIST'S PLATFORM TOOLS ARE KEPT BY CORE, ON EVERY BOX (Dave, 8 Nov: "yes please"). The
            # platform's tool server (the Home Assistant MCP Server add-on) was never in the image or Core's set-up, so the
            # move to the G-Flip left Assist without the platform's integration details, log and service calls. A pass at
            # start, then every half hour once in place (a minute while not); a right box gets no writes.
            try:
                from proos import assisttools as _assisttools

                def _mirror_keeper():
                    global _ha_mcp_at
                    while True:
                        try:
                            _mk = _assisttools.ensure(_sv)
                            _ha_mcp_state["keeper"] = dict(_mk, at=time.time())
                            print(f"  assist · platform tools add-on: {_mk}", flush=True)
                            if _mk.get("done") and _ha_mcp is None:
                                _ha_mcp_at = 0.0                 # found now, not after the five-minute wait
                                _mcp_client()
                            time.sleep(1800 if _mk.get("done") else 60)
                        except Exception as _mke:  # noqa: BLE001
                            _ha_mcp_state["keeper"] = {"done": False, "error": str(_mke)[:200], "at": time.time()}
                            print(f"  assist · platform tools add-on pass failed: {_mke}", flush=True)
                            time.sleep(60)
                threading.Thread(target=_mirror_keeper, name="assist-tools", daemon=True).start()
            except Exception as _mke0:  # noqa: BLE001
                print(f"  assist · platform tools keeper not started: {_mke0}")
            # REGISTER 1255 — THE ONE UNIFI CARD KEEPS THE PLATFORM'S UNIFI NETWORK CONNECTION. Every box; a home with no
            # card sign-in, or a console without UniFi Network, gets nothing. Sets it up when missing, answers the
            # platform's own sign-in request; never removes one (that is the installer's Set Up Again).
            try:
                def _unifi_keeper():
                    time.sleep(90)                               # after the platform and the console card are up
                    while True:
                        try:
                            _uk = _unifi_link(replace=False)
                            if not str(_uk.get("skipped") or "").startswith("the UniFi card has no sign-in"):
                                for _ua, _uo in (_uk.get("apps") or {}).items():
                                    print(f"  unifi · the card's platform link ({_ua}): {_uo.get('did') or _uo.get('skipped') or _uo.get('words') or _uo.get('error')}", flush=True)
                            time.sleep(1800 if _uk.get("done") else 300)
                        except Exception as _uke:  # noqa: BLE001
                            print(f"  unifi · the card's platform link pass failed: {str(_uke)[:160]}", flush=True)
                            time.sleep(300)
                threading.Thread(target=_unifi_keeper, name="unifi-link", daemon=True).start()
            except Exception as _uke0:  # noqa: BLE001
                print(f"  unifi · link keeper not started: {_uke0}")
            # THE BOX KNOWS WHERE IN THE WORLD IT IS (register 1002). A box never told its time zone and country (UTC,
            # none — every box ProOS onboarded) asks the platform's own location service once and writes the answer;
            # a box a person has told is never touched. A pass every ten minutes until done (it needs the internet).
            try:
                from proos import homelocale as _hl

                def _hl_loop():
                    while True:
                        try:
                            _h = _hl.ensure(_ws_call)
                            if _h.get("changed") or _h.get("error"):
                                print(f"  locale · {_h}", flush=True)
                            if _h.get("done"):
                                return
                        except Exception as _he:  # noqa: BLE001
                            print(f"  locale · pass failed: {_he}", flush=True)
                        time.sleep(600)
                threading.Thread(target=_hl_loop, name="home-locale", daemon=True).start()
            except Exception as _hse:  # noqa: BLE001
                print(f"  locale · not started: {_hse}")
            # THE BOX'S ADDRESS IS ProOS'S (register 945). On a box whose platform is bound inside the box (the ProOS
            # image), the address the platform gives out for itself is kept at the box's own address — ProOS's door —
            # and moved when the box's address moves. A box whose platform listens on the home's network is untouched.
            try:
                from proos import platformdoor as _pdoor

                def _pdoor_loop():
                    last = None
                    while True:
                        try:
                            _pd = _pdoor.ensure(_sv, _ws_call)
                            if _pd.get("changed") or (_pd.get("error") and _pd.get("error") != last):
                                print(f"  door · the platform's address: {_pd}", flush=True)
                            last = _pd.get("error")
                        except Exception as _pde:  # noqa: BLE001
                            print(f"  door · address pass failed: {_pde}", flush=True)
                        time.sleep(60)
                threading.Thread(target=_pdoor_loop, name="platform-door", daemon=True).start()
            except Exception as _pdse:  # noqa: BLE001
                print(f"  door · address keeper not started: {_pdse}")
        except Exception as _e:
            print(f"  provision skipped: {_e}")
    # REGISTER 1263 — EVERY BOX IS ProOS-ONLY FROM ITS FIRST START (Dave 9 Nov 07:52: "on by default"): the platform's own
    # announcement is withdrawn by the door within a minute, and the front door lets only ProOS sign in — unless a tech
    # turned it off (remembered in Core's data).
    try:
        from proos import door as _dr_q, frontdoor as _fd_q
        if os.environ.get("SUPERVISOR_TOKEN"):
            print("  only ProOS · %s" % _fd_q.ensure_default(_dr_q.HA_CONFIG, _dr_q.QUIET_FILE,
                                                             os.environ.get("PROOS_DATA_DIR", "/data")), flush=True)
    except Exception as _oqe:                                                # noqa: BLE001
        print(f"  only ProOS · not set: {_oqe}", flush=True)
    if catalog:
        try:
            _cat = catalog.sync()
            print(f"  catalog \u00b7 v{_cat.get('version','?')} ({len(_cat.get('integrations',{}))} integrations, synced={_cat.get('synced')})")
        except Exception as _e:
            print(f"  catalog sync skipped: {_e}")
    if users:
        try:
            _chk = users.manage_check(_ws_call)
            print(f"  users \u00b7 {_chk['hint']}")
        except Exception as _e:
            print(f"  users check skipped: {_e}")
    if consent:
        try:
            _ce = consent.apply(_ws_call)
            print(f"  consent applied={_ce.get('applied')} eff={_ce.get('effective')}")
        except Exception as _e:
            print(f"  consent skipped: {_e}")
    # Music Assistant is an optional, certified ProOS integration (off by
    # default). The layer + commissioner are always constructed so the
    # on-demand endpoints (/music, /music/setup, /music/connect, /integrations)
    # keep working, but Core only auto-commissions and connects MA at boot when
    # the integration is enabled — so a disabled or absent MA produces no boot
    # retries and no connect errors.
    _music = MusicLayer(_client)
    # UniFi Protect is a certified ProOS integration too: ProCore owns the native
    # HA integration (camera entities + go2rtc) via the same discovery-flow path.
    try:
        _unifi_layer = unifi.UnifiLayer(_client) if unifi else None
    except Exception as _e:
        _unifi_layer = None
        print(f"  unifi layer skipped: {_e}", flush=True)
    _ma = MaCommissioner(_ma_conn)

    # THE PAIRING USER MUST BE ADMIN (register 23c/25): checked whenever the
    # Music discovery record exists — independent of the music_assistant
    # option, because reality is the record. Since register 445 this is a
    # READ-BACK on the platform's own link, not a promotion over a forged
    # channel: what the engine says about its users is printed, and a
    # refusal for want of admin is printed as the finding it is.
    def _music_pairing_boot():
        import time as _t
        for _n in range(8):
            _t.sleep(45 if _n else 20)
            try:
                if not (_ma_conn() or (None,))[0]:
                    continue
                r = _ma.pairing_admin()
                st = r.get("state")
                if st == "promoted":
                    print("  music · pairing user promoted to admin on the "
                          "platform's own link (read back: admin)", flush=True)
                    if _journal_mod is not None:
                        _journal_mod.emit("site", "auto_heal", {
                            "action": "music_pairing_promoted",
                            "user": "homeassistant_system"})
                elif st == "already_admin":
                    print("  music · pairing user is admin (read back)", flush=True)
                elif st == "not_admin":
                    print("  music · NOT ADMIN on the platform's own link — "
                          "%s" % r.get("fix"), flush=True)
                elif st == "link_admin_no_pairing_user":
                    print("  music · the platform's link has admin (the user "
                          "list answered); no user named %s — engine users: %s"
                          % (MaCommissioner.PAIRING_USER,
                             ", ".join("%s(%s)" % (u.get("username"), u.get("role"))
                                       for u in r.get("users") or []) or "none"),
                          flush=True)
                else:
                    print("  music · pairing check: %s" % st, flush=True)
                # ── AND THE ENGINE WEARS OUR NAME (register 557) ────────────
                # Dave: "I cant have Music Assistant show in native client
                # apps." The engine names itself to the network and on this
                # box that name had never been set — its own /info answered
                # {"name": null}. Commissioning fills it in, here, on the pass
                # that has already proved the link works, so no installer ever
                # opens the engine's own UI to type the product's name in.
                # Whatever the engine answers is PRINTED, including "this
                # engine has no such setting" — which is a finding about the
                # engine's version, not a failure to retry.
                try:
                    nm = _ma.set_server_name()
                    if nm.get("state") == "named":
                        print("  music · engine named on the network: %s "
                              "(read back from the engine)" % nm.get("name"),
                              flush=True)
                        if _journal_mod is not None:
                            _journal_mod.emit("site", "auto_heal", {
                                "action": "music_server_named",
                                "name": nm.get("name")})
                    elif nm.get("state") == "already_named":
                        print("  music · engine already named on the network: "
                              "%s" % nm.get("name"), flush=True)
                    elif nm.get("state") == "engine_has_no_name_setting":
                        print("  music · this engine has no network-name "
                              "setting — it keeps its own name until it is "
                              "updated (keys: %s)"
                              % ", ".join(nm.get("keys") or []), flush=True)
                    else:
                        print("  music · engine name: %s" % nm, flush=True)
                except Exception as _e:                          # noqa: BLE001
                    print("  music · engine name not set: %s" % _e, flush=True)
                return
            except Exception as _e:                              # noqa: BLE001
                print("  music · pairing-admin check retry: %s" % _e,
                      flush=True)
    threading.Thread(target=_music_pairing_boot, daemon=True).start()

    # REGISTER 1348 — EVERYTHING LINKED AUTOMATICALLY (Dave 14 Nov 15:04). The box reads ProOS Connect's word on its keys
    # at start and every POLICY_TTL_S; each key Connect holds is then removed from the box (the AI and picture keys, the
    # photo search key, a pasted Apple Music token, a loaded Apple push key). The box ends up holding none.
    try:
        from proos import connectkeys as _ck_boot, applemusic as _am_boot
        if _assist is not None:
            _ck_boot.RETIRE.append(_assist.retire_box_keys)
        _ck_boot.RETIRE.append(_am_boot.retire_box_token)
        _ck_boot.RETIRE.append(_retire_push_keys)

        def _connect_keys_loop():
            while True:
                try:
                    _ck_boot.refresh()
                except Exception as _e:                          # noqa: BLE001
                    print("  [connect] keys check failed: %s" % _e, flush=True)
                try:                    # REGISTER 1350: the app tile library — mirrored from Connect, wordmarks reported
                    from proos import tilesync as _ts_boot
                    _r = _ts_boot.sync()
                    if _r.get("fetched") or _r.get("removed") or _r.get("failed"):
                        print("  [connect] app tiles from ProOS Connect: %d fetched, %d removed, %d failed"
                              % (len(_r.get("fetched") or []), len(_r.get("removed") or []), len(_r.get("failed") or [])),
                              flush=True)
                    _ts_boot.report_wanted(_site_app_names())
                except Exception as _e:                          # noqa: BLE001
                    print("  [connect] app tiles check failed: %s" % str(_e)[:160], flush=True)
                time.sleep(_ck_boot.POLICY_TTL_S)
        threading.Thread(target=_connect_keys_loop, name="connect-keys", daemon=True).start()

        # REGISTER 1627 — Google Nest: the driver's pass kept fresh (proos/nestlink.py), and the driver added to the platform
        # when an account is linked. The platform answers "no such integration" until it has restarted with the driver in.
        from proos import nestlink as _nl_boot

        def _nest_ensure_driver():
            try:
                _have = _client._req("GET", "/api/config/config_entries/entry?domain=proos_nest") or []
                if isinstance(_have, list) and _have:
                    return {"ok": True}
                _r = _client._req("POST", "/api/config/config_entries/flow", {"handler": "proos_nest"}) or {}
                if _r.get("type") in ("create_entry", "abort"):
                    return {"ok": True}
                return {"ok": False, "why": "the ProOS Nest driver did not finish being added (%s)" % str(_r.get("type"))[:40]}
            except Exception as _e:                              # noqa: BLE001
                return {"ok": False, "why": "The ProOS Nest driver is not loaded yet. Restart the platform, then it is added "
                                            "by itself. (%s)" % str(_e)[:80]}
        _nl_boot.ENSURE_DRIVER = _nest_ensure_driver

        def _nest_pass_loop():
            _added = False
            while True:
                try:
                    _st = _nl_boot.tick()
                    if _st and not _added:                       # linked, and the driver may not have been loaded at the time
                        _added = bool(_nest_ensure_driver().get("ok"))
                except Exception as _e:                          # noqa: BLE001
                    print("  nest · pass check failed: %s" % str(_e)[:160], flush=True)
                time.sleep(60)
        threading.Thread(target=_nest_pass_loop, name="nest-pass", daemon=True).start()

        # REGISTER 1632 — ProOS Cameras stopped at every start of the box and stayed stopped. The box's own watchdog is
        # turned on for it (proos/proscams.py keep_running), two minutes after Core starts so the box has settled.
        def _cameras_keep_running():
            time.sleep(120)
            try:
                from proos import proscams as _pc_boot
                if _pc_boot.keep_running(_sv):
                    print("  cameras · the box will now restart ProOS Cameras by itself if it stops", flush=True)
            except Exception as _e:                              # noqa: BLE001
                print("  cameras · watchdog not set: %s" % str(_e)[:120], flush=True)
        threading.Thread(target=_cameras_keep_running, name="cameras-keep", daemon=True).start()

        def _presence_loop():
            # REGISTER 1358: the platform adds every new sign-in's tracker to its person; within a minute ProOS puts
            # the record back on that person's Primary Device.
            from proos import presence as _pr_boot
            while True:
                time.sleep(_PRESENCE_EVERY_S)
                try:
                    _pr_boot.keep(_presence_read, _presence_write, _presence_users, _presence_create)
                except Exception as _e:                          # noqa: BLE001
                    print("  presence · check failed: %s" % str(_e)[:160], flush=True)
        threading.Thread(target=_presence_loop, name="presence", daemon=True).start()
    except Exception as _e:                                      # noqa: BLE001
        print("  [connect] keys check not started: %s" % _e, flush=True)

    ma_enabled = bool(cfg.get("music_assistant", False))

    if ma_enabled:
        def _music_boot():
            for _ in range(6):
                try:
                    r = _music.ensure_integration()
                    print(f"  music · ensure: {r}", flush=True)
                    if r.get("loaded"):
                        return
                except Exception as e:
                    print(f"  music · ensure error: {e}", flush=True)
                time.sleep(15)
        threading.Thread(target=_music_boot, name="proos-music-boot", daemon=True).start()

        def _ma_probe():
            time.sleep(20)  # let MA settle after a cold boot
            conn = _ma_conn()  # persisted, or read+validate HA's stored token
            if not conn:
                print("  MA · not connected — no usable Music token yet "
                      "(is the Music integration set up?)", flush=True)
                return
            try:
                inv = _ma.inventory()
                sv = inv.get("server", {})
                print(f"  MA · connected v{sv.get('version')} schema {sv.get('schema')}: "
                      f"{len(inv.get('providers', []))} provider(s), "
                      f"{len(inv.get('players', []))} player(s)", flush=True)
            except Exception as e:
                print(f"  MA · token present but connect failed: {e}", flush=True)
        threading.Thread(target=_ma_probe, name="proos-ma-probe", daemon=True).start()
        print("  Music Assistant: certified integration ENABLED "
              "-> GET /music, /music/setup, /music/connect", flush=True)
    else:
        print("  Music Assistant: certified integration available (disabled) "
              "-> enable in add-on options to use", flush=True)
    global BACKUP_PASSWORD
    if cfg.get("backup_password"):
        BACKUP_PASSWORD = cfg["backup_password"]
    # ONE PROOS ACCOUNT (register 970rr). The platform's own command-line sign-in provider asks Core about a ProOS
    # account; Core asks Connect. The program and its key go in the platform's config folder on every start; the
    # platform's configuration gets the ProOS sign-in once — checked by the platform itself before its one restart, and
    # put back exactly as it was if the platform's check refuses it.
    try:
        from proos import accountsignin as _acs
        _acs_prog = _acs.write_program()
        _acs_cfg = _acs.ensure_config()
        print(f"  accounts · ProOS sign-in program {_acs_prog}; platform configuration {_acs_cfg}", flush=True)
        if _acs_cfg == "added":
            def _acs_take():
                try:
                    _sv("POST", "/core/check", None, 300)
                except Exception as _ce:                                     # noqa: BLE001
                    print(f"  accounts · the platform's check refused the ProOS sign-in ({str(_ce)[:160]}) — "
                          f"configuration {_acs.undo_config()}, NOT restarted", flush=True)
                    return
                print("  accounts · the platform checked its configuration; restarting it once to take the ProOS "
                      "sign-in", flush=True)
                try:
                    _sv("POST", "/core/restart", None, 300)
                except Exception as _re:                                     # noqa: BLE001
                    print(f"  accounts · restart: {str(_re)[:120]}", flush=True)
            threading.Thread(target=_acs_take, name="proos-accounts", daemon=True).start()
    except Exception as _acse:                                               # noqa: BLE001
        print(f"  accounts · ProOS sign-in not set up: {_acse}", flush=True)
    # THE PROOS VOICE FROM PROOS CONNECT (register 969u). Core answers the platform's Wyoming protocol on its own
    # add-on network, joins Connect, and once Dave has approved the box there gives the platform the engine. A pass
    # a minute until the voice is in force, then every ten minutes (a right box gets no writes).
    try:
        from proos import connectvoice as _cvm
        _cvm.serve()

        def _connect_voice_loop():
            # register 969v: the remote-access line follows Connect's answer every 20 s (a drop is re-opened, a
            # revoke closes it within the same); the full pass (join, voice engine, pipeline) as before.
            from proos import connecttunnel as _ctm
            time.sleep(20)
            last, last_line, next_full = None, None, 0.0
            while True:
                try:
                    if time.time() >= next_full:
                        try:
                            _loc = (_client._req("GET", "/api/config") or {}).get("location_name") or ""
                        except Exception:                                # noqa: BLE001
                            _loc = ""
                        _cr = _cvm.converge(_sv, _ws_call, _client._req, str(_opt("home_id", "") or ""),
                                            _loc, CORE_VERSION)
                        _tun = _ctm.wanted((_cr.get("status") or {}).get("status"), _cr.get("tunnel"))
                        if (_cr.get("status") or {}).get("status") == "approved":
                            # 970qq: this home's usernames on Connect's directory, as fingerprints — so the app finds
                            # the home away from home from a username alone (the box still checks the password)
                            _dr = _cvm.publish_directory(_cvm.usernames(_ws_call), _loc)
                            if _dr.get("sent") or _dr.get("error"):
                                print(f"  remote · ProOS Connect directory: {_dr}", flush=True)
                            # 970rr: this home's ProOS accounts → their users on the box switched on or off to match
                            try:
                                from proos import accountsignin as _acs2
                                _pl = (_cvm._call("POST", "/v1/people", {}) or {}).get("people")
                                if isinstance(_pl, list):
                                    _up = _acs2.upkeep(_pl, _ws_call)
                                    if _up.get("changed") or _up.get("copies_dropped") or _up.get("error"):
                                        print(f"  accounts · ProOS accounts kept right: {_up}", flush=True)
                            except Exception as _upe:                        # noqa: BLE001
                                print(f"  accounts · ProOS accounts not checked: {str(_upe)[:120]}", flush=True)
                        _now = (_cr.get("status") or {}).get("status"), bool(_cvm.engine())
                        if _now != last:
                            print(f"  voice · ProOS Connect: {_cr.get('status')} engine={_cvm.engine()}", flush=True)
                            last = _now
                        next_full = time.time() + (600 if _cvm.engine() else 60)
                    else:
                        _st = _cvm.status()
                        _tun = _ctm.wanted(_st.get("status"), _st.get("tunnel"))
                    _ln = _ctm.keep(_tun).get("line")
                    if _ln != last_line:
                        print(f"  remote · ProOS Connect line: {_ln} {(_tun or {}).get('listen') or ''}", flush=True)
                        last_line = _ln
                    time.sleep(20)
                except Exception as _cle:                                # noqa: BLE001
                    print(f"  voice · ProOS Connect pass failed: {_cle}", flush=True)
                    time.sleep(60)
        threading.Thread(target=_connect_voice_loop, name="proos-connect-voice", daemon=True).start()
        print(f"  voice · the ProOS voice answers on port {_cvm.PORT}; joining {_cvm.CONNECT_URL}", flush=True)
    except Exception as _cvse:                                           # noqa: BLE001
        print(f"  voice · ProOS Connect voice not started: {_cvse}", flush=True)
    # 969z: a network change still waiting for Keep when Core started is put back on time, not forgotten
    try:
        from proos import netchange as _nc
        _nc.arm(_sv, (lambda k, d: _journal_mod.emit("site", k, d)) if _journal_mod is not None else None)
    except Exception as _nce:                                            # noqa: BLE001
        print(f"  network · waiting change not re-armed: {_nce}", flush=True)
    # 970a: weather is standard — the platform's own forecast service, at the location Pro sets. A pass every five
    # minutes (a right box gets reads only), so a move made in Pro › Location reaches the forecast within that.
    def _weather_std_loop():
        from proos import weatherstd as _wsm
        time.sleep(30)
        last = None
        while True:
            try:
                r = _wsm.ensure(_ws_call, _client._req)
                _WEATHER_STD["last"] = r
                key = json.dumps(r, sort_keys=True)
                if key != last:
                    print(f"  weather · {r}", flush=True)
                    last = key
            except Exception as _wse:                                    # noqa: BLE001
                print(f"  weather · pass failed: {_wse}", flush=True)
            time.sleep(300)
    threading.Thread(target=_weather_std_loop, name="proos-weather-std", daemon=True).start()

    # REGISTER 1222 — keep "where ProOS last saw each wired device" fresh, so a device a switched-off port has taken
    # off the network can still be found. One read of the map every ten minutes, only when the installer has given
    # ProOS its console sign-in; the sign-in is reused for ten minutes (uniconsole.SESSION_SECONDS), so this costs the
    # console one login per ten minutes at most.
    def _port_seen_loop():
        from proos import uniconsole as _uc
        time.sleep(90)
        while True:
            try:
                if _creds.get(_uc.SVC_LOGIN):
                    _port_map_now()
            except Exception as _pse:                                    # noqa: BLE001
                print(f"  ports · seen pass failed: {_pse}", flush=True)
            time.sleep(600)
    threading.Thread(target=_port_seen_loop, name="proos-port-seen", daemon=True).start()
    threading.Thread(target=_habits_loop, name="proos-habits", daemon=True).start()
    threading.Thread(target=_sweep_loop, name="proos-sweep-daily", daemon=True).start()
    threading.Thread(target=_platform_faults_loop, name="proos-platform-faults", daemon=True).start()
    threading.Thread(target=_outcome_loop, name="proos-outcome", daemon=True).start()   # register 1179
    threading.Thread(target=_repairs_loop, name="proos-repairs", daemon=True).start()   # register 1326
    threading.Thread(target=_health_assist_loop, name="proos-health-assist", daemon=True).start()   # register 1180
    threading.Thread(target=_reconnect_loop, name="proos-reconnect", daemon=True).start()
    if _WATCH_REDISCOVER_SEC > 0:
        threading.Thread(target=_watch_rediscover_loop, name="proos-watch-heal", daemon=True).start()
        threading.Thread(target=_atv_learn_loop, name="proos-atv-learn", daemon=True).start()
        # The proactive Pro: confirmed watcher faults -> plain-language notice
        # to every phone in the home, and a close-out when it recovers.
        global _proactive
        if _proactive_mod is not None and _watcher is not None:
            _proactive_mod.RECIPIENTS_FN = _alert_recipients    # register 1022: ProOS iPhone/iPad apps only
            _proactive = _proactive_mod.Proactive(
                _client, _watcher, enabled=lambda: bool(_opt("proactive_notify", True)),
                incidents=(_healthmon_mod.incidents if _healthmon_mod is not None else None))
            _proactive.start()
        # Room activity verdicts as HA sensors — the one-trigger-per-room feed
        # for overlaid control systems (Savant now, Control4 next) and for any
        # HA automation that wants "what is this room doing" as a fact.
        global _ctlbridge
        if _ctlbridge_mod is not None:
            _ctlbridge = _ctlbridge_mod.ActivityPublisher(
                _client, project, get_controller,
                enabled=lambda: bool(_opt("activity_sensors", True)),
                savant_host=str(_opt("savant_host", "") or ""),
                witnesses=(lambda: _netev_mod.load_witnesses())
                    if _netev_mod else {})
            _ctlbridge.converge = bool(_opt("intent_convergence", False))
            # monitor | activities — the awareness posture (reset, 2 Aug)
            _ctlbridge.awareness = str(_opt("awareness_mode",
                                            "activities") or "activities")
            _ctlbridge.auto_home_weather = bool(
                _opt("auto_home_weather", True))
            # THE SAVANT FEED (register 629/630, 28 Sep 2026). A Savant
            # profile, written from Savant's own Developer's Guide, connects
            # to this port and reads the room verdicts as they change;
            # nothing runs on the Savant host. Switched on in PRO (Systems >
            # Savant), kept in Core's own store — never an add-on option,
            # never the platform's UI (Dave, 28 Sep).
            if _savantfeed_mod is not None and _savantfeed_mod.load_config().get("enabled"):
                _savant_start()
            # additive: throttled health scan riding the sweep's own snapshot
            if _healthmon_mod is not None:
                # prepare-posture incidents need the display's config entry;
                # hand healthmon the same fetch /project/prepare uses.
                try:
                    _healthmon_mod.prepare_entry_fn = _prepare_entry_for
                except Exception:                                # noqa: BLE001
                    pass
                # session-stability heal wiring (sessmon, 2 Aug): reload
                # only fires automatically when auto_heal is on.
                try:
                    _healthmon_mod.AUTO_HEAL = bool(_opt("auto_heal", False))
                    _healthmon_mod.CLIENT = _client
                    # 691: no ProOS sign-in to the controller — the client table it read
                    # is not used; topology is consciously uncovered.
                    _healthmon_mod.NET_CLIENT = None
                except Exception:                                # noqa: BLE001
                    pass
                # WEDGED MUSIC ENGINE (check #8, 9 Aug): the evidence is the
                # engine's own add-on log, the repair is a restart. Injected
                # here so healthmon needs no Supervisor of its own.
                try:
                    _healthmon_mod.MUSIC_LOG = _music_log_tail
                    _healthmon_mod.MUSIC_RESTART = _music_restart
                except Exception:                                # noqa: BLE001
                    pass
                # WITNESS BLACKOUT (check #11, A-6, 16 Aug): healthmon needs
                # the watcher's own mute list to tell "one integration went
                # quiet" from "forty devices died". Same injection idiom as
                # everything above, so healthmon still owns no transport.
                try:
                    _healthmon_mod.WATCHERS = (
                        lambda: (_watcher.report() if _watcher else {}))
                except Exception:                                # noqa: BLE001
                    pass
                # A-8 (Dave's switch test, 16 Aug): the watcher must know when
                # the network gear itself is down, so it stops calling a panel
                # "resting" when it may simply have been cut off. healthmon
                # owns infrastructure; the watcher asks it rather than forming
                # a second opinion about the network.
                try:
                    if _watcher is not None:
                        _watcher.gear_down_fn = _healthmon_mod.gear_down
                except Exception:                                # noqa: BLE001
                    pass
                # REGISTER 1021: no switch-port reading exists since 691, so none is wired — the watcher's port_fn and
                # monitor's PORTS_FN stay unset (their port-aware verdicts are dormant until a platform source exists).
                try:
                    if _watcher is not None:
                        _watcher.physical_status_fn = _physical_status
                except Exception:                                # noqa: BLE001
                    pass
                # STAGE 3 BUILD 4 (16 Aug): the controller states what its
                # gear IS. healthmon's infra check reads this instead of
                # fingerprinting trackers; None (no controller) means the
                # check claims nothing — consciously uncovered, never guessed.
                try:
                    _healthmon_mod.GEAR_FN = _controller_gear
                    _healthmon_mod.GEAR_HISTORY_FN = _gear_history          # register 926 item 4
                    # 688: is there a network controller integration at all? Read
                    # from the platform's own entries on every scan (unifinet._conf).
                    _healthmon_mod.GEAR_CONFIGURED_FN = _network_integration_present   # 691
                except Exception:                                # noqa: BLE001
                    pass
                # THE BOX'S OWN UPDATE, FROM THE PLATFORM'S OWN UPDATE ENTITY
                # (plan item 2, T8; mirror ruling). The Supervisor already
                # publishes update.<add-on> with installed/latest versions; it
                # is found by IDENTITY — the device whose identifiers carry
                # ("hassio", <this add-on's slug>) — never by its name.
                def _self_update_eid(_c={}):
                    if "eid" in _c:
                        return _c["eid"]
                    try:
                        from proos import sysadmin as _sa
                        _c["eid"] = _healthmon_mod.find_self_update(
                            _client.device_registry() or [], _client.entity_registry() or [],
                            (_sa.self_info() or {}).get("slug"))
                        if _c["eid"] is None:
                            _c.pop("eid")        # not found this pass; asked again next scan
                        return _c.get("eid")
                    except Exception:                            # noqa: BLE001
                        return None
                _healthmon_mod.SELF_UPDATE_FN = _self_update_eid
                _healthmon_mod.RUNNING_VERSION = CORE_VERSION     # register 681
                _ctlbridge.healthcheck = lambda snap: _healthmon_mod.scan(
                    snap, project, get_controller,
                    (_netev_mod.load_witnesses() if _netev_mod else {}))
                _ctlbridge.gearcheck = _healthmon_mod.gear_pass        # plan A1: the gear card on the sweep's clock
                _healthmon_mod.PUSH_STATUS_FN = push_status              # plan B1: alerts that fail are said
                _healthmon_mod.MIRROR_STATE_FN = lambda: (_mcp_client(), dict(_ha_mcp_state))[1]   # 1253: Assist's platform tools
                def _addr_sources():                            # 1201: the integrations' own records + devices
                    with open(_HA_STORAGE_ENTRIES) as f:
                        ents = (json.load(f).get("data") or {}).get("entries", []) or []
                    return ents, (_client.device_registry() or [])
                _healthmon_mod.ADDR_SOURCES_FN = _addr_sources
                def _device_reading(eid):                       # plan A2: device watch's own item
                    if _watcher is None:
                        return None
                    try:
                        return next((i for i in (_watcher.report() or {}).get("items") or []
                                     if i.get("entity") == eid), None)
                    except Exception:                            # noqa: BLE001
                        return None
                _ctlbridge.device_reading = _device_reading
            _ctlbridge.start()
        print(f"  watches · self-heal every {_WATCH_REDISCOVER_SEC}s", flush=True)
        print("  backups · on the platform's own schedule (register 662)")
    # Remove the stale custom Apple sign-in page an earlier build wrote to /www —
    # Apple auth now runs entirely through MA's native config-flow (nothing here).
    try:
        _stale = os.path.join(_HA_CONFIG_DIR, "www", "proos_apple_auth.html")
        if os.path.exists(_stale):
            os.remove(_stale)
    except Exception:  # noqa: BLE001
        pass
    print(f"  serving on http://0.0.0.0:{port}  (room: {area})")
    print(f"  try: curl http://localhost:{port}/rooms/{area.replace(' ', '%20')}/activities")
    ThreadingHTTPServer.allow_reuse_address = True
    # THE BOX'S OWN ADDRESS (register 945): Core also answers inside its container on port 80. The add-on's "80/tcp"
    # mapping is OFF on every box (config.yaml); the ProOS image turns it on, after the image has moved the platform
    # inside the box — so only there does the box's plain address open ProOS's front door. Best effort, never fatal.
    if port != 80:
        def _door80():
            try:
                _proos_server(80, Handler).serve_forever()
            except Exception as _e80:  # noqa: BLE001
                print(f"  door · port 80 not served: {_e80}", flush=True)
        threading.Thread(target=_door80, name="door-80", daemon=True).start()
    try:
        _proos_server(port, Handler).serve_forever()
    except OSError as e:
        if e.errno in (48, 98):  # macOS / Linux "address already in use"
            sys.exit(f"\nPort {port} is already in use — is Core already running?\n"
                     f"  Stop it with:  lsof -ti:{port} | xargs kill\n"
                     f"  Or set a different \"port\" in config.json.")
        raise


if __name__ == "__main__":
    main()
