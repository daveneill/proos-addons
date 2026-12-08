"""
ProOS Core — the room as built, and how each part is known, in ONE reading. Register 1751 (step 1 of 1750).

Dave, 8 Dec 2026: "Assist needs to know how a room is connected its audio and video endpoints and understand how it works
so if its asked to fix that the Apple TV or similar didnt turn on it can diagnose and get it working and the media cards
need to know this also so they know what card should be showing". And: "assist always needs to be based on confirm DONT
assume"; "if an installer adds a TV integration that is maybe all IR commands it needs to know that none of those types of
commands can be confirmed from the integration as that is only control not state"; and the product "will be different for
every shipped unit so an independant fix will never work".

WHAT THIS IS: what a technician carries in his head about a job. For one room — from its OWN saved record (proos/project),
its OWN activities (proos/model) and the live states — each part in the order the signal runs (display, switch, sources,
sound): what it is connected to; HOW IT IS KNOWN; what it reads now; what the activity in force needs of it and whether
that holds, in the activity's own words; what can be done to it. Then the two things a card needs: what is showing, and
where the sound is.

HOW A PART IS KNOWN (a rule, not a judgement):
  reports         it has a state of its own that the platform reads
  last sent only  its state is only what was last sent to it (the platform's own "assumed" mark, or the installer's
                  mark on the room: nofeedback) — a claim, never a reading
  command only    it is a thing that can only be commanded (a remote, a button, a script) — there is no state to read
  not answering   the platform has it but it is not answering
  not found       the platform no longer has it
A part that is not "reports" is NEVER given as right (ok is None), whatever its activity step says.

WHAT THIS IS NOT: it decides nothing and mends nothing. Which part to try, in what order, and what to ask are Assist's.
Nothing here names a brand, a room or an input — it is worked out, so it holds for a room it has never met.
"""
from __future__ import annotations

_COMMAND_ONLY = ("remote", "button", "input_button", "script", "scene")
_WHY = {"command only": "it can only be commanded — it reports nothing back",
        "last sent only": "its state is only what was last sent — it reports nothing back",
        "not answering": "it is not answering",
        "not found": "the platform no longer has it"}
# the platform's own feature marks for a player (its supported_features bits) -> what can be done, in plain words
_CAN = ((128, "on"), (256, "off"), (2048, "choose input"), (1 | 16384 | 4096, "play / pause"), (4 | 1024, "volume"), (8, "mute"))
_RESTING = ("off", "", None)


def _eid(x):
    return x.get("entity") if isinstance(x, dict) else x


def _norm(s):
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def _attrs(snap, e):
    return ((snap or {}).get(e) or {}).get("attributes") or {}


def _name(snap, e, names):
    return _attrs(snap, e).get("friendly_name") or (names or {}).get(e) or e


def known(rec, snap, e) -> str:
    s = (snap or {}).get(e)
    if s is None:
        return "not found"
    if s.get("state") in ("unavailable", "unknown", None):
        return "not answering"
    if str(e).split(".", 1)[0] in _COMMAND_ONLY:
        return "command only"
    if (s.get("attributes") or {}).get("assumed_state") is True or e in ((rec or {}).get("nofeedback") or []):
        return "last sent only"
    return "reports"


def _title(a):
    # an input's name is never a title: a display on its third input "plays" nothing called by that input's name
    t = a.get("media_title")
    if not t:
        return None
    if _norm(t) in {_norm(a.get("source")), _norm(a.get("input_source"))} - {""}:
        return None
    return t


def _reads(snap, e) -> dict:
    s, a = (snap or {}).get(e) or {}, _attrs(snap, e)
    out = {"state": s.get("state")}
    for key, val in (("input", a.get("source")), ("app", a.get("app_name")), ("title", _title(a)),
                     ("artist", a.get("media_artist")), ("channel", a.get("media_channel"))):
        if val:
            out[key] = val
    if isinstance(a.get("volume_level"), (int, float)):
        out["volume"] = int(round(a["volume_level"] * 100))
    if isinstance(a.get("is_volume_muted"), bool):
        out["muted"] = a["is_volume_muted"]
    return out


def _can(snap, e) -> list:
    if str(e).split(".", 1)[0] in _COMMAND_ONLY:
        return ["send a command"]
    f = _attrs(snap, e).get("supported_features")
    if not isinstance(f, int):
        return []
    return [word for bit, word in _CAN if f & bit]


def chain(rec, snap, activities=None, reading=None, names=None) -> dict:
    rec, snap, reading = rec or {}, snap or {}, reading or {}
    display = rec.get("display")
    sw = rec.get("avswitch") if isinstance(rec.get("avswitch"), dict) else {}
    switch = sw.get("entity")
    sw_in = sw.get("inputs") if isinstance(sw.get("inputs"), dict) else {}
    inputs = rec.get("inputs") if isinstance(rec.get("inputs"), dict) else {}
    sources = [e for e in (_eid(x) for x in (rec.get("sources") or [])) if e]
    tvaudio = rec.get("tvaudio")
    sound = []
    for e in [tvaudio] + [_eid(x) for x in (rec.get("audio") or [])] + [_eid(x) for x in (rec.get("speakers") or [])]:
        if e and e not in sound:
            sound.append(e)
    if not (display or sources or sound):
        return {"error": "no saved room"}

    key = reading.get("activity_key")
    act = (activities or {}).get(key) if key else None
    in_force = None if key in _RESTING else key
    targets = {}
    for t in (getattr(act, "targets", None) or []):
        targets.setdefault(getattr(t, "entity_id", None), t)

    order = []
    if display:
        order.append(("display", display))
    if switch and switch != display:
        order.append(("switch", switch))
    for e in sources:
        if e not in (display, switch):
            order.append(("source", e))
    for e in sound:
        if e not in (display, switch) and e not in sources:
            order.append(("sound", e))

    links = []
    for part, e in order:
        k = known(rec, snap, e)
        link = {"part": part, "entity_id": e, "name": _name(snap, e, names), "known": k, "ok": None, "can": _can(snap, e)}
        if part == "source":
            link["on"] = ({"of": "display", "input": inputs[e]} if inputs.get(e)
                          else {"of": "switch", "input": sw_in[e]} if sw_in.get(e) else None)
        elif part == "sound":
            link["on"] = {"of": "display"} if (e == tvaudio and display) else None
        if k == "reports":
            link["is"] = _reads(snap, e)
        elif k == "last sent only":
            link["last_sent"] = (snap.get(e) or {}).get("state")
        t = targets.get(e)
        if t is not None:
            link["should"] = getattr(t, "desired", None)
        if k != "reports":
            link["why"] = _WHY[k]                      # never given as right: it cannot be read
        elif t is not None:
            try:
                ck = t.validate(snap)
                link["ok"], link["why"] = bool(ck.ok), ck.detail
                if getattr(ck, "unverified", False):
                    link["one_signal"] = True          # right on one signal only (register 446)
            except Exception:                          # noqa: BLE001
                link["why"] = "its step could not be read"
        links.append(link)

    showing = None
    if in_force:
        src = reading.get("source") or getattr(act, "source_eid", None) or reading.get("audio_entity") \
            or (display if display in sources else None) or (sound[0] if (sound and not display) else None)
        if src:
            a = _attrs(snap, src)
            k = known(rec, snap, src)
            showing = {"entity_id": src, "name": _name(snap, src, names), "known": k,
                       "state": (snap.get(src) or {}).get("state"),
                       "app": (reading.get("media_app") if reading.get("source") == src else None) or a.get("app_name") or None,
                       "title": _title(a) if k == "reports" else None,
                       "artist": (a.get("media_artist") or None) if k == "reports" else None}

    se = sound[0] if sound else (reading.get("audio_entity") or display)
    snd = None
    if se:
        r = _reads(snap, se) if known(rec, snap, se) == "reports" else {}
        snd = {"entity_id": se, "name": _name(snap, se, names), "known": known(rec, snap, se),
               "volume": r.get("volume"), "muted": r.get("muted")}

    return {"kind": rec.get("kind"), "committed": bool(rec.get("committed")),
            "now": {"activity": in_force, "label": reading.get("label") if in_force else None},
            "links": links, "showing": showing, "sound": snd}
