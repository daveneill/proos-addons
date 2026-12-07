"""
ProOS Core -- control-system bridge publisher.

Publishes ProOS's room-activity VERDICTS as plain HA sensor entities, one per
committed room:

    sensor.proos_activity_<area>   state: watch_apple_tv | watch_shield |
                                          watch_tv | ... | off

Why: an overlaid control system (Savant today, Control4's full build next)
reacts to ProOS through the state bridge -- and without this, its programmer
must re-assemble "which activity is this room in" from raw device variables
(TV power + input + source state), duplicating in Blueprint the evidence-
weighing ProOS already does. Publishing the CONCLUSION means the overlay wires
ONE trigger per room, and every consumer -- Savant, Control4, an HA automation,
a wall keypad -- reads the same verdict the dashboards show. Truth is computed
once, in ProOS, from actual device state; everything else mirrors it.

The sensors ride HA's normal state stream, so the Savant AV bridge profile
(proos_savant_av.xml) forwards them automatically as
CurrentState_sensor.proos_activity_<area> -- no XML change, no extra wiring.

Also (optional): a liveness sensor for the overlay controller host itself --
binary_sensor.proos_savant_host -- read from the platform's router tracker for the host's address (register 448).
Savant is a closed box; whether its HOST is alive is the one signal it can't
refuse to give us.

State is published via POST /api/states (a bare state entity, not a registry
entity) -- correct for a mirror: it carries no controls, costs nothing when
unused, and vanishes if Core stops publishing.
"""
from __future__ import annotations

from .live_ha import all_states as _all_states  # register 173: one seam
import re
import json
import threading
import time
from .membership import area_of

from proos import sentence as _sent
from proos import homesummary as _hsum
from proos import vitals as _vitals

try:                                    # additive: event journal (write-only,
    from . import journal as _jrnl     # never read back into behavior)
except Exception:                       # noqa: BLE001
    _jrnl = None

try:                                    # additive: music-room status producer.
    from . import musicstat as _music   # fills the SAME sensor for kind='music'
except Exception:                       # noqa: BLE001
    _music = None

_INTERVAL = 2          # seconds between sweeps; publishes only on change
HEALTH_SCAN_EVERY_S = 60  # health scan on the wall clock, not a sweep count (register 649)


def _slug(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")
    return s or "x"



# Input-shaped source strings (mirrors appctl._INPUT_RE — one vocabulary
# for "this is an input, not content").
_INPUT_SHAPED = re.compile(
    r"^(hdmi|av|input|source|component|composite|video|vga|dvi|scart|usb|pc|"
    r"rgb|cable|antenna|tuner|aux|line|dtv|atv|tv|live tv|screen ?mirroring|"
    r"airplay)\b", re.I)


def _norm_txt(x) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(x or "").lower())


def route_matches(a, disp_src) -> bool:
    """Does the display's reported input correspond to this activity's
    commissioned route? Normalised containment either way."""
    if not disp_src:
        return False
    r = getattr(a, "route", None) or {}
    cand = (r.get("display_input") or r.get("hdmi_code")
            or r.get("c4_source") or r.get("select_source"))
    if not cand:
        return False
    n1, n2 = _norm_txt(cand).replace("key", ""), _norm_txt(disp_src)
    if not (n1 and n2):
        return False
    if n1 == n2:
        return True
    # REGISTER 447: "either way containment" let HDMI 1 match HDMI 10 and
    # HDMI 11. A route still matches a LONGER display label ("HDMI 1 - Apple
    # TV", "Apple TV (HDMI 2)") — but never one where the next character is
    # another digit, and never the other way round (the display's word is
    # never a substring of ours).
    if n1 in n2:
        i = n2.index(n1) + len(n1)
        return not (i < len(n2) and n2[i].isdigit()) and not (n2.index(n1) > 0 and n2[n2.index(n1) - 1].isdigit())
    return False


def effective_state(eid, snapall):
    """A media_player's honest state — the SESSION speaks for itself.

    CORRECTED DOCTRINE (Dave, 7 Aug — the 4 Aug 'remote = power' rule was wrong
    from the start, and most brand media players present the same way, so this is
    brand-agnostic). A device's paired `remote.` entity (an androidtv_remote, a
    device_tracker, a cast link…) is a CONNECTIVITY witness, not power: it stays
    "on" whenever Home Assistant can still REACH the device — standby included —
    so it CANNOT tell 'genuinely on with a wedged session' apart from 'off but
    reachable'. Reading it as power invented a false 'on' (Family Room Apple TV,
    7 Aug: remote on, player off, device genuinely OFF).

    So the media_player session IS the state. The rare case where a session lies
    'off' while the device is truly playing is caught by the room's TRAFFIC
    witness (real streaming bandwidth) — the reliable signal — never the remote.
    The remote is surfaced as connectivity only.

    Pure. Returns (state, False); a device is never 'wedged on' by a connectivity
    signal any more (the flag is kept so callers are untouched).
    """
    snap = snapall or {}
    if not isinstance(eid, str) or "." not in eid:
        return (None if eid is None else
                ((snap.get(eid) or {}).get("state")), False)
    return (snap.get(eid) or {}).get("state"), False


def promote_external_inference(cs_state, external, inf_state, verified, evidence):
    """Evidence-gated promotion (Dave, 7 Aug): an EXTERNALLY-started room that
    reads a bare 'on' may NAME its inferred activity ('watch_apple_tv' ->
    "Watching Apple TV") -- but ONLY when decide's inference is VERIFIED and a
    TRAFFIC witness corroborates real playback. That is evidence, not a guess:
    the 2 Aug reset stands for UN-backed inference (which never reaches the
    homeowner); this narrow gate is the witness doctrine raising the ceiling.

    Live proof (Bedroom, 7 Aug): state on/external, inference watch_apple_tv
    verified, evidence traffic @10.65, yet the line read "The TV is on" -- the
    box knew and threw it away. No witness / unverified / commanded / off ->
    None (stay the honest device fact). Pure; returns the activity key or None."""
    if (cs_state == "on" and external
            and isinstance(inf_state, str) and inf_state.startswith("watch_")
            and verified and evidence == "traffic"):
        return inf_state
    return None


def hold_promoted(mem, promoted_state, promoted_label, disp_on):
    """Anti-flap HOLD for the promoted activity (Dave, 7 Aug: it flapped
    "Watching Apple TV" <-> "The TV is on" as the traffic witness dipped and
    recovered). Once an activity is CONFIRMED it STAYS until the display goes off
    or a DIFFERENT activity is confirmed -- a brief witness blip never drops it
    back. mem['ext'] latches {state,label}. The INFO (a real title) still shows
    and clears on its own through the sentence's info path (Sonos-style); only
    the confirmed ACTIVITY is held here. Returns (state,label) to publish, or
    (None,None) to release to the honest device fact. Mutates only mem."""
    if promoted_state:
        mem["ext"] = {"state": promoted_state, "label": promoted_label}
        return promoted_state, promoted_label
    held = mem.get("ext")
    if disp_on and held:
        return held.get("state"), held.get("label")   # hold through the blip
    mem.pop("ext", None)                                # display off / never confirmed
    return None, None


def confirm_due(mem, state, verified, transitioned):
    """ONE journal event when confirmation ARRIVES (Dave, 13 Aug 2026, on
    Pro's Health page: the Master Log's verdict row said "off → Watch Apple
    TV · unconfirmed" while the live room row directly above it said
    "confirmed". Both were TRUE — the verdict event is written AT TRANSITION
    TIME, before the witness has testified; the display power / traffic
    witness confirms seconds later; and nothing ever journaled that arrival,
    so history understated forever while the live sensor moved on. This
    closes register 120's question too: confirmation DOES arrive for watch —
    later than the transition — and until now the journal could not say so.)

    Called every sweep, right after the verdict-journal block. mem['unconf']
    remembers the one state whose transition went into history unverified.
    Returns True exactly ONCE per transition — the first sweep the SAME
    state reads verified — and never for a verdict already verified when it
    was journaled (nothing to correct), never again on the 2-second
    republishes (the flag is spent), and never for a state the room has
    already left. Pure; mutates only mem."""
    if transitioned:
        # a fresh verdict was just journaled: remember it only if it went
        # into history unverified — that is the record a later confirmation
        # must complete. A verified transition leaves nothing pending.
        if verified:
            mem.pop("unconf", None)
        else:
            mem["unconf"] = state
        return False
    if mem.get("unconf") != state:
        mem.pop("unconf", None)     # the room moved on; nothing to confirm
        return False
    if verified:
        mem.pop("unconf", None)     # spent: once per transition, ever
        return True
    return False


def room_devices(rec, snapall):
    """The room's committed device map — ONE builder, one schema (audit
    2 Aug: A1 display-as-source role overwrite, A2 speakers[] dropped,
    A3 tvaudio missing). First role wins, assist.py-style: display >
    tvaudio > sources > audio+speakers. Art classes as off. Returns {}
    on failure; callers OMIT an empty map rather than publish it (A7)."""
    devs = {}
    try:
        sess_plats = ("androidtv_remote", "androidtv", "apple_tv", "cast")
        members = []
        # A4: every committed display maps (displays[] when present;
        # legacy single display otherwise)
        for de in (rec.get("displays")
                   or ([rec.get("display")] if rec.get("display") else [])):
            if de:
                members.append((de, "display"))
        if rec.get("tvaudio"):
            members.append((rec["tvaudio"], "audio"))
        for sx in (rec.get("sources") or []):
            e = sx.get("entity") if isinstance(sx, dict) else sx
            if e:
                members.append((e, "source"))
        for ax in (list(rec.get("audio") or [])
                   + list(rec.get("speakers") or [])):
            e = ax.get("entity") if isinstance(ax, dict) else ax
            if e:
                members.append((e, "audio"))
        for e, role in members:
            if e in devs:
                continue                        # first role wins (A1)
            st_, _wedged = effective_state(e, snapall)
            if st_ is None:
                st_ = "unknown"
            if role == "display":
                art = str(((snapall.get(e) or {}).get("attributes") or {})
                          .get("art_mode_status", "")).lower()
                if art == "on" and st_ in ("on", "playing", "paused",
                                           "idle"):
                    st_ = "off"                 # art classes as off
            integ = ((rec.get("meta") or {}).get(e) or {}) \
                .get("integration") or ""
            devs[e] = {"state": st_, "role": role,
                       "signal": ("session" if integ in sess_plats
                                  else "power")}
            if _wedged:
                # on by its power witness, session dark: say ON, claim
                # NOTHING about what is on screen.
                devs[e]["wedged"] = True
    except Exception:                                        # noqa: BLE001
        return {}
    return devs


def decide(area_slug, snap, src_acts, bcast, witmap, mem, art_check=None):
    """The verdict ladder as a PURE function -- everything it knows arrives in
    its arguments, everything it concludes leaves in its return value, and the
    only state it touches is the mem dict handed to it. This is the bench
    surface: every scenario the house has ever produced replays here offline.

    mem keys (mutated): held, darkn, offpend, last
    returns dict: state, active, active_key, verified, held_now, evidence,
                  wrate, disp_eid, disp, disp_src, on_tuner, confirmed_dark,
                  defer (True = publish nothing this sweep; off pending)
    """
    from .activities import _st as _ast
    from .activities import _art_on as _default_art
    art_check = art_check or _default_art
    _SRC_ALIVE = ("on", "playing", "paused", "idle")

    disp_eid = None
    for _a in (src_acts + ([bcast] if bcast else [])):
        if getattr(_a, "targets", None):
            disp_eid = _a.targets[0].entity_id
            break
    _drec = snap.get(disp_eid) or {}
    disp = _drec.get("state", "unavailable")
    disp_src = (_drec.get("attributes") or {}).get("source")
    # EVIDENCE MUST SETTLE (2 Aug, recorder 15:01-15:04: the panel's own
    # readbacks churned — art off/on within seconds, input cycling
    # TV/HDMI2/HDMI4, power blinking; every 5s poll told a different story
    # and the verdict changed 758 times in an afternoon). Display testimony
    # becomes true only when TWO consecutive sweeps agree; until then the
    # last settled truth stands. Same principle as the dark counter, applied
    # to all three display signals. Brand-agnostic: noise is noise.
    try:
        _art_now = bool(art_check(snap, disp_eid))
    except Exception:                                        # noqa: BLE001
        _art_now = False
    _raw = (disp, disp_src, _art_now)
    if mem.get("rawprev") == _raw or "settled" not in mem:
        mem["settled"] = _raw
    mem["rawprev"] = _raw
    disp, disp_src, _art_settled = mem["settled"]
    tuner = ((getattr(bcast, "route", None) or {}).get("select_source")
             if bcast else None)
    on_tuner = bool(disp_src and tuner and
                    str(disp_src).strip().lower() == str(tuner).strip().lower())
    # 2 Aug (recorder 08:42-08:47): with the app_list committed, the panel
    # reports BUILT-IN APPS as its source ("7plus", "Disney+"), oscillating
    # with "TV" every few seconds — the verdict flickered watch_tv <->
    # Confirming. An app on the display's OWN screen is the display being
    # its own source: the SAME commissioned activity as the tuner ("select
    # the TV's own input"). Brand-agnostic: input-shaped strings map to
    # routes as before; any other source, in a room whose installer
    # committed a display-as-source activity, is the panel's own content.
    on_self = on_tuner or bool(
        disp_src and tuner
        and not _INPUT_SHAPED.match(str(disp_src).strip()))
    # Live TV and the panel's platform are TWO DIFFERENT THINGS (Dave,
    # 2 Aug): every TV has a tuner input -- THAT is Live TV; the panel
    # running a built-in app is the app, by name. Tuner = the committed
    # TV input (a concrete ID off the record) or any input-shaped string.
    # Attrs-only fact: the ladder itself is untouched by this.
    self_content = None
    if on_self:
        self_content = ("live_tv" if on_tuner
                        else str(disp_src).strip())

    alive = [a for a in src_acts if _ast(snap, a.source_eid) in _SRC_ALIVE]
    # Dark = confirmed nobody-is-watching. off/standby and Art Mode count;
    # so does a display sitting 'unavailable' with NO source alive (room
    # powered off at the wall must not hold a verdict forever).
    _dark_now = (disp in ("off", "standby") or _art_settled
                 or (disp in ("unavailable", "unknown") and not alive))
    mem["darkn"] = mem.get("darkn", 0) + 1 if _dark_now else 0
    confirmed_dark = mem["darkn"] >= 2

    active_key, active, verified = None, None, True
    evidence, wrate = None, None
    # DISPLAY-LED, rung 1 included (2 Aug, recorder 14:54: a Shield session
    # verified watch while the panel rested on artwork; 758 verdict changes
    # in one afternoon of session flaps). A display dark THIS sweep vetoes
    # the verified rung too — held memory bridges transient art blips, so
    # a real watch never drops; a dark room just can't be claimed.
    # THE DISPLAY CHOOSES (2 Aug, second bench run: the verdict claimed the
    # Shield before its session even blipped, while the panel sat on the
    # Apple TV's input). When the settled display input positively names
    # committed source(s), only THEY may claim the room; on the panel's own
    # content, none may. An unreadable or unmapped input keeps the old
    # evidence order (AVR rooms, brands with no source readback).
    _named = [a for a in src_acts if route_matches(a, disp_src)]
    _eligible = [] if on_self else (_named or src_acts)
    if not _dark_now:
        for a in _eligible:                              # rung 1: verified
            try:
                _ck = a.summary(snap)
                if getattr(_ck, "ok", False):
                    active_key, active = a.key, a
                    # REGISTER 446: a verdict the activity itself reached on
                    # one signal is NOT verified — the third state.
                    if getattr(_ck, "unverified", False):
                        verified, evidence = False, "source_state"
                    break
            except Exception:
                continue
    if active_key is None and not _dark_now:             # rung 1.5: traffic
        for a in _eligible:
            w = witmap.get(a.source_eid)
            if not w:
                continue
            rate = 0.0
            for s_ in w.get("sensors", []):
                try:
                    rate += float(_ast(snap, s_))
                except (TypeError, ValueError):
                    pass
            if rate >= w.get("min", 0.25):
                active_key, active = a.key, a
                evidence, wrate = "traffic", round(rate, 3)
                break
    if active_key is None and not on_self and not _dark_now:  # rung 2
        def _awm(a):
            aw = getattr(a, "audio_witness", None) or {}
            ent, want = aw.get("entity"), aw.get("source")
            if not (ent and want):
                return False
            cur = (snap.get(ent) or {}).get("attributes", {}).get("source")
            return bool(cur) and str(cur).strip().lower() == str(want).strip().lower()
        # Display testimony OUTRANKS source liveliness: a panel actively on a
        # source's COMMITTED input names that source even when its integration
        # session plays dead (Companion/Tizen drop) -- the room is on that
        # input, full stop. Unique match required; published unverified with
        # evidence=display. AVR rooms (no per-source display_input) fall to
        # the receiver-input witness, then to sole-alive -- and a sole alive
        # source whose committed route CONTRADICTS the panel may not claim.
        route_all = [a for a in src_acts if route_matches(a, disp_src)]
        awm_alive = [a for a in alive if _awm(a)]
        pick, ev = None, None
        if len(route_all) == 1:
            pick = route_all[0]
            if pick not in alive:
                ev = "display"
        elif len(awm_alive) == 1:
            pick = awm_alive[0]
        elif len(alive) == 1:
            a0 = alive[0]
            r0 = getattr(a0, "route", None) or {}
            contradicted = bool(disp_src and (r0.get("display_input")
                                or r0.get("hdmi_code") or r0.get("c4_source"))
                                and not route_matches(a0, disp_src))
            if not contradicted:
                pick = a0
        if pick is not None:
            active_key, active, verified = pick.key, pick, False
            if ev:
                evidence = ev
    if active_key is None and bcast is not None:         # rung 3: broadcast
        _off_self = bool(disp_src and tuner and not on_self)
        if not _off_self and not confirmed_dark:
            try:
                if getattr(bcast.summary(snap), "ok", False):
                    active_key, active = "watch_tv", bcast
            except Exception:
                pass

    # vocabulary: strip area prefix from source keys; collisions keep raw
    def _clean(k):
        if not k or not k.startswith("watch_") or k == "watch_tv":
            return k
        toks = [t for t in k[6:].split("_") if t]
        at = [t for t in str(area_slug).split("_") if t]
        while at and len(toks) > len(at) and toks[:len(at)] == at:
            toks = toks[len(at):]
        return "watch_" + "_".join(toks) if toks else k
    cleaned = {a.key: _clean(a.key) for a in src_acts}
    vals = list(cleaned.values())
    for k, v in list(cleaned.items()):
        if vals.count(v) > 1:
            cleaned[k] = k
    state = cleaned.get(active_key, active_key) or "off"

    # verdict memory
    held = mem.get("held")
    held_now = False
    if active is not None and getattr(active, "source_eid", None):
        mem["held"] = (state, active_key)
    elif active is not None and on_self:
        mem["held"] = (state, active_key)
    elif held and not confirmed_dark and disp not in ("off", "standby"):
        state, active_key, held_now = held[0], held[1], True
    if confirmed_dark:
        mem.pop("held", None)
        state, active_key, active, held_now = "off", None, None, False

    # off must confirm across two sweeps unless darkness already did
    defer = False
    if state == "off" and not confirmed_dark and mem.get("last") not in (None, "off"):
        n = mem.get("offpend", 0) + 1
        mem["offpend"] = n
        if n < 2:
            defer = True
    if not defer:
        mem.pop("offpend", None)

    return {"state": state, "active": active, "active_key": active_key,
            "verified": verified, "held_now": held_now, "evidence": evidence,
            "wrate": wrate, "disp_eid": disp_eid, "disp": disp,
            "disp_src": disp_src, "on_tuner": on_self,
            "self_content": self_content,
            "confirmed_dark": confirmed_dark, "defer": defer}


def _is_site_area(area):
    """The whole-home area is the SITE, not a room.

    Dave, 4 Aug: "not sure why I have 2 Homes." The monitored publisher added
    in 1.0.341 swept every HA area, and HA carries a whole-home area named
    "Home" (area_id `services` on this box) where auto_home_weather places
    the weather entity. Publishing it as a room put a second "Home" in Pro's
    room list, beside the real whole-home summary.

    Register 440: the answer is the platform's own `dashboard_system` label
    on the area, never its name -- sitearea.py is the one mechanism.
    """
    from . import sitearea as _sa
    return _sa.is_site(area)


def _music_basis(d: dict) -> str:
    """The reading behind a music room's verdict, in the verdict's own terms.

    Pure: the verdict dict in, one plain sentence out. Four states, four
    different readings — never one phrase wearing all of them (register 244).
    """
    st = d.get("state")
    if st == "playing":
        return "the speaker itself reports playing"
    if st == "idle":
        return "the speaker itself reports idle — paused or stopped, not off"
    if d.get("auto_cleared"):
        # The TIMER cleared it, not the speaker. Saying "the speaker reports
        # off" here would be the same lie in a quieter voice.
        return ("idle past this room's clear time — the speaker did not "
                "say off, the timer did")
    return "no speaker in the room reports playing"


def _is_speaker(eid, snapall):
    """Does the PLATFORM call this media player a speaker? (register 454)

    The platform's own device_class decides — never an entity name, never a
    brand. Anything it does not call a speaker is read as AV, exactly as
    before, so a device ProOS cannot classify is never quietly re-read.
    """
    return (((snapall or {}).get(eid) or {}).get("attributes")
            or {}).get("device_class") == "speaker"


def monitored_state(aeids, snapall, pause_s=None, now=None):
    """A MONITORED room's status: membership WITHOUT commissioning.

    Dave, 2 Aug (register): "devices may be ADDED to rooms without being
    committed -- monitoring is membership, commissioning earns activities."
    Dave, 3 Aug: "committed is activities; anything assigned to the room is
    in the room."

    So a room reports the moment it has members. It reports on/off and its
    members' own states -- device truth -- and it NEVER claims an activity,
    because an activity is a commissioned thing (an Activity is a Scene:
    Dashboard doctrine 4). This is the `awareness_mode: monitor` shape,
    already sanctioned 2 Aug, applied to rooms that simply have not been
    committed yet.

    ONE VOCABULARY FOR A PAUSED SPEAKER (register 454, 14 Sep 2026). Dave,
    with nothing commissioned and every Sonos silent: "why does the bedroom
    report as on … paused for audio is off but only after the time period
    which is why we have the Auto clear when paused on each Sonos device."
    It was fixed — in musicstat, which serves COMMITTED rooms. This path
    carried a second, shorter vocabulary of its own (on/playing/paused light
    the room, idle does not, no clock), so one speaker got two verdicts
    depending on whether its room had been commissioned. On his box exactly
    one room in five showed it: a Sonos on Line-in parks at "paused" while
    the others park at "idle" — the same silence, two words from the
    integration. So the words and the clock are musicstat's, borrowed, not
    copied: for a SPEAKER only "playing" is sound, and the installer's
    per-speaker auto-clear window says when the silence becomes Off — the
    same clock the homeowner's card runs on, which is Pro's own promise
    ("the card AND the room's live status both read Off"). No label =
    Disabled = the room stays in use until it plays or powers off, also as
    Pro's screen says. A VIDEO member is untouched: a paused Apple TV is a
    room that is on.

    Pure: entity ids + a state snapshot (+ the installer's window and the
    clock) in, (state, assigned{}) out.

    pause_s -- {entity_id: auto-clear seconds}; absent = nothing clears
    now     -- epoch seconds for that window; absent = no clock, nothing clears
    """
    LIT = ("on", "playing", "paused")
    DEAD = (None, "", "unavailable", "unknown")
    asn = {}
    for eid in (aeids or []):
        if not isinstance(eid, str) or not eid.startswith("media_player."):
            continue
        s, _wedged = effective_state(eid, snapall)
        if s in DEAD:
            continue
        # A SPEAKER is read as the music room reads it — the platform's own
        # device_class is the word, never a name or a brand. Anything the
        # platform does not call a speaker keeps the AV reading it always
        # had; ProOS never decides a device is audio on its own.
        if _music is not None and _is_speaker(eid, snapall):
            s = _music._eff_state(snapall or {}, eid, pause_s, now)
            asn[eid] = {"state": s}
            # Sound, or a silence the installer's clock has not cleared yet:
            # the room is still in use. Once the window passes, _eff_state
            # has already presented it as off and the room clears with it.
            if s == "playing" or s in _music._IDLE:
                asn[eid]["lit"] = True
        else:
            asn[eid] = {"state": s}
            if s in LIT:
                asn[eid]["lit"] = True
        # a member that is OFF is still a member -- it is in the room.
        if _wedged:
            asn[eid]["wedged"] = True
    # 'idle' is session state, not power (the Shield/Apple TV lesson,
    # 2 Aug) -- it never lights a room on its own. For a speaker the same
    # is true of 'paused' and 'stopped', and the installer's window decides
    # when that silence is reported as Off (above).
    state = "on" if any(v.get("lit") for v in asn.values()) else "off"
    for v in asn.values():
        v.pop("lit", None)
    return state, asn


def clean_activity_name(state, cmds, area_id):
    """The generator's own name for an activity key: its script object id with
    the room's prefix removed (`proos_<area_id>_` — the area id is the one
    script slug, generator.room_slug / register 440). `cmds` =
    [(key, script_eid, label)]. Anything that is not one of this room's
    activity keys (off, on, playing…) passes through untouched; a script that
    does not carry the prefix keeps its key — never a guessed name."""
    if not state or not cmds or not area_id:
        return state
    from .generator import PROOS_PREFIX as _P
    pre = "%s_%s_" % (_P, area_id)
    for k, e, _ in cmds:
        if k == state and isinstance(e, str) and e.startswith("script."):
            oid = e.split(".", 1)[1]
            if oid.startswith(pre) and len(oid) > len(pre):
                return oid[len(pre):]
            return k
    return state


class ActivityPublisher:
    # The parser for the add-on's witness STRING retired 14 Sep 2026
    # (register 453): a binding is committed through Pro and lives in
    # netevidence's own store — one fact, one place.

    def __init__(self, client, project_mod, get_controller,
                 enabled=lambda: True, savant_host: str = "",
                 witnesses: dict | None = None):
        self.client = client
        self.project = project_mod
        self.get_controller = get_controller
        self.enabled = enabled
        self.savant_host = (savant_host or "").strip()
        self._witnesses = witnesses or {}
        self._last: dict = {}          # entity_id -> last published state
        self._lastattrs: dict = {}     # entity_id -> last MEANINGFUL attrs
        self._conv: dict = {}          # area_slug -> last convergence ts
        # Scripts the CONVERGER itself fired (eid -> epoch). Excluded from
        # the intent scan: the converger's own actions can never become
        # reasons for more actions (2 Aug live log: 48 converge lines — it
        # fought every native-remote press by treating its own fires as
        # fresh human intent). Intent means HUMAN intent.
        self._selffired: dict = {}
        self._roommem: dict = {}       # area_slug -> decide() memory
        self.converge = False   # reset default: observe only           # intent convergence (option-gated in server)
        self.healthcheck = None        # optional: healthmon hook(snapall), set by server
        self.gearcheck = None          # optional: healthmon.gear_pass(snapall) — every sweep (plan A1)
        self.device_reading = None     # optional: entity -> device watch item (plan A2), set by server
        self._health_at = float("-inf")  # monotonic stamp of the last health scan (register 649)
        # THE SAVANT FEED (register 629, 28 Sep 2026): a savantfeed.SavantFeed
        # the server attaches when the option is on. Every room verdict this
        # publisher settles is mirrored to it — one truth, two outputs; the
        # feed weighs nothing of its own. None = no Savant profile in the home.
        self.feed = None

    def _display_rows(self, eid, fired_at):
        """REGISTER 926 item 2: the display's own recorder rows from one second before a command fired until now —
        [(ts, state), ...], the first row being the state it was in at that moment. None when it can't be read."""
        if not eid or fired_at is None:
            return None
        from datetime import datetime, timezone
        from urllib.parse import quote
        start = datetime.fromtimestamp(float(fired_at) - 1, timezone.utc).isoformat()
        path = ("/api/history/period/%s?filter_entity_id=%s&minimal_response&no_attributes"
                % (quote(start), quote(eid, safe="._")))
        try:
            data = self.client._req("GET", path)
        except Exception:                                        # noqa: BLE001
            return None
        if not isinstance(data, list):
            return None
        rows = []
        for series in data:
            for row in (series or []):
                if isinstance(row, dict):
                    rows.append((row.get("last_changed") or row.get("last_updated"), row.get("state")))
        return rows

    @property
    def witnesses(self) -> dict:
        w = self._witnesses
        try:
            return w() if callable(w) else w
        except Exception:
            return {}

    # -- publishing ----------------------------------------------------------
    @staticmethod
    def _external_on(prev, new_state, area_id, snapall, now=None):
        """True when a room that was OFF came up on an activity with NO ProOS
        script having fired recently — external control: a native remote, or
        a source waking the display through CEC.

        Journaled plainly so Pro and Assist can hand over CAUSATION in one
        line (2 Aug: the Shield woke itself, CEC lit the TV, the verdict was
        RIGHT — and the diagnosis still went hunting for pairing faults.
        "Confirm reality first; if it matches, the question is what changed
        it" — this event IS that answer, pre-computed)."""
        if prev not in (None, "off", "", "unavailable", "idle"):
            return False
        if not new_state or new_state in ("off", "idle"):
            return False
        try:
            import time as _t
            from datetime import datetime
            now = now or _t.time()
            prefix = "script.proos_%s_" % (area_id or "")
            for eid, rec in (snapall or {}).items():
                if not (isinstance(eid, str) and eid.startswith(prefix)):
                    continue
                lt = ((rec or {}).get("attributes") or {}).get("last_triggered")
                if not lt:
                    continue
                try:
                    if isinstance(lt, (int, float)):
                        ago = float(now) - float(lt)
                    else:
                        dt = datetime.fromisoformat(
                            str(lt).replace("Z", "+00:00"))
                        ago = float(now) - dt.timestamp()
                    if 0 <= ago <= 120:
                        return False          # ProOS did this; not external
                except Exception:                                # noqa: BLE001
                    continue
            return True
        except Exception:                                        # noqa: BLE001
            return False                      # unknowable -> claim nothing

    @staticmethod
    def _media_enrich(source_eid, snapall):
        """Content the active source is reporting, for the verdict attrs.

        The room knew "Watch Apple TV" while the Apple TV itself was
        reporting app Channels / title "9News Saturday" (recorder, 1 Aug
        19:12) — the awareness existed and was thrown away. Additive and
        pure: app name, title, and content:'live_tv' when the app is a
        live-broadcast app (appart.LIVE_TV_APPS via the canonical table).
        Nothing here touches decide() — attrs only. Fail-open: no source,
        no attrs, unknown app -> {}."""
        try:
            att = ((snapall or {}).get(source_eid) or {}).get("attributes") or {}
            out = {}
            app = att.get("app_name") or ""
            appid = att.get("app_id") or ""
            title = att.get("media_title") or ""
            if title and _music is not None and _music.ad_tag(title):
                title = att.get("media_channel") or ""          # 1742: an advert's tag is never the title
            if app:
                out["media_app"] = app
            if title:
                out["media_title"] = title
            if app or appid:
                try:
                    from . import appart as _aa
                    c = _aa.canonical(app, appid)
                    if c:
                        out["media_app"] = c["name"]
                except Exception:                                # noqa: BLE001
                    pass
            # A PACKAGE ID is a machine name, never a display name (2 Aug:
            # the home summary read "com.google.android.tvlauncher in
            # Family Room" — the Shield's launcher reporting itself). If
            # the canonical table did not resolve it, a package-shaped
            # string is dropped rather than shown to a person.
            _pkg = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_-]+){2,}$", re.I)
            for _k in ("media_app", "media_title"):
                if _k in out and _pkg.match(str(out[_k]).strip()):
                    out.pop(_k, None)
            return out
        except Exception:                                        # noqa: BLE001
            return {}

    def _music_override(self, rec, snapall, area_idx, d):
        """Audio-or-video reporting for a tv-kind room (spec, 1 Aug 2026).

        The ladder is display-led, so a tv room whose display is OFF while a
        committed speaker plays on its own (AirPlay to the room's Sonos, say)
        reported Off with music audibly playing. Dave: "it needs to be audio
        or video". The signal is the speaker's own `playing` state — direct,
        brand-agnostic, concrete-entity evidence — NOT the TV/AVR input,
        which is brand-shaped (AirPlay/HEOS streams play regardless of the
        selected input on some brands; brand behaviour belongs in the
        integration, never here).

        Returns the music verdict to publish instead, or None. The gate is
        strict: only a SETTLED ladder off (not held, not an activity) with a
        speaker actually PLAYING (or PAUSED, register 1018) is overridden — the display owns the
        room whenever it is on; idle/stopped speakers never resurrect a room the ladder has called off. decide() itself is untouched.
        """
        if not d or d.get("state") != "off" or d.get("held_now"):
            return None
        if _music is None:
            return None
        # DAMPING (recorder, 1 Aug 12:30-13:03): the Frame's evidence wobbles
        # for a sweep or two mid-watch, and the room's speaker plays the TV
        # audio the whole time — so an undamped override flapped the verdict
        # watch_apple_tv <-> playing every blip, popping the music card in
        # and out on the dashboard. The override may only fire from a SETTLED
        # room: if the last PUBLISHED verdict was a watch/listen activity,
        # publish the ladder's off first and let the next sweep (~5s) confirm
        # the music. Real TV-off-with-music-continuing arrives one sweep
        # late; a two-second display blip no longer flips anything.
        prev = (self._last or {}).get(
            "sensor.proos_activity_%s" % (rec.get("area_id") or ""))
        if prev not in (None, "off", "idle", "playing", "unavailable", ""):
            return None
        # ── the user's OFF wins + phantom-proof evidence (Bedroom, 1 Aug
        # 13:17: room off, verdict off, then 'playing' two seconds later —
        # the Sonos Amp relays TV audio on its TV input and keeps reporting
        # 'playing' after the TV is off: the exact phantom the dashboard
        # already filters, never filtered here). Three gates, per Dave
        # ("rooms with tv and audio have to have the time out also"):
        #   1. INTENT WINDOW — for 180s after this room's TV-off script
        #      fires, playing residue is not consent; off stays off.
        #   2. ROLE FILTER — display, TV-audio endpoint and sources ARE the
        #      TV session, never standalone evidence (the same set room_off
        #      refuses to media_stop).
        #   3. PHANTOM FILTER — a speaker playing on its TV input
        #      (source == 'TV') is relaying a dead session, not making
        #      music; mirrors the dashboard's shipped phantom rule.
        # The per-speaker auto-clear labels apply inside this path too.
        aid = rec.get("area_id") or ""
        try:
            lt = ((snapall.get("script.proos_%s_tv_off" % aid) or {})
                  .get("attributes") or {}).get("last_triggered")
            if lt:
                from datetime import datetime, timezone
                dt = datetime.fromisoformat(str(lt).replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - dt).total_seconds() \
                        <= self._OFF_WINDOW_S:
                    return None
        except Exception:                                        # noqa: BLE001
            pass
        # THE DUAL-ROLE ENDPOINT SAYS WHICH JOB IT IS DOING (19 Aug 2026).
        # This used to exclude rec["tvaudio"] outright — "the TV-audio
        # endpoint IS the TV session, never standalone evidence". A rule
        # about a committed ROLE, and on Dave's own box it beat a reading:
        # the Family Room Sonos is that endpoint, and it sat playing Triple
        # M 80s (its own content id, its own channel name, no source)
        # fourteen hours after the TV went off — while the room published
        # off, stamped verified, and the house line said "All quiet".
        #
        # The role is no longer the test. The endpoint's OWN reading is:
        # it counts when it NAMES what it is playing. A relay of a dead TV
        # session names nothing — that is exactly what the 1 Aug Bedroom
        # phantom looked like — so that protection stands, alongside the
        # unchanged source=='TV' test and the 300s intent window.
        never = {rec.get("display")}
        for s in (rec.get("sources") or []):
            never.add(s.get("entity") if isinstance(s, dict) else s)
        tvaud = rec.get("tvaudio")
        spk = []
        for b in ("speakers", "audio"):
            for item in (rec.get(b) or []):
                e = item.get("entity") if isinstance(item, dict) else item
                if not isinstance(e, str) or not e or e in never or e in spk:
                    continue
                att = (snapall.get(e) or {}).get("attributes") or {}
                if att.get("source") == "TV":
                    continue                 # TV-input relay, not music
                if e == tvaud and not (att.get("media_content_id")
                                       or att.get("media_channel")
                                       or att.get("media_title")):
                    continue                 # relaying, not playing its own
                spk.append(e)
        if not spk:
            return None
        try:
            import time as _t
            md = _music.decide_music(dict(rec, kind="music", speakers=spk,
                                          audio=[]), snapall,
                                     area_idx.get if hasattr(area_idx, "get")
                                     else area_idx,
                                     pause_s=self._pause_cfg(), now=_t.time(), voice=self._voice_spk(),
                                     area_names=getattr(self, "_last_anames",
                                                        None))
        except Exception:                                        # noqa: BLE001
            return None
        if not md:
            return None
        if md.get("state") == "playing":
            return md
        # Paused music in a tv room HOLDS as Idle for the auto-clear window,
        # then falls to Off — the same clock as a music room (Dave, 1 Aug:
        # "the clear timeout can still be used, it will just work for when
        # the room is getting used playing audio"). Only a CONTINUING music
        # session may hold (prev playing/idle): entered any other way, idle
        # speakers are just resting hardware and the ladder's off stands, so
        # an off tv room can never drift into Idle on its own.
        if md.get("state") == "idle" and prev in ("playing", "idle"):
            return md
        # PAUSED HOLDS THE ROOM HOWEVER IT WAS FOUND (register 1018; Dave: "paused is not room off"). Read on his box,
        # 26 Oct: the Bedroom Sonos paused, the Bedroom TV off — Core published the Bedroom OFF because the room had
        # not been "playing" first, while the dashboard said Paused. A speaker the platform reports PAUSED (not idle,
        # not stopped — resting hardware stays excluded) that passed the filters above (not a source, not relaying the
        # TV input, not the TV-audio endpoint without its own content) and whose installer auto-clear has not run is
        # the room in use. The auto-clear timer still clears it on the installer's clock.
        if md.get("state") == "idle" and md.get("paused"):
            return md
        return None

    def _pause_cfg(self) -> dict:
        """{entity_id: auto-clear seconds} from proos_pause_* entity labels.

        The installer's per-speaker setting (written by Pro's device sheet)
        now drives the music room's LIVE STATUS on the same clock as the
        dashboard card (spec, 1 Aug 2026). Registry read is cached 60s — the
        sweep must never gain a per-room HA call — and fails open to {}:
        no registry, no clearing, never a blanked room.
        """
        import time as _t
        now = _t.time()
        cached = getattr(self, "_pausemap", None)
        if cached is not None and now - getattr(self, "_pausemap_t", 0) < 60:
            return cached
        out = {}
        try:
            table = _music.PAUSE_LABEL_SECONDS if _music is not None else {}
            for row in (self.client.entity_registry() or []):
                eid = row.get("entity_id")
                if not eid or not str(eid).startswith("media_player."):
                    continue
                for lbl in (row.get("labels") or []):
                    if lbl in table:
                        out[eid] = table[lbl]
                        break
        except Exception:                                        # noqa: BLE001
            out = cached or {}
        self._pausemap, self._pausemap_t = out, now
        return out

    def _voice_spk(self) -> set:
        """media_player ids that are a voice satellite's OWN speaker (register 1110).

        A media_player on the same device as an assist_satellite entity. Read from the
        entity registry, cached 60 s like _pause_cfg, fails open to the last answer (or
        none) -- never a guess that could hide a real speaker.
        """
        import time as _t
        now = _t.time()
        cached = getattr(self, "_voicemap", None)
        if cached is not None and now - getattr(self, "_voicemap_t", 0) < 60:
            return cached
        try:
            rows = self.client.entity_registry() or []
            sat_dev = {r.get("device_id") for r in rows
                       if str(r.get("entity_id") or "").startswith("assist_satellite.")
                       and r.get("device_id")}
            out = {r.get("entity_id") for r in rows
                   if str(r.get("entity_id") or "").startswith("media_player.")
                   and r.get("device_id") in sat_dev}
        except Exception:                                        # noqa: BLE001
            out = cached or set()
        self._voicemap, self._voicemap_t = out, now
        return out

    def _reconcile_published(self, snapall: dict) -> None:
        """Drop cache entries HA disagrees with, so they republish.

        Matrix #19: `_last` is in-memory and the verdict sensors are bare
        POSTed states — HA does not restore them across a restart — so after
        every HA restart the sensors were simply gone while this cache still
        said "off". Nothing republished until the room's activity actually
        changed, and the documented workaround was "restart ProOS Core after
        any HA restart". Every home, every restart, silently.

        The sweep already fetches EVERY state in one call, including these
        sensors, so the snapshot IS the reconciliation source: an entry HA is
        missing (restart) or holds differently ('unknown', manual edit) is
        dropped here, and _publish's ordinary publish-on-change re-POSTs it
        this same sweep. Zero extra HA traffic, no restart detection.
        An agreeing entry is untouched, so steady state publishes nothing —
        exactly as before.
        """
        for eid in list(self._last):
            ha = (snapall.get(eid) or {}).get("state")
            if ha != self._last[eid]:
                del self._last[eid]
                self._lastattrs.pop(eid, None)

    # Attributes that can move every 2-second sweep (witness evidence and its
    # rate). They ride along on every publish but must never CAUSE one: a
    # re-POST per room per sweep is a recorder row per room per sweep, forever.
    # Publish-on-change exists precisely to prevent that.
    _VOLATILE_ATTRS = frozenset({"evidence", "witness_rate"})

    def _refresh_display_names(self, snapall, area_names) -> None:
        """2a-COMPLETION (23 Aug 2026, register 258). Dave's rename test
        FAILED on his glass: a DEFERRED room never republishes — "the
        room's status freezes at whatever it last said" — and the room's
        NAME froze with it, so Health still read "Bedroom" while the home
        said "Bedroom 1". The name is DISPLAY, not a verdict: republish
        any room sensor whose name no longer matches the home, with the
        state and every other attribute VERBATIM — deferred rooms
        included. An empty name map refreshes nothing (blind is not
        broken), and a sensor whose room the home no longer has is the
        ghost sweep's case, not a rename."""
        if not area_names:
            return
        for eid, row in (snapall or {}).items():
            if not (isinstance(eid, str)
                    and eid.startswith("sensor.proos_activity_")):
                continue
            slug = eid[len("sensor.proos_activity_"):]
            live = area_names.get(slug)
            if not live:
                continue
            att = dict((row or {}).get("attributes") or {})
            if att.get("area") == live:
                continue
            att["area"] = live
            att["friendly_name"] = "ProOS Activity — %s" % live
            self._publish(eid, (row or {}).get("state") or "off", att)

    def _publish_lighting(self, area_name, area_slug, rec, snapall) -> None:
        """24 Aug 2026, register 280. A saved lighting room's verdict,
        measured from its ASSIGNED lights (the env map's membership law —
        Dave, 3 Aug: 'the devices ASSIGNED to the area'):

          any readable light on  -> 'on'
          all readable lights off-> 'off'
          nothing readable       -> publish NOTHING — a room ProOS cannot
                                    read says so (No reading); it never
                                    invents. Same for no lights assigned.

        AND IT SERVES THE WORDS (25 Aug 2026, register 281 — Dave on the
        installed build: "it says room is on in Jarrod's Room — this is
        misleading as it's just lights"). The state is machine-readable
        truth; the WORDS are the product's. Under the ONE SPEAKER law
        (3 Aug) Core serves them and every surface repeats them verbatim,
        so a lit bedroom's chip reads "Lights On", never a room-wide On
        (its sentence is silent since 327 — lights are not summary words):

          sentence  — the room row and the homeowner's line
          label     — the chip on Health and the room hub
          home_word — the whole-home line's clause ("Lights on in
                      Jarrod's Room"), which is why it is the bare
                      clause with no room name: the caller appends it.
        """
        lights = [e for e in (self._env_map().get(area_slug) or [])
                  if e.startswith("light.")]
        on = total = 0
        for eid in lights:
            st = ((snapall.get(eid) or {}).get("state") or "")
            if st in ("on", "off"):
                total += 1
                if st == "on":
                    on += 1
        if not total:
            return
        self._publish("sensor.proos_activity_%s" % area_slug,
                      "on" if on else "off",
                      {"area": area_name, "basis": "lighting",
                       "lights": total, "lights_on": on,
                       # LIGHTS ARE NOT WORDS, ANYWHERE (5 Sep 2026, register
                       # 327). Dave: "make sure lights are not included
                       # across the board default in summary." The room's
                       # sentence is silent (both pages honour null as
                       # deliberate silence; the area page keeps its
                       # environment line), the home clause/word are gone;
                       # the chip keeps "Lights On", the state stays 'on',
                       # and the FACT stays published — Assist and the
                       # counts read facts, not words.
                       "sentence": None,
                       "label": "Lights On" if on else "Off",
                       "home_word": None,
                       "home_clause": None,
                       "home_fact": (dict(_sent.lighting_fact(True, area_name),
                                          area_id=area_slug) if on else None)})

    def _publish(self, eid: str, state: str, attrs: dict) -> None:
        # Meaning lives in the state AND the meaningful attributes. A music
        # room playing track after track is 'playing' -> 'playing' forever;
        # skipping on state alone left the first song on the dashboard all
        # evening (found 1 Aug 2026 writing the #19 bench). So: publish when
        # the state OR the non-volatile attributes change.
        sig = {k: v for k, v in (attrs or {}).items()
               if k not in self._VOLATILE_ATTRS}
        if self._last.get(eid) == state and self._lastattrs.get(eid) == sig:
            return
        if self.feed is not None and eid.startswith("sensor.proos_activity_"):
            try:                        # the mirror never blocks the platform publish
                self.feed.publish(eid[len("sensor.proos_activity_"):], state)
            except Exception:                                    # noqa: BLE001
                pass
        try:
            if eid.startswith("sensor.proos_") and self._door_owns_states():
                # 1306: ProOS's own integration owns these as real entities — Core announces the reading
                self.client._req("POST", "/api/events/proos_state",
                                 {"entity_id": eid, "state": state, "attributes": attrs})
            else:
                self.client._req("POST", "/api/states/%s" % eid,
                                 {"state": state, "attributes": attrs})
            self._last[eid] = state
            self._lastattrs[eid] = sig
            print("  [ctlbridge] %s -> %s" % (eid, state), flush=True)
        except Exception as e:                                   # noqa: BLE001
            print("  [ctlbridge] publish %s failed: %s" % (eid, e), flush=True)

    _DOOR_STATES_BUILD = 8          # 1306: the first door build that owns sensor.proos_* as real entities
    _door_seen = (0.0, False)

    def _door_owns_states(self) -> bool:
        """Is the door build that owns ProOS's sensors the one RUNNING in the platform? Asked of the door itself, at
        most once a minute. Until it is (files installed, restart not yet done), Core writes the bare state as before."""
        at, yes = self._door_seen
        if time.time() - at < 60:
            return yes
        try:
            got = self.client._req("GET", "/api/proos/") or {}
            yes = int(str((got if isinstance(got, dict) else {}).get("proos_door") or 0)) >= self._DOOR_STATES_BUILD
        except Exception:                                        # noqa: BLE001
            yes = False
        if yes and not self._door_seen[1]:
            # the door has just started owning them: send every room's reading once (Core sends only on change), so
            # each bare state becomes a real entity now, not whenever that room next changes
            self._last.clear()
            self._lastattrs.clear()
        self._door_seen = (time.time(), yes)
        return yes

    def attach_feed(self, feed) -> int:
        """Hand the Savant feed to the publisher AND PRIME IT (register 633,
        28 Sep 2026). Dave's Pro page, the minute the feed was switched on:
        three rooms with the display half filled and the activity half blank
        — the feed only heard a verdict when it CHANGED, so every room that
        was already settled told Savant nothing until it moved. The feed's
        snapshot must equal the publisher's truth from the first second:
        every verdict already published is replayed into it here."""
        self.feed = feed
        n = 0
        if feed is None:
            return 0
        for eid, state in list(self._last.items()):
            if eid.startswith("sensor.proos_activity_"):
                try:
                    if feed.publish(eid[len("sensor.proos_activity_"):], state):
                        n += 1
                except Exception:                                # noqa: BLE001
                    pass
        return n

    def mirror_savant(self, zone: str, key: str, value: str) -> None:
        """SAVANT -> PROOS (register 630, 28 Sep 2026). A Blueprint state
        trigger told the feed what a Savant zone is doing (a remote press, a
        keypad scene). Mirrored VERBATIM as sensor.proos_savant_<zone_slug>:
        the state is the zone's service/state key, every key reported rides
        as an attribute. ProOS weighs nothing here — Savant's fact, Savant's
        words, labelled as Savant's — so awareness and Assist can see what
        the Savant remotes did without ProOS pretending to know why."""
        zone = str(zone or "").strip()
        key = str(key or "").strip()
        if not zone or not key:
            return
        eid = "sensor.proos_savant_%s" % _slug(zone)
        attrs = dict(self._lastattrs.get(eid) or {})
        attrs.update({"zone": zone, "source": "savant",
                      "friendly_name": "Savant — %s" % zone, key: value})
        if key.lower() in ("service", "state", "activity", "power"):
            state = str(value if value is not None else "")
        else:
            state = self._last.get(eid) or "unknown"
        self._publish(eid, state, attrs)
        if _jrnl is not None:
            try:
                _jrnl.emit(_slug(zone), "savant", {"zone": zone, key: value})
            except Exception:                                    # noqa: BLE001
                pass

    def _home_facts(self, snapall: dict) -> list:
        """Every room's served home FACT (register 318 — facts, not parsed
        sentences), in a stable order (by room sensor id), newest truth
        first: a fact published THIS sweep is read from the publish cache;
        a room that did not republish keeps the fact HA already holds. A
        sensor HA no longer has (a deleted room) contributes nothing. A
        room published by an older Core (a clause, no fact) rides along as
        its clause. (317's per-room lights table is gone — 321: the home
        line is AV only again, on Dave's word; a lighting room's own fact
        still rides its sensor and the composer leaves lights unspoken.)"""
        out = []
        eids = sorted(set(e for e in (snapall or {}) if str(e).startswith("sensor.proos_activity_"))
                      | set(e for e in self._lastattrs if str(e).startswith("sensor.proos_activity_")))
        for eid in eids:
            sig = self._lastattrs.get(eid)
            attrs = sig if sig is not None else ((snapall.get(eid) or {}).get("attributes") or {})
            f = attrs.get("home_fact")
            if isinstance(f, dict) and f.get("kind"):
                out.append(f)
                continue
            c = attrs.get("home_clause")
            if isinstance(c, str) and c.strip():
                out.append(c.strip())
        return out

    def _home_rooms(self, snapall: dict):
        """REGISTER 1545: every room's served home fact WITH the room's own sentence and name — what the written home
        line is made from — and every room's name. The same reading rule as _home_facts (this sweep's publish first)."""
        rooms, names = [], []
        eids = sorted(set(e for e in (snapall or {}) if str(e).startswith("sensor.proos_activity_"))
                      | set(e for e in self._lastattrs if str(e).startswith("sensor.proos_activity_")))
        for eid in eids:
            sig = self._lastattrs.get(eid)
            attrs = sig if sig is not None else ((snapall.get(eid) or {}).get("attributes") or {})
            nm = str(attrs.get("area") or "").strip()
            if nm:
                names.append(nm)
            f = attrs.get("home_fact")
            if isinstance(f, dict) and f.get("kind"):
                rooms.append({"fact": f, "sentence": attrs.get("sentence"), "room": nm})
        return rooms, names

    def _part_of_day(self):
        """'morning' · 'afternoon' · 'evening' · 'night' by the HOME's clock (the platform's time zone), or None if unread."""
        try:
            import datetime as _dtm
            from zoneinfo import ZoneInfo
            from . import speakermusic as _spm_tz
            tz = _spm_tz.home_time_zone(self.client)
            if not tz:
                return None
            h = _dtm.datetime.now(ZoneInfo(tz)).hour
            return "morning" if 5 <= h < 12 else "afternoon" if 12 <= h < 17 else "evening" if 17 <= h < 22 else "night"
        except Exception:                                        # noqa: BLE001
            return None

    @staticmethod
    def _ghost_sensors(snapall, valid):
        """`sensor.proos_activity_*` eids whose slug is NOT a live non-site
        area. `valid` is the set of current area slugs (committed rooms plus
        non-site registry areas). These are ghosts — a deleted room, or the
        site area that is not a room — that Core POSTed and never removed."""
        out = []
        for eid in list(snapall or {}):
            e = str(eid)
            if not e.startswith("sensor.proos_activity_"):
                continue
            if e[len("sensor.proos_activity_"):] not in valid:
                out.append(e)
        return out

    # -- room activity verdicts ---------------------------------------------
    def _mem(self, area_slug: str) -> dict:
        m = self._roommem.setdefault(area_slug, {})
        m["last"] = self._last.get("sensor.proos_activity_%s" % area_slug)
        return m

    @staticmethod
    def _area_index(proj: dict, area_names=None) -> dict:
        """entity_id -> room NAME, across every committed room.

        Only needed to answer one question: when a speaker is joined to a group,
        which room is the coordinator in. Built once per sweep rather than per
        room so a grouped house doesn't re-walk the project for every zone.
        """
        idx: dict = {}
        for key, r in (proj.get("areas") or {}).items():
            if not r:
                continue
            nm = ((area_names or {}).get(r.get("area_id") or key)
                  or r.get("name") or key)
            members = list(r.get("speakers") or []) + list(r.get("audio") or []) \
                + list(r.get("sources") or []) + [r.get("display")]
            for item in members:
                eid = item.get("entity") if isinstance(item, dict) else item
                if isinstance(eid, str) and eid:
                    idx.setdefault(eid, nm)
        return idx

    def _publish_music(self, area_name: str, area_slug: str,
                       rec: dict, snapall: dict, area_idx: dict) -> None:
        """Status for an audio-only room. Additive: never touches the ladder.

        Committed means committed -- a music zone that can be committed must be
        able to report. Same sensor, same attribute shape as an AV room, so Pro,
        the dashboard and Assist read one thing and never branch on room type.
        Fails closed: any error here leaves the room silent exactly as it is
        today, and can never disturb the AV rooms in the same sweep.
        """
        if _music is None:
            return
        try:
            import time as _t
            d = _music.decide_music(rec, snapall, area_idx.get,
                                    pause_s=self._pause_cfg(), now=_t.time(), voice=self._voice_spk(),
                                    area_names=getattr(self, "_last_anames",
                                                       None))
        except Exception as e:                                   # noqa: BLE001
            print("  [ctlbridge] music status %s failed: %s" % (area_slug, e),
                  flush=True)
            return
        if not d:
            return
        attrs = {"friendly_name": "ProOS Activity — %s" % area_name,
                 "activity_key": d["activity_key"],
                 "provisional": False,
                 "area": d["area"] or area_name,
                 "label": d["label"],
                 "verified": d["verified"],
                 # EVERY CLAIM CARRIES ITS BASIS (19 Aug 2026, register
                 # 231). "verified" is a word; verified_by is the reading
                 # behind it, in plain language, so nothing downstream —
                 # a screen, a report, Assist — can present a claim as
                 # more than what earned it.
                 #
                 # AND IT MUST MATCH THE VERDICT IT IS ATTACHED TO (register
                 # 244). Dave's own Master Log, screenshotted 19 Aug:
                 #
                 #     Study · Verdict · — → off · confirmed —
                 #     the speaker itself reports playing
                 #
                 # Off, and "reports playing", in one sentence. Register 231
                 # bolted one fixed phrase onto every music verdict whatever
                 # it said. My fault, shipped yesterday, and it is exactly
                 # the claim-beyond-the-reading this whole product exists to
                 # stop.
                 #
                 # OFF IS DELIBERATELY THE WEAKEST OF THE FOUR. A room reads
                 # off when its speakers say off, when they say nothing at
                 # all (unavailable/unknown are in the same bucket), and when
                 # the auto-clear timer has run. "No speaker in the room
                 # reports playing" is true in all three and claims none of
                 # them. Whether an unreadable room should be published as
                 # `off` AT ALL is a separate fault and Dave's ruling — this
                 # build does not pre-empt it.
                 "verified_by": _music_basis(d) if d["verified"] else None,
                 "held": d["held"],
                 "icon": d["icon"],
                 "source": d["source"],
                 "audio_entity": d["audio_entity"],
                 "external": False,
                 "kind": "music"}
        # ONE attribute contract per sensor (audit A6): the music path used
        # to publish a DIFFERENT schema — no devices{}, no external — so a
        # TV room exiting through _music_override flipped shape and the TV
        # Off pill vanished intermittently. Same builder, same schema.
        _mdevs = room_devices(rec, snapall)
        if _mdevs:
            attrs["devices"] = _mdevs
        try:
            attrs["sentence"] = _sent.area_sentence(
                d["state"], d["label"], False, _mdevs, snapall,
                attrs.get("area"), media_app=attrs.get("media_app"),
                content=attrs.get("content"))
            _el = _sent.env_line(
                self._env_map().get(rec.get("area_id") or area_slug, []),
                snapall)
            if _el:
                attrs["env_line"] = _el
            _hw = _sent.home_word(d["state"], d["label"], False, _mdevs,
                                  snapall, attrs.get("area"),
                                  media_app=attrs.get("media_app"),
                                  content=attrs.get("content"))
            if _hw:
                attrs["home_word"] = _hw
            _hf = _sent.home_fact(d["state"], d["label"], False, _mdevs,
                                  snapall, attrs.get("area"),
                                  media_app=attrs.get("media_app"),
                                  content=attrs.get("content"))
            if _hf:
                _hf["area_id"] = area_slug
                attrs["home_fact"] = _hf
                attrs["home_clause"] = _sent.render_fact(_hf)
        except Exception:                                    # noqa: BLE001
            pass
        for k in ("grouped_to", "coordinator", "media_title", "media_artist",
                  "media_album_name", "media_source", "members", "auto_cleared"):
            if d.get(k):
                attrs[k] = d[k]
        _prev = self._last.get("sensor.proos_activity_%s" % area_slug)
        self._publish("sensor.proos_activity_%s" % area_slug, d["state"], attrs)
        try:
            if _jrnl is not None and _prev != d["state"]:
                _jrnl.emit(area_slug, "verdict", {
                    "from": _prev, "to": d["state"],
                    # FOUND WHILE WIRING THE BASIS THROUGH (register 238):
                    # this row said verified=True UNCONDITIONALLY, while
                    # the sensor beside it published d["verified"], which
                    # is not always true. The history was claiming more
                    # than the reading. It now mirrors the sensor exactly.
                    "verified": attrs.get("verified"),
                    # THE HISTORY CARRIES THE BASIS TOO (register 238).
                    # The live sensor has said what earned "confirmed"
                    # since register 231; a row in the Master Log that
                    # says only "confirmed" is the same unbacked claim,
                    # just older. Same words, one source.
                    "verified_by": attrs.get("verified_by"),
                    "held": False, "kind": "music",
                    "grouped_to": d.get("grouped_to"),
                    "source": d.get("source"),
                    "media_title": d.get("media_title"),
                    "devices": {e: (v or {}).get("state")
                                for e, v in (_mdevs or {}).items()
                                if (v or {}).get("state")
                                in ("on", "playing", "paused")}})
        except Exception:                                        # noqa: BLE001
            pass

    def _publish_monitored(self, area_name, area_slug, aeids,
                           snapall) -> None:
        """Publish a room that has members but no commission.

        THE FAILURE THIS CLOSES (Dave, 4 Aug, after the factory reset):
        every room had devices added and none were committed, so NOT ONE
        sensor.proos_activity_* existed on the box. The Media page, the
        summaries and Assist all read that sensor, so five monitored rooms
        said nothing at all -- and the 3 Aug membership ruling, which is
        delivered through this sensor's assigned{} map, was unreachable for
        exactly the rooms it was written for.

        A monitored room speaks with the same voice as a committed one (one
        speaker) but claims nothing it has not earned: no activity, no
        devices{} (that map is the committed record's contract), and no
        "not commissioned" label -- nothing is ever labelled absent
        (Dave, 2 Aug: every room is a full citizen).
        """
        _state, _asn = monitored_state(aeids, snapall, self._pause_cfg(),
                                       time.time())
        if not _asn:
            return              # no members: nothing true to say, so silence
        attrs = {"friendly_name": "%s Activity" % area_name,
                 "area": area_name,
                 "label": ("On" if _state == "on" else "Off"),
                 # A MONITORED ROOM'S BASIS (register 238). This sensor has
                 # published verified=True since it was written, and never
                 # said what verified it. It IS a reading — monitored_state
                 # is built from the members' own reported states and skips
                 # any that did not answer — so the word is earned; it just
                 # had to be taken on trust. Now it says so.
                 "verified": True,
                 "verified_by": "read from the room's own devices",
                 "confirmed": True,
                 "commanded_key": None,
                 "external": False,
                 "assigned": _asn,
                 "icon": ("mdi:television-play" if _state == "on"
                          else "mdi:television-off")}
        # ONE SPEAKER (3 Aug): Core serves the words; the dashboards and Pro
        # repeat them verbatim rather than each computing their own.
        try:
            _sdevs = {e: {"role": "assigned", "state": (v or {}).get("state")}
                      for e, v in _asn.items()}
            _s = _sent.area_sentence(_state, attrs["label"], False, _sdevs,
                                     snapall, area_name)
            if _s:
                attrs["sentence"] = _s
            _hw = _sent.home_word(_state, attrs["label"], False, _sdevs,
                                  snapall, area_name)
            if _hw:
                attrs["home_word"] = _hw
            _hf = _sent.home_fact(_state, attrs["label"], False, _sdevs,
                                  snapall, area_name)
            if _hf:
                _hf["area_id"] = area_slug
                attrs["home_fact"] = _hf
                attrs["home_clause"] = _sent.render_fact(_hf)
            _el = _sent.env_line(self._env_map().get(area_slug, []), snapall)
            if _el:
                attrs["env_line"] = _el
            # register 585 (23 Sep 2026): a relay twin is silent here too —
            # the same reader the sentence uses (563), one mechanism.
            attrs["music_on"] = any(
                str((v or {}).get("state")) == "playing"
                and not _sent._relay_twin(e, _sdevs, snapall)
                for e, v in _sdevs.items())
        except Exception:                                        # noqa: BLE001
            pass
        self._publish("sensor.proos_activity_%s" % area_slug, _state, attrs)

    def _sweep_rooms(self, snapall: dict) -> None:
        proj = self.project.load() or {}
        # STAGE 2a (23 Aug 2026, register 256): the verdict engine speaks
        # the home's LIVE names — one registry read per sweep; the record's
        # stored copy speaks only when that read fails (blind is not broken).
        try:
            _anames = {a.get("area_id"): a.get("name")
                       for a in (self.client.area_registry() or [])}
        except Exception:                                        # noqa: BLE001
            _anames = {}
        self._last_anames = _anames      # the sweep's music helpers share it
        # 2a-completion: a frozen (deferred) room still gets its NAME
        # refreshed — display only, the verdict untouched (register 258).
        try:
            self._refresh_display_names(snapall, _anames)
        except Exception as e:                                   # noqa: BLE001
            print("  [ctlbridge] name refresh failed: %s" % e, flush=True)
        area_idx = self._area_index(proj, area_names=_anames)
        _seen_areas = set()
        for key, rec in (proj.get("areas") or {}).items():
            if not (rec and rec.get("committed")):
                continue
            # register 441: the record's key IS its area id; no name slug
            area_slug = rec.get("area_id") or key
            area_name = _anames.get(area_slug) or rec.get("name") or key
            _seen_areas.add(area_slug)
            # A committed MUSIC room is answered from its record, before the AV
            # path is consulted at all.
            #
            # Why the record and not "does it have activities": controller
            # _committed_cluster() only builds from the record when the record
            # has a DISPLAY, so every display-less room falls back to live
            # discover_av(). Discovery roles purely by integration and ignores
            # committed roles -- so a music zone containing an apple_tv-platform
            # speaker (a HomePod) has activities INVENTED for it, takes the AV
            # path, and a deferred verdict then exits without publishing. The
            # room's status freezes at whatever it last said. Measured on the
            # live Office, 31 Jul 2026: two Sonos/HomePod speakers both paused,
            # sensor stuck reporting 'playing', no publish line in the log,
            # while single-speaker Study and Ryan's Room updated correctly.
            #
            # The committed record is the source of truth; discovery is the
            # un-commissioned fallback. A committed room must never be driven
            # by discovery's guess about what it is.
            # LIGHTS-ONLY ROOMS ARE ROOMS (24 Aug 2026, register 280 —
            # Dave's ruling at his own press). A saved lighting room's
            # verdict is MEASURED from its assigned lights, the same
            # membership law the env map speaks. It publishes 'on'/'off'
            # or, when nothing is readable, NOTHING — never a guess.
            if (rec.get("kind") or "").lower() == "lighting":
                self._publish_lighting(area_name, area_slug, rec, snapall)
                continue
            if (rec.get("kind") or "").lower() == "music":
                self._publish_music(area_name, area_slug, rec, snapall,
                                    area_idx)
                continue
            try:
                ctrl = self.get_controller(area_name)
                acts = ctrl.activities
                if not acts:
                    # No AV activities and not a music room: a TV room with
                    # nothing added yet. decide_music() refuses anything that
                    # isn't kind='music', so this stays silent exactly as it
                    # did before.
                    self._publish_music(area_name, area_slug, rec, snapall,
                                        area_idx)
                    continue
                src_acts = [a for a in acts.values()
                            if a.key not in ("display_on", "tv_off", "watch_tv")
                            and getattr(a, "source_eid", None)]
                bcast = acts.get("watch_tv")
                d = decide(area_slug, snapall, src_acts, bcast,
                           self.witnesses, self._mem(area_slug))
                if d["defer"]:
                    continue
                # Audio-or-video: a settled OFF with a committed speaker
                # playing publishes the music status instead (see
                # _music_override). Display on -> ladder owns the room.
                if self._music_override(rec, snapall, area_idx, d):
                    self._publish_music(area_name, area_slug,
                                        dict(rec, kind="music"),
                                        snapall, area_idx)
                    continue
                active = d["active"]
                # ── THE PRODUCT RESET (2 Aug, ruled): the room's PUBLISHED
                # state is COMMANDED + POWER, never inference. "We are never
                # going to reliably say what the TV is doing and what mode
                # it is in... what we said the device was going to do when
                # we control it — then we can confirm if it switched."
                # decide()'s inference survives below as DIAGNOSTIC attrs
                # (Pro / journal); it no longer speaks to the homeowner.
                from .cmdstate import decide_cmd as _dc, confirm_miss as _confirm_miss
                _cmds = []
                try:
                    for _a in acts.values():
                        try:
                            _se = ctrl._script_entity_for(_a)
                        except Exception:                    # noqa: BLE001
                            _se = None
                        if _se:
                            _lbl = getattr(_a, "label", None) or                                 str(_a.key).replace("watch_", "Watch ")                                            .replace("_", " ").title()
                            _cmds.append((_a.key, _se, _lbl))
                except Exception:                            # noqa: BLE001
                    pass
                # 'idle' excluded (audit A10): for session-platform
                # displays it is a session state, and cmdstate's contract
                # says only real power signals reach this flag.
                _disp_on = (d["disp"] in ("on", "playing", "paused")
                            and not d["confirmed_dark"])
                cs = _dc(area_slug, snapall, _cmds, _disp_on,
                         self._mem(area_slug))
                # REGISTER 925: a commanded activity is VERIFIED only when the TV agrees on its input (where it reports
                # one); contradicted → the room reads on, unconfirmed, with what the TV reports.
                try:
                    from .cmdstate import input_verdict as _iv
                    _src_of = {getattr(_a, "key", None): getattr(_a, "source_eid", None) for _a in acts.values()}
                    _drow = dict(snapall.get(d.get("disp_eid")) or {}, entity_id=d.get("disp_eid"))
                    cs = _iv(cs, _src_of, rec.get("inputs") or {}, _drow)
                except Exception:                            # noqa: BLE001
                    pass
                # MONITOR MODE (Dave, 2 Aug: "add the standard monitor so I
                # can test what the system will be like with no activities
                # and just monitoring"): rooms publish ONLY on/off + device
                # truth. Commands still fire scripts (control works); the
                # state simply never claims an activity. Devices may be
                # added to rooms without being committed — monitoring is
                # membership, commissioning earns activities.
                # REGISTER 1078 (Dave, 30 Oct: the room's state is what its devices report; "if a device can not
                # confirm then it can only send"): what was SENT (cs, above) no longer decides what the room IS.
                # cmdstate.device_verdict names an activity only when the TV's input (and the AV switch's, where there
                # is one) and the box itself show it; otherwise the room is On / Off / Starting / Turning Off / No
                # Reading, with what was sent riding along as sent.
                _dv = None
                try:
                    from .cmdstate import device_verdict as _devv
                    _dv_acts = []
                    for _a in acts.values():
                        if _a.key in ("display_on", "tv_off"):
                            continue
                        _dv_acts.append((_a.key, getattr(_a, "label", None) or str(_a.key).replace("watch_", "Watch ")
                                         .replace("_", " ").title(), getattr(_a, "source_eid", None)))
                    _dv = _devv(cs, _dv_acts, rec, snapall, d.get("disp_eid"), _disp_on, self._mem(area_slug))
                    cs = {"state": _dv["state"], "label": _dv["label"], "confirmed": _dv["confirmed"],
                          "commanded_key": _dv["commanded_key"], "external": False,
                          "missed": cs.get("missed") or _dv.get("missed")}
                except Exception as _e:                      # noqa: BLE001
                    print("  [ctlbridge] %s device verdict failed: %s" % (area_slug, _e), flush=True)
                if getattr(self, "awareness", "activities") == "monitor":
                    cs = {"state": ("on" if _disp_on else "off"),
                          "label": ("On" if _disp_on else "Off"),
                          "confirmed": True, "commanded_key": None,
                          "external": False}
                # THE PUBLISHED NAME IS THE SCRIPT'S NAME (plan item 8; Dave,
                # 29 Sep: "needs to be just watch_tv … not all this other
                # shit"; register 22: join by identity, never by key text).
                # The generator already names each activity once — its script
                # object id after the room prefix (watch_apple_tv, watch_shield,
                # watch_tv, tv_off). The verdict now speaks that name; the
                # internal key stays in `activity_key` for every reader that
                # joins on it. ONE derivation: the generator's own.
                _internal_key = cs.get("state")   # 1078: the activity the devices show, by its internal key
                cs["state"] = clean_activity_name(cs.get("state"), _cmds, area_slug)
                # device truth for the summary lines: every committed AV
                # device, its own reported state, labelled by capability
                # device truth: ONE builder, one schema (audit 2 Aug —
                # A1 role overwrite, A2 speakers dropped, A3 tvaudio
                # missing). Empty map is OMITTED, never published (A7).
                _devs = room_devices(rec, snapall)
                _prov = any(getattr(a, "provisional", False)
                            for a in src_acts) or bool(
                            getattr(bcast, "provisional", False))
                attrs = {"friendly_name": "ProOS Activity — %s" % area_name,
                         "activity_key": _internal_key,    # 1078: what the room IS (internal key), never what was sent
                         "provisional": _prov,
                         "area": area_name,
                         "label": cs["label"],
                         "verified": cs["confirmed"],
                         # THE BASIS, NOT JUST THE WORD (register 231).
                         # This is Dave's 2 Aug ruling working exactly as
                         # ruled — COMMANDED plus POWER — and saying so is
                         # what stops a screen reading it as "we watched
                         # the source come up on the input", which nothing
                         # here did.
                         # 1078: the basis is the devices' own readings ("the TV reports power on HDMI 1, and the
                         # Apple TV reports playing") — never "commanded".
                         "verified_by": ((_dv or {}).get("basis") if cs["confirmed"] else None),
                         "held": False,
                         "external": cs["external"],
                         "inference": {"state": d["state"],
                                       "verified": d["verified"],
                                       "held": d["held_now"]},
                         "icon": ("mdi:television-play"
                                  if cs["state"] != "off"
                                  else "mdi:television-off")}
                if (_dv or {}).get("unconfirmed"):                  # 1078 (was register 925's contradicted note)
                    attrs["unconfirmed"] = _dv["unconfirmed"]
                    if _dv.get("commanded_key"):
                        attrs["asked"] = _dv["commanded_key"]
                if (_dv or {}).get("starting"):
                    attrs["starting"] = True
                # PLAN A2 (3 Oct 2026; L-6/L-16, T1e/T2g on Dave's box). The room
                # said "Off — verified: commanded, and the display confirms power"
                # while the Bedroom TV sat behind a dead switch: the Samsung
                # integration keeps its LAST reading when it loses the TV, so the
                # display "confirmed" nothing. A display device watch reads as
                # having NO NETWORK PATH (its switch is down) cannot confirm its
                # power — the room publishes its reading, unverified, and says why.
                _dr = None
                try:
                    if self.device_reading is not None and d.get("disp_eid"):
                        _dr = self.device_reading(d.get("disp_eid"))
                except Exception:                                # noqa: BLE001
                    _dr = None
                if _dr:
                    _dport = _dr.get("port") or {}
                    if (_dr.get("verdict") == "no_path" or _dr.get("signal") == "cut"
                            or _dport.get("gear_online") is False):
                        attrs["verified"] = False
                        attrs["verified_by"] = None
                        attrs["unconfirmed"] = (
                            "%s has no network path%s — its last reading is shown, not confirmed"
                            % (_dr.get("name") or "the display",
                               (" (%s is offline)" % _dport.get("gear")) if _dport.get("gear") else ""))
                if _devs:
                    attrs["devices"] = _devs   # empty map OMITTED (A7)
                # THE MISS RIDES THE VERDICT (register 513, plan item 3): what
                # was asked, when, and which display never answered — a fact
                # Health reads off this sensor. Journaled once per fire.
                _miss = cs.get("missed")
                # REGISTER 926 item 2: the miss stands only when the display's own recorder history shows it never
                # reported power from the fire onwards (cmdstate.confirm_miss; asked once per fire).
                if _miss:
                    _miss = _confirm_miss(_miss, self._mem(area_slug),
                                          lambda _f, _e=d.get("disp_eid"): self._display_rows(_e, _f))
                if _miss:
                    attrs["missed_activity"] = dict(_miss, display=d.get("disp_eid"))
                    _mm = self._mem(area_slug)
                    if _mm.get("missed_logged") != _miss["fired_at"]:
                        _mm["missed_logged"] = _miss["fired_at"]
                        print("  [ctlbridge] %s: asked for %s, the display never came on"
                              % (area_slug, _miss["label"]), flush=True)
                        try:
                            if _jrnl is not None:
                                _jrnl.emit(area_slug, "activity_missed",
                                           {"activity": _miss["key"], "label": _miss["label"],
                                            "fired_at": _miss["fired_at"],
                                            "display": d.get("disp_eid")})
                        except Exception:                        # noqa: BLE001
                            pass
                # the commanded state REPLACES the inferred one everywhere
                # below (publish + journal): reuse d["state"] as the carrier.
                _inf_state = d["state"]          # inference verdict, for diags
                d["state"] = cs["state"]
                # EVIDENCE-GATED PROMOTION + ANTI-FLAP HOLD (Dave, 7 Aug): an
                # externally-started room NAMES its activity when the inference
                # is verified AND a traffic witness corroborates real playback,
                # and HOLDS it through witness blips until the display goes off
                # or a DIFFERENT activity is confirmed — no flapping back to
                # "The TV is on". A real title still shows/clears via the
                # sentence's own info path (Sonos-style).
                _mem_r = self._mem(area_slug)
                if False:  # 1078: promote/hold retired — the devices name the activity now (device_verdict)
                    _prom = promote_external_inference(
                        cs["state"], cs.get("external"), _inf_state,
                        d.get("verified"), d.get("evidence"))
                    _plbl = None
                    if _prom and active is not None:
                        _plbl = (getattr(active, "label", None)
                                 or _prom.replace("watch_", "Watch ")
                                          .replace("_", " ").title())
                    elif _prom and active is None:
                        _prom = None        # no label source -> don't promote
                    _hs, _hl = hold_promoted(_mem_r, _prom, _plbl, _disp_on)
                    if _hs:
                        d["state"] = _hs
                        cs["state"] = _hs
                        cs["label"] = _hl or cs["label"]
                        attrs["activity_key"] = _hs
                        attrs["label"] = _hl or attrs["label"]
                        attrs["verified"] = True   # witness-corroborated evidence
                        # A FRESH witness and a HELD one are not the same
                        # claim (register 231). The hold is Dave's 7 Aug
                        # anti-flap ruling and it is legitimate — the
                        # display has not gone off since it was confirmed —
                        # but it is NOT a reading taken this sweep, and the
                        # record now says which of the two it is.
                        attrs["verified_by"] = (
                            "an independent traffic witness" if _prom else
                            "held — the display has stayed on since it was "
                            "confirmed, though the witness is quiet now")
                else:
                    _mem_r.pop("ext", None)     # commanded / off -> drop the latch
                if (_dv or {}).get("source") and cs["confirmed"]:
                    # 1078: media info rides with the box the DEVICES show (device_verdict's source), never the
                    # command or the inference.
                    attrs["source"] = _dv["source"]
                    try:
                        attrs.update(self._media_enrich(_dv["source"], snapall))
                    except Exception:                            # noqa: BLE001
                        pass
                elif False:
                    attrs["source"] = active.source_eid
                    # Content-aware verdict (2 Aug): what the source is
                    # actually SHOWING rides the sensor — app, title, and
                    # live_tv when the app is broadcast television.
                    try:
                        attrs.update(self._media_enrich(active.source_eid,
                                                        snapall))
                    except Exception:                            # noqa: BLE001
                        pass
                if (active is not None and active.key == cs["state"]):
                    # audio witness rides ONLY when the inference agrees with the activity the devices show (1078;
                    # was: the commanded source — audit item 11).
                    aw = getattr(active, "audio_witness", None) or {}
                    attrs["audio_entity"] = aw.get("entity") or d["disp_eid"]
                # The panel as its own source: tuner reads Live TV, a
                # built-in app reads as the app (two different things --
                # Dave, 2 Aug). Names come from the panel itself; no app
                # table, no brand strings.
                if (active is None and d["state"] != "off"
                        and cs["state"] == "watch_tv"
                        and d.get("self_content")):
                    # only a COMMANDED Watch TV carries tuner/app content
                    if d["self_content"] == "live_tv":
                        attrs["content"] = "live_tv"
                    else:
                        attrs["media_app"] = d["self_content"]
                # ONE speaker (5 Aug): Core serves the words, computed HERE —
                # AFTER _media_enrich and the self-content block have set
                # media_app/content, and AFTER the commanded state (cs) has
                # replaced the inferred one. Computed earlier (the pre-5-Aug
                # position) they were fed media_app=None/content=None and the
                # inference verdict, so a built-in app / Live TV never named
                # itself on the home line and an externally-lit room could be
                # spoken as a guess ("Watching X"). Engine is proven by
                # sentence_bench; this ordering is pinned by word_order_bench.
                try:
                    _aeids = self._env_map().get(
                        rec.get("area_id") or key, [])
                    _sdevs = dict(_devs or {})
                    for _ae in _aeids:
                        if _ae.startswith("media_player.") \
                                and _ae not in _sdevs:
                            _sdevs[_ae] = {"role": "assigned",
                                           "state": (snapall.get(_ae) or {})
                                           .get("state")}
                    attrs["sentence"] = _sent.area_sentence(
                        cs["state"], cs["label"], _prov, _sdevs, snapall,
                        attrs.get("area"), media_app=attrs.get("media_app"),
                        content=attrs.get("content"))
                    # register 585 (23 Sep 2026): music_on told the truth
                    # the sentence had stopped telling — the Family Room's
                    # engine twin claiming a station while the speaker
                    # carried the television still counted as music. The
                    # same reader the sentence uses (563) decides here.
                    attrs["music_on"] = any(
                        (v or {}).get("role") != "source"
                        and str((v or {}).get("state")) == "playing"
                        and not _sent._relay_twin(e, _sdevs, snapall)
                        for e, v in _sdevs.items())
                    # assigned-but-uncommitted media, published separately
                    # (committed is activities; ASSIGNED is in the room —
                    # confirmed doctrine; devices{} contract unchanged)
                    _asn = {e: {"state": v.get("state")}
                            for e, v in _sdevs.items()
                            if v.get("role") == "assigned"
                            and v.get("state") not in (None, "unavailable",
                                                       "unknown")}
                    if _asn:
                        attrs["assigned"] = _asn
                    _el = _sent.env_line(
                        self._env_map().get(rec.get("area_id") or key, []),
                        snapall)
                    if _el:
                        attrs["env_line"] = _el
                    _hw = _sent.home_word(
                        cs["state"], cs["label"], _prov, _sdevs, snapall,
                        attrs.get("area"), media_app=attrs.get("media_app"),
                        content=attrs.get("content"))
                    if _hw:
                        attrs["home_word"] = _hw
                    _hf = _sent.home_fact(
                        cs["state"], cs["label"], _prov, _sdevs, snapall,
                        attrs.get("area"), media_app=attrs.get("media_app"),
                        content=attrs.get("content"))
                    if _hf:
                        _hf["area_id"] = area_slug
                        attrs["home_fact"] = _hf
                        attrs["home_clause"] = _sent.render_fact(_hf)
                except Exception:                            # noqa: BLE001
                    pass
                attrs["prov_detail"] = {a.key: bool(getattr(a, "provisional", False))
                                        for a in src_acts}
                if d["evidence"]:
                    attrs["evidence"] = d["evidence"]
                    attrs["witness_rate"] = d["wrate"]
                _prev = self._last.get("sensor.proos_activity_%s" % area_slug)
                self._publish("sensor.proos_activity_%s" % area_slug,
                              d["state"], attrs)
                if self.feed is not None:       # the display line rides the same sweep
                    try:
                        # 1080: Savant's display flag is the SAME reading the room's state used (Art Mode and a
                        # display Core does not count as on are off; no reading is retracted, never left stale)
                        self.feed.publish_display(area_slug, ("on" if _disp_on else
                                                              ("unavailable" if cs.get("state") == "unknown" else "off")))
                    except Exception:                            # noqa: BLE001
                        pass
                # additive: journal the verdict CHANGE with its evidence —
                # write-only; a journal failure can never touch the sweep
                try:
                    if _jrnl is not None and _prev != d["state"]:
                        # Dave, 3 Aug: the timeline must carry ALL the
                        # info we have — the lit devices with their states
                        # ride every verdict change, plus external.
                        _lit = {e: (v or {}).get("state")
                                for e, v in (_devs or {}).items()
                                if (v or {}).get("state")
                                in ("on", "playing", "paused")}
                        _jrnl.emit(area_slug, "verdict", {
                            "from": _prev, "to": d["state"],
                            "verified": attrs.get("verified"),
                            "verified_by": attrs.get("verified_by"),
                            "held": d["held_now"],
                            "evidence": d.get("evidence"),
                            "display": d.get("disp"),
                            "display_input": d.get("disp_src"),
                            "source": attrs.get("source"),
                            "external": attrs.get("external"),
                            "devices": _lit,
                            "provisional": _prov, "label": cs["label"],
                            "inference": _inf_state})
                except Exception:                            # noqa: BLE001
                    pass
                # CONFIRMATION ARRIVES AS ITS OWN EVENT (register 124; Dave,
                # 13 Aug: history said "unconfirmed" forever while the live
                # row said "confirmed" — both true, one screen). The verdict
                # above is written at transition time, before confirmation
                # has been earned; when it arrives, ONE follow-up event
                # records it — confirm_due guards once-per-transition, and
                # never fires for verdicts verified at transition. Same
                # append-only journal, same never-raises rule.
                try:
                    if (_jrnl is not None
                            and confirm_due(_mem_r, d["state"],
                                            bool(attrs.get("verified")),
                                            _prev != d["state"])):
                        _jrnl.emit(area_slug, "confirmed", {
                            "activity": d["state"], "label": cs["label"],
                            # what earned it: the display's power readback
                            # (cmdstate), else the promoted witness evidence
                            "witness": ("power" if cs["confirmed"]
                                        else (d.get("evidence")
                                              or "witness")),
                            "evidence": d.get("evidence")})
                except Exception:                            # noqa: BLE001
                    pass
                # Causation, pre-computed (2 Aug): an off room coming up on
                # an activity NOBODY fired is external control — a native
                # remote, or a source waking the display through CEC. One
                # plain journal line so the installer reads WHAT HAPPENED
                # instead of hunting; the timeline and Assist both carry it.
                try:
                    if (_jrnl is not None and _prev != d["state"]
                            and self._external_on(_prev, d["state"],
                                                  area_slug, snapall)):
                        _jrnl.emit(area_slug, "external_control", {
                            "to": d["state"],
                            "note": "no ProOS activity fired — powered on "
                                    "externally (native remote, or a source "
                                    "waking the display through CEC)"})
                except Exception:                            # noqa: BLE001
                    pass
                try:
                    if self.converge and d["disp"] not in ("off", "standby",
                                                           "unavailable", ""):
                        # dark = PHYSICAL darkness only — d["state"] now
                        # carries the COMMANDED state (a commanded-off room
                        # may be lit); audit item 2, 2 Aug.
                        _dknow = (self._mem(area_slug).get("darkn", 0) >= 1
                                  or d["confirmed_dark"]
                                  or not _disp_on)
                        self._maybe_converge(area_slug, ctrl, src_acts, bcast,
                                             snapall, active, d["verified"],
                                             d["disp_src"], d["on_tuner"],
                                             dark=_dknow)
                except Exception as e:                       # noqa: BLE001
                    print("  [ctlbridge] converge check failed: %s" % e, flush=True)
            except Exception as e:                               # noqa: BLE001
                print("  [ctlbridge] %s sweep failed: %s" % (area_name, e), flush=True)

        # MONITORED ROOMS -- membership is enough to report.
        # Driven by the LIVE registry, never the project record: a room that
        # was never committed HAS no record, so iterating the project could
        # never reach it (that is why the box had zero activity sensors).
        # A committed room is already published above and is skipped here --
        # one room, one publisher, never two answers.
        try:
            _envm = self._env_map()
            for _a in (self.client.area_registry() or []):
                _aid = _a.get("area_id")
                if not _aid or _aid in _seen_areas:
                    continue
                if _is_site_area(_a):
                    continue        # the site is not a room (Dave: "2 Homes")
                self._publish_monitored(_a.get("name") or _aid, _aid,
                                        _envm.get(_aid) or [], snapall)
        except Exception as e:                                   # noqa: BLE001
            print("  [ctlbridge] monitored sweep failed: %s" % e, flush=True)

        # GHOST SWEEP (Stage 6, 5 Aug): Core POSTs bare activity sensor states
        # and never removed them, so a deleted room — or the site area, which is
        # not a room (its monitored publish is skipped above) — left
        # sensor.proos_activity_<slug> in HA forever, still visible to Assist and
        # any control overlay (stale_activity_sensors, registered-not-built).
        # Delete any activity sensor whose slug is not a current non-site area.
        # Only ever prune with a REAL registry in hand: a live room always
        # carries its immutable area_id there, so a transient failure this sweep
        # can never delete a real room's sensor.
        try:
            _areas = self.client.area_registry() or []
            if _areas:
                _valid = set(_seen_areas)
                for _a in _areas:
                    _aid = _a.get("area_id")
                    if _aid and not _is_site_area(_a):
                        _valid.add(_aid)
                for _eid in self._ghost_sensors(snapall, _valid):
                    try:
                        if self._door_owns_states():
                            # 1306: a real entity ProOS's own integration owns — it leaves the register (ProOS's own
                            # sensor for a room that no longer exists; nothing of the house is removed)
                            from .ha_ws import ws_command
                            from .live_ha import registry_written
                            registry_written()
                            ws_command(self.client.base_url, self.client._token,
                                       "config/entity_registry/remove", entity_id=_eid)
                        else:
                            self.client._req("DELETE", "/api/states/%s" % _eid)
                        self._last.pop(_eid, None)
                        self._lastattrs.pop(_eid, None)
                        if self.feed is not None:
                            try:
                                self.feed.forget(_eid[len("sensor.proos_activity_"):])
                            except Exception:                    # noqa: BLE001
                                pass
                        print("  [ctlbridge] removed ghost sensor %s"
                              % _eid, flush=True)
                    except Exception as _e:                      # noqa: BLE001
                        print("  [ctlbridge] ghost removal %s failed: %s"
                              % (_eid, _e), flush=True)
        except Exception as e:                                   # noqa: BLE001
            print("  [ctlbridge] ghost sweep failed: %s" % e, flush=True)

    @staticmethod
    def _norm(x) -> str:
        import re as _re
        return _re.sub(r"[^a-z0-9]+", "", str(x or "").lower())

    def _route_matches(self, a, disp_src) -> bool:
        return route_matches(a, disp_src)

    # The intent window: for this long after a ProOS activity script fires,
    # that script IS the room's intent, and the converger pulls the room back
    # to it — CEC coexistence (Dave's standing rule, 1 Aug 2026): CEC ships on
    # and every reset turns it back on, so ProOS doesn't fight it — it is
    # state-based, sees the yank within a sweep, and re-asserts the committed
    # state. Beyond the window, reality wins: a human's later hands-on choice
    # is respected. ProOS converges to its OWN commands, never against people.
    _INTENT_WINDOW_S = 180
    # OFF IS OFF (Dave, 2 Aug): the panel argued with tv_off at +157s
    # (recorder 08:45:10 — art dropped by itself after an off-from-an-app)
    # and the 180s edge plus sweep granularity let it stand. The OFF intent
    # holds for five minutes: within it ProOS re-asserts off; beyond it a
    # wake is respected as a real choice. Watch intents keep 180s.
    _OFF_WINDOW_S = 300

    @staticmethod
    def _intent_window_for(script_eid, watch=180, off=300):
        return off if str(script_eid or "").endswith("_tv_off") else watch

    def _intent_script(self, ctrl, src_acts, bcast, snap):
        """(activity, script_eid, seconds_ago) of the most recently fired
        ProOS activity for this room within the intent window, tv_off
        included; (None, None, None) when no recent intent exists."""
        from datetime import datetime, timezone
        cands = list(src_acts or [])
        if bcast is not None:
            cands.append(bcast)
        off = (getattr(ctrl, "activities", None) or {}).get("tv_off")
        if off is not None:
            cands.append(off)
        best = (None, None, None)
        for a in cands:
            try:
                eid = ctrl._script_entity_for(a)
            except Exception:
                eid = None
            if not eid:
                continue
            lt = ((snap.get(eid) or {}).get("attributes") or {}) \
                .get("last_triggered")
            if not lt:
                continue
            try:
                dt = datetime.fromisoformat(str(lt).replace("Z", "+00:00"))
                ago = (datetime.now(timezone.utc) - dt).total_seconds()
            except Exception:
                continue
            win = self._intent_window_for(eid, self._INTENT_WINDOW_S,
                                          self._OFF_WINDOW_S)
            sf = self._selffired.get(eid)
            if sf is not None and abs(dt.timestamp() - sf) <= 25:
                continue               # our own fire, not a human's
            if 0 <= ago <= win and \
                    (best[2] is None or ago < best[2]):
                best = (a, eid, ago)
        return best

    def _maybe_converge(self, area_slug, ctrl, src_acts, bcast, snap,
                        active, verified, disp_src, on_tuner,
                        dark=False) -> None:
        import time as _t
        now = _t.time()
        for _e, _ts in list(self._selffired.items()):
            if now - _ts > 3600:
                self._selffired.pop(_e, None)
        if now - self._conv.get(area_slug, 0) < 120:
            return                      # one attempt per episode

        # ── Intent window first: the fired script beats every other signal,
        # including a VERIFIED verdict for a different source — verified means
        # the evidence is real (the AVR truly sat on Blu-ray when CEC yanked
        # it, recorder 1 Aug 09:01:57), not that it is what the user asked
        # for. tv_off is an intent too: a room popping back on inside the
        # window is pulled back off (the Bedroom case).
        intent, intent_eid, _ago = self._intent_script(ctrl, src_acts, bcast,
                                                       snap)
        if intent is not None:
            wanted = getattr(intent, "key", None)
            got = getattr(active, "key", None) if active is not None else \
                ("tv_off" if wanted == "tv_off" else None)
            if wanted == "tv_off":
                # OFF is satisfied only when nothing is on — a broadcast
                # (panel-as-source) verdict has active None but the room is
                # NOT off, so on_self must fail this too (the 08:45
                # self-resurrection slipped through this exact check).
                satisfied = active is None and not on_tuner
                # NEW INTENT BEATS STALE INTENT (Dave, 2 Aug): a VERIFIED
                # source inside the off window is a person starting the
                # room from a device remote — "no different from using the
                # native remote". Respected, never fought; causation is
                # already journaled by external_on. Only an unverified
                # claim or the panel waking ITSELF gets pulled back off.
                if active is not None and verified:
                    return
            else:
                satisfied = (got == wanted and verified)
            if satisfied:
                return
            if dark and wanted != "tv_off":
                # A DARK ROOM IS NEVER WOKEN (Dave, 2 Aug): the human's
                # off — remote, button, wall switch — is reality. We have
                # control; we are not in control.
                return
            if ((snap.get(intent_eid) or {}).get("state") or "") == "on":
                return                  # still running: hands off
            self._conv[area_slug] = now
            print("  [ctlbridge] intent-converge %s -> %s (room drifted from "
                  "fired intent inside %ds window, re-running %s)"
                  % (area_slug, wanted, self._INTENT_WINDOW_S, intent_eid),
                  flush=True)
            try:
                if _jrnl is not None:
                    _jrnl.emit(area_slug, "intent_converge",
                               {"intent": wanted, "was": got,
                                "script": intent_eid})
            except Exception:                                # noqa: BLE001
                pass
            try:
                self._selffired[intent_eid] = _t.time()
                ctrl.client.call_service("script", "turn_on", intent_eid)
            except Exception as e:                           # noqa: BLE001
                print("  [ctlbridge] converge %s failed: %s"
                      % (area_slug, e), flush=True)
            return

        # ── No recent intent: the original evidence-based path.
        # A fully verified activity means the room is DONE -- nothing to finish.
        if dark:
            return                      # never wakes anything, ever
        if active is not None and verified:
            return
        if on_tuner:
            return                      # display says tuner; broadcast needs no help
        # Resolve the INTENDED activity from evidence:
        target = None
        matches = [a for a in src_acts if self._route_matches(a, disp_src)]
        if len(matches) == 1:
            target = matches[0]
        elif not disp_src and len(src_acts) == 1:
            target = src_acts[0]        # unambiguous single-source room
        if target is None:
            return
        try:
            if getattr(target.summary(snap), "ok", False):
                return                  # already satisfied
        except Exception:
            pass
        script_eid = None
        try:
            script_eid = ctrl._script_entity_for(target)
        except Exception:
            script_eid = None
        if not script_eid:
            return
        # Is someone already driving? (a recent run of this script = hands off)
        try:
            srec = snap.get(script_eid) or {}
            lt = (srec.get("attributes") or {}).get("last_triggered")
            if lt:
                from datetime import datetime, timezone
                dt = datetime.fromisoformat(str(lt).replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - dt).total_seconds() < 120:
                    return
        except Exception:
            pass
        self._conv[area_slug] = now
        print("  [ctlbridge] intent-converge %s -> %s (external control detected, "
              "running %s)" % (area_slug, target.key, script_eid), flush=True)
        try:
            self._selffired[script_eid] = _t.time()
            ctrl.client.call_service("script", "turn_on", script_eid)
        except Exception as e:                                   # noqa: BLE001
            print("  [ctlbridge] converge %s failed: %s" % (area_slug, e), flush=True)

    # -- overlay host liveness ----------------------------------------------
    def _sweep_host(self) -> None:
        # REGISTER 448: the host's liveness is READ from the platform — the
        # router / UniFi device_tracker the platform holds for that address
        # (home / not_home) — not TCP-probed from Core on a port list. With
        # no tracker for the address there is nothing true to say: nothing
        # is published, and the log says so once.
        if not self.savant_host:
            return
        alive = self._host_witness(self.savant_host)
        if alive is None:
            if not getattr(self, "_host_said", False):
                self._host_said = True
                print("  [ctlbridge] no platform witness (router tracker) for the "
                      "Savant host at %s — its liveness is not published"
                      % self.savant_host, flush=True)
            return
        self._host_said = False
        self._publish("binary_sensor.proos_savant_host",
                      "on" if alive else "off",
                      {"friendly_name": "Savant Host",
                       "ip": self.savant_host,
                       "device_class": "connectivity",
                       "witness": "router tracker",
                       "icon": "mdi:server-network"})

    def _host_witness(self, ip):
        """The platform's router tracker for this address: True/False, or
        None when the platform holds none (or it has not testified)."""
        tmpl = ("{% set ns = namespace(s=none) %}"
                "{% for t in states.device_tracker %}"
                "{% if t.attributes.get('source_type') == 'router' and "
                "t.attributes.get('ip') == " + json.dumps(str(ip)) + " %}"
                "{% set ns.s = t.state %}{% endif %}{% endfor %}"
                "{{ ns.s if ns.s is not none else '' }}")
        try:
            st = (self.client.render_template(tmpl) or "").strip().lower()
        except Exception:                                        # noqa: BLE001
            return None
        if st in ("home", "on"):
            return True
        if st in ("not_home", "off"):
            return False
        return None

    # -- lifecycle -----------------------------------------------------------
    def _env_map(self):
        """area_id -> [light./climate./weather. entity ids] from the LIVE
        registries (Dave, 3 Aug: the summary is a report of the devices
        ASSIGNED to the area — the same membership Assist knows). Cached
        5 min; a registry hiccup keeps the last good map (fail open)."""
        import time as _t
        now = _t.time()
        if (getattr(self, "_envm", None) is not None
                and getattr(self, "_envm_ts", 0) + 300 > now):
            return self._envm
        try:
            devs = {d.get("id"): d.get("area_id")
                    for d in (self.client.device_registry() or [])}
            m = {}
            for e in (self.client.entity_registry() or []):
                eid = e.get("entity_id") or ""
                if eid.split(".")[0] not in ("light", "climate", "weather",
                                             "media_player"):
                    continue
                aid = area_of(e, devs)
                if aid:
                    m.setdefault(aid, []).append(eid)
                elif eid.startswith("weather."):
                    # Weather is whole-home by nature: an UNASSIGNED weather
                    # entity defaults to the Home area (Dave, 3 Aug: weather
                    # vanished from the Home page — the integration ships
                    # with no area). Explicit assignment always wins.
                    m.setdefault("__home__", []).append(eid)
            try:
                from . import sitearea as _sa
                _ha = _sa.find(self.client.area_registry() or [])   # by label (reg 440)
                if _ha and m.get("__home__"):
                    m.setdefault(_ha.get("area_id"), []).extend(
                        m.pop("__home__"))
                else:
                    m.pop("__home__", None)
            except Exception:                                    # noqa: BLE001
                m.pop("__home__", None)
            self._envm = m
            self._envm_ts = now
            # STANDARD placement (Dave, 3 Aug): unassigned weather is
            # ASSIGNED to Home for real — a registry write, once,
            # journaled, movable in Pro. No HA visit, ever again.
            try:
                if getattr(self, "auto_home_weather", True):
                    from proos import envassign as _ea
                    devs2 = {d.get("id"): d.get("area_id")
                             for d in (self.client.device_registry() or [])}
                    cand = _ea.unassigned_weather(
                        self.client.entity_registry(), devs2)
                    if cand:
                        _hme = _sa.find(self.client.area_registry() or [])
                        done = getattr(self, "_wx_homed", set())
                        for _we in cand:
                            if not _hme or _we in done:
                                continue
                            try:
                                from proos import roomplace as _rp   # register 817: the platform's road
                                _rp.place(self.client, _we, _hme.get("area_id"))
                                done.add(_we)
                                if _jrnl is not None:
                                    _jrnl.emit("site", "env_assign", {
                                        "entity": _we,
                                        "area_id": _hme.get("area_id"),
                                        "area": _hme.get("name") or "",
                                        "note": "weather station placed in "
                                                "the site area (standard)"})
                            except Exception:            # noqa: BLE001
                                pass
                        self._wx_homed = done
            except Exception:                            # noqa: BLE001
                pass
        except Exception:                                        # noqa: BLE001
            if getattr(self, "_envm", None) is None:
                self._envm = {}
        return self._envm

    def sweep(self) -> None:
        if not self.enabled():
            return
        # ONE /api/states fetch per sweep, shared by every room, the converger
        # and anything else that needs a reading — per-room full fetches had
        # stretched the "5-second" sweep to ~30-60s on a large home.
        # A FAILED READ IS BLIND, NOT EMPTY (plan item 2, G-44; register 148's
        # law). This used to turn any failure into `raw = []` and judge every
        # room against nothing — two failures in a row (any platform restart)
        # flipped and republished the whole house. Now: nothing is judged,
        # nothing is published, and Core says it is blind and why.
        try:
            raw = _all_states(self.client)
        except Exception as e:                                   # noqa: BLE001
            _vitals.blind("sweep", "the state read failed: %s" % str(e)[:120])
            return
        if not raw:
            _vitals.blind("sweep", "the platform answered with no states at all")
            return
        snapall = {r.get("entity_id"): {"state": r.get("state", "unavailable"),
                                        "attributes": r.get("attributes") or {},
                                        "last_changed": r.get("last_changed")}
                   for r in raw if r.get("entity_id")}
        # Learn each device's published source_list off the SAME snapshot the
        # verdict ladder is about to use -- no extra HA calls. It has to be
        # continuous: the attribute is present on only some updates, so anything
        # request-driven simply misses it (measured across the whole house,
        # 30 Jul 2026).
        try:
            from . import appctl as _appctl_mod
            _n = _appctl_mod.observe_snapshot(snapall)
            if _n:
                print("  [appctl] learned source_list for %d device(s)" % _n, flush=True)
        except Exception as _e:                                  # noqa: BLE001
            print("  [appctl] learn failed: %s" % _e, flush=True)
        # #19: reconcile the publish cache against the same snapshot the rooms
        # are about to be judged from — an HA restart wiped the sensors, and
        # without this they stayed gone until the room's activity changed.
        self._reconcile_published(snapall)
        self._sweep_rooms(snapall)
        _vitals.stamp("sweep")
        # HOME summary (Dave, 3 Aug): the Home AREA is a room too — its
        # assigned devices (weather, thermostat, lights) speak on the Home
        # page. Published as its own sensor; panels read env_line verbatim.
        # THE HOME LINE IS ONE SENTENCE (5 Sep 2026, register 316): Core
        # joins the rooms' served clauses into a single summary sentence,
        # published here as home_sentence, so both panels print the SAME
        # words instead of each stringing the clauses together with dots.
        # The clauses come from this sweep's publishes first (the cache is
        # the newest truth), then from what HA already holds.
        try:
            _hel = ""
            from . import sitearea as _sa2
            _home = _sa2.find(self.client.area_registry() or [])   # by label (reg 440)
            if _home:
                _hel = _sent.env_line(
                    self._env_map().get(_home.get("area_id"), []), snapall)
            _hf_all = self._home_facts(snapall)
            _hsegs = _sent.home_segments(_hf_all)
            _hs = "".join(x["t"] for x in _hsegs) if _hsegs else None
            # REGISTER 1545 (Dave 28 Nov 17:13: "yes go with 2 with 1 as the words underneath and lights not included"):
            # the words underneath (what is on, in each room's own words) and, over them, the AI's checked line. The
            # AI is asked in the background — this sweep never waits; a later sweep carries its words.
            _hsum_rule, _hsum_ai = None, None
            try:
                _hrooms, _hnames = self._home_rooms(snapall)
                _hsum_rule = _hsum.rule_words(_hrooms)
                _hsum_ai = _hsum.written(_hrooms, part=self._part_of_day(), all_rooms=_hnames)
            except Exception:                                    # noqa: BLE001
                pass
            self._publish("sensor.proos_home_summary",
                          "ok" if (_hel or _hs) else "empty",
                          {"friendly_name": "ProOS Home Summary",   # 1307: its name (was read as "Proos Home Summary")
                           "area": (_home or {}).get("name") or "",
                           "area_id": (_home or {}).get("area_id"),
                           "env_line": _hel,
                           "home_sentence": _hs,
                           "home_summary": _hsum_rule,              # 1545: the words underneath
                           "home_summary_written": _hsum_ai,        # 1545: the AI's checked line, when there is one
                           # 321: the same sentence in tappable pieces
                           "home_segments": _hsegs})
        except Exception:                                        # noqa: BLE001
            pass
        # host probe: 3 ports x 3s timeouts can eat 9s -- probe every 6th sweep
        self._hostn = getattr(self, "_hostn", 0) + 1
        if self._hostn >= 6:
            self._hostn = 0
            self._sweep_host()
        # additive: health scan on the SAME snapshot — zero extra traffic; a
        # scan failure can never touch the sweep. ON THE WALL CLOCK (plan item
        # 5, register 649): it used to run every 30th sweep, so a slow house
        # (sweeps of 10 s+) waited five minutes or more for its health checks.
        try:
            if self.gearcheck is not None:
                self.gearcheck(snapall)
        except Exception as e:                                   # noqa: BLE001
            print("  [ctlbridge] gear pass failed: %s" % e, flush=True)
        try:
            if self.healthcheck is not None:
                _hnow = time.monotonic()
                if _hnow - self._health_at >= HEALTH_SCAN_EVERY_S:
                    self._health_at = _hnow
                    self.healthcheck(snapall)
        except Exception as e:                                   # noqa: BLE001
            print("  [ctlbridge] health scan failed: %s" % e, flush=True)

    def loop(self):
        time.sleep(30)                 # let controllers/discovery settle
        while True:
            try:
                self.sweep()
            except Exception as e:                               # noqa: BLE001
                print("  [ctlbridge] sweep error: %s" % e, flush=True)
            time.sleep(_INTERVAL)

    def start(self):
        t = threading.Thread(target=self.loop, daemon=True, name="proos-ctlbridge")
        t.start()
        print("  ctlbridge · publishing room activity verdicts every %ds%s"
              % (_INTERVAL, (" + Savant host %s" % self.savant_host)
                 if self.savant_host else ""), flush=True)
        return t
