"""The room as built, and how each part is known, is ONE reading — run: python3 tests/the_room_as_built_is_one_reading_bench.py

Register 1751 (step 1 of 1750). Dave, 8 Dec 2026: "Assist needs to know how a room is connected its audio and video
endpoints and understand how it works … and the media cards need to know this also so they know what card should be
showing"; "assist always needs to be based on confirm DONT assume so it needs to know the diffenece between something it
can confirm and what it cant"; "if an installer adds a TV integration that is maybe all IR commands it needs to know that
none of those types of commands can be confirmed from the integration as that is only control not state"; and: the product
"will be different for every shipped unit so an independant fix will never work".

roomchain.chain() is what a technician carries in his head about a job, worked out from the room's OWN saved record, its
OWN activities and the live states: each part in order (display, switch, sources, sound), what it is connected to, HOW it
is known (it reports / its state is only what was last sent / it can only be commanded / it is not answering), what it
reads now, what the activity in force needs of it and whether that holds — and what is showing, and where the sound is.
It decides nothing and mends nothing.

DRIVEN on eight differently built rooms — none of them Dave's. A part that cannot be read is NEVER given as right.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import roomchain as RC                    # noqa: E402
from proos.model import Activity, Target, Check      # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


def st(state, **attrs):
    return {"state": state, "attributes": attrs}


def tgt(name, eid, desired, fn):
    return Target(name=name, entity_id=eid, desired=desired, drive=lambda s: [], validate=fn)


def act(key, label, targets, source=None):
    return Activity(key=key, room="R", label=label, targets=targets, summary=lambda s: Check(True, ""), source_eid=source)


def part(c, eid):
    return next((x for x in c["links"] if x["entity_id"] == eid), None)


ON = lambda e: (lambda s: Check((s.get(e) or {}).get("state") not in ("off", "standby", "unavailable", None), "it is " + str((s.get(e) or {}).get("state"))))   # noqa: E731

# ── A. a TV, a streamer on the TV's second input, a sound bar fed by the TV ──────────────────────────────────────────
TV, BOX, BAR = "media_player.den_tv", "media_player.den_streamer", "media_player.den_bar"
recA = {"committed": True, "kind": "tv", "display": TV, "sources": [BOX], "audio": [BAR], "tvaudio": BAR, "inputs": {BOX: "Input 2"}}
snapA = {TV: st("on", source="Input 2", media_title="Input 2", supported_features=128 | 256 | 2048, friendly_name="Den TV"),
         BOX: st("playing", app_name="Filmhouse", supported_features=128 | 256 | 16384 | 1, friendly_name="Den Streamer"),
         BAR: st("playing", source="TV", media_title="TV", volume_level=0.3, is_volume_muted=False, supported_features=4 | 8, friendly_name="Den Bar")}
actsA = {"watch_den_streamer": act("watch_den_streamer", "Watch Streamer",
         [tgt("display", TV, "on, showing Input 2", lambda s: Check(s[TV]["state"] == "on" and s[TV]["attributes"].get("source") == "Input 2", "the TV is on Input 2")),
          tgt("source", BOX, "awake", ON(BOX))], source=BOX)}
A = RC.chain(recA, snapA, actsA, {"activity_key": "watch_den_streamer", "label": "Streamer", "source": BOX, "media_app": "Filmhouse"})
check("A · the parts, in the order the signal runs: display, source, sound", [(x["part"], x["entity_id"]) for x in A["links"]], [("display", TV), ("source", BOX), ("sound", BAR)])
check("A · the source says where it is plugged: the display, Input 2", part(A, BOX)["on"], {"of": "display", "input": "Input 2"})
check("A · the sound says where it is fed from: the display", part(A, BAR)["on"], {"of": "display"})
check("A · every part reports for itself", [x["known"] for x in A["links"]], ["reports", "reports", "reports"])
check("A · WHAT IS SHOWING is the streamer and its app — not the TV and its input's name (Dave's banner, 1750)",
      (A["showing"]["entity_id"], A["showing"]["name"], A["showing"]["app"], A["showing"]["title"], A["showing"]["state"]), (BOX, "Den Streamer", "Filmhouse", None, "playing"))
check("A · an input's name is never a title (the TV's 'title' is its own input)", part(A, TV)["is"].get("title"), None)
check("A · WHERE THE SOUND IS: the bar, at its real level", (A["sound"]["entity_id"], A["sound"]["volume"], A["sound"]["muted"]), (BAR, 30, False))
check("A · the activity in force and what it needs of each part, each holding", (A["now"]["activity"], part(A, TV)["should"], part(A, TV)["ok"], part(A, BOX)["ok"]),
      ("watch_den_streamer", "on, showing Input 2", True, True))
check("A · what can be done to each part, from what the part itself offers", (part(A, TV)["can"], part(A, BAR)["can"]), (["on", "off", "choose input"], ["volume", "mute"]))

# ── F. the same room, the streamer never woke ────────────────────────────────────────────────────────────────────────
snapF = dict(snapA); snapF[BOX] = st("off", friendly_name="Den Streamer", supported_features=128 | 256)
F = RC.chain(recA, snapF, actsA, {"activity_key": "watch_den_streamer", "label": "Streamer", "source": BOX})
check("F · the part that did not come on is the one marked, with why — the others stand", [(x["entity_id"], x["ok"]) for x in F["links"]][:2] + [part(F, BOX)["why"]],
      [(TV, True), (BOX, False), "it is off"])
check("F · and nothing is claimed to be showing from a source that is off", F["showing"]["state"], "off")

# ── B. a projector driven by commands only, a receiver that switches, a player on the receiver ───────────────────────
PJ, AVR, BD = "remote.cinema_projector", "media_player.cinema_receiver", "media_player.cinema_player"
recB = {"committed": True, "kind": "tv", "display": PJ, "sources": [BD], "audio": [AVR], "tvaudio": AVR, "inputs": {},
        "avswitch": {"entity": AVR, "inputs": {BD: "Disc"}}}
snapB = {PJ: st("on", friendly_name="Cinema Projector"), AVR: st("on", source="Disc", volume_level=0.5, supported_features=128 | 256 | 2048 | 4, friendly_name="Cinema Receiver"),
         BD: st("playing", media_title="A Film", supported_features=1 | 16384, friendly_name="Cinema Player")}
actsB = {"watch_cinema_player": act("watch_cinema_player", "Watch Player", [tgt("display", PJ, "on", ON(PJ)), tgt("source", BD, "awake", ON(BD))], source=BD)}
B = RC.chain(recB, snapB, actsB, {"activity_key": "watch_cinema_player", "label": "Player", "source": BD})
check("B · display, the switch, the source, (the switch is also the sound — once)", [(x["part"], x["entity_id"]) for x in B["links"]], [("display", PJ), ("switch", AVR), ("source", BD)])
check("B · the source is on the SWITCH's input", part(B, BD)["on"], {"of": "switch", "input": "Disc"})
check("B · THE PROJECTOR CAN ONLY BE COMMANDED — and so is never given as right, whatever its step says (Dave's IR case)",
      (part(B, PJ)["known"], part(B, PJ)["ok"], "is" in part(B, PJ), part(B, PJ)["can"]), ("command only", None, False, ["send a command"]))
check("B · …and it says so in plain words for whoever reads it", part(B, PJ)["why"], "it can only be commanded — it reports nothing back")
check("B · the sound is the receiver", (B["sound"]["entity_id"], B["sound"]["volume"]), (AVR, 50))
check("B · showing: the player and its real title", (B["showing"]["entity_id"], B["showing"]["title"]), (BD, "A Film"))

# ── D. a TV whose state is only what was last sent ───────────────────────────────────────────────────────────────────
TV2 = "media_player.snug_tv"
recD = {"committed": True, "kind": "tv", "display": TV2, "sources": [TV2], "audio": [], "inputs": {}}
snapD = {TV2: st("on", assumed_state=True, source="Tuner", supported_features=128 | 256, friendly_name="Snug TV")}
actsD = {"watch_snug_tv": act("watch_snug_tv", "Watch TV", [tgt("display", TV2, "on", ON(TV2))], source=TV2)}
D = RC.chain(recD, snapD, actsD, {"activity_key": "watch_snug_tv", "label": "TV", "source": TV2})
check("D · a state that is only what was last sent is NOT a reading: never right, and what it claims is kept apart",
      (part(D, TV2)["known"], part(D, TV2)["ok"], "is" in part(D, TV2), part(D, TV2)["last_sent"]), ("last sent only", None, False, "on"))
check("D · a display that is its own source is ONE part, and is what is showing", ([x["part"] for x in D["links"]], D["showing"]["entity_id"]), (["display"], TV2))
check("D · the sound is the TV's own when the room has no other", D["sound"]["entity_id"], TV2)

# ── C. a TV playing its own app ──────────────────────────────────────────────────────────────────────────────────────
recC = {"committed": True, "kind": "tv", "display": TV, "sources": [TV], "audio": [], "inputs": {}}
snapC = {TV: st("playing", source="Filmhouse", app_name="Filmhouse", media_title="A Series", friendly_name="Den TV", supported_features=128 | 256)}
C = RC.chain(recC, snapC, {"watch_den_tv": act("watch_den_tv", "Watch TV", [tgt("display", TV, "on", ON(TV))], source=TV)}, {"activity_key": "watch_den_tv", "source": TV})
check("C · a TV on its own app: showing is the TV, its app and its title", (C["showing"]["entity_id"], C["showing"]["app"], C["showing"]["title"]), (TV, "Filmhouse", "A Series"))

# ── E. a room with no display: speakers only ─────────────────────────────────────────────────────────────────────────
SP = "media_player.study_speaker"
recE = {"committed": True, "kind": "music", "display": None, "sources": [], "audio": [], "speakers": [SP], "inputs": {}}
snapE = {SP: st("playing", media_title="A Song", media_artist="A Band", volume_level=0.22, is_volume_muted=True, supported_features=4 | 8 | 1 | 16384, friendly_name="Study Speaker")}
E = RC.chain(recE, snapE, {}, {"activity_key": "listen", "label": "Playing", "audio_entity": SP})
check("E · no display: the room is its sound, and that is what is showing", ([x["part"] for x in E["links"]], E["showing"]["entity_id"], E["showing"]["title"], E["sound"]["volume"], E["sound"]["muted"]),
      (["sound"], SP, "A Song", 22, True))

# ── G. a part that is not answering ──────────────────────────────────────────────────────────────────────────────────
snapG = dict(snapA); snapG[BOX] = st("unavailable", friendly_name="Den Streamer"); snapG.pop(BAR)
G = RC.chain(recA, snapG, actsA, {"activity_key": "watch_den_streamer", "source": BOX})
check("G · a part that is not answering says so; one the platform no longer has says that — neither is right or wrong by guess",
      ((part(G, BOX)["known"], part(G, BOX)["ok"]), (part(G, BAR)["known"], part(G, BAR)["ok"])), (("not answering", None), ("not found", None)))

# ── H. the installer's mark: this device gives no feedback ───────────────────────────────────────────────────────────
recH = dict(recA, nofeedback=[TV])
H = RC.chain(recH, snapA, actsA, {"activity_key": "watch_den_streamer", "source": BOX})
check("H · the installer's mark is honoured over what the device claims", (part(H, TV)["known"], part(H, TV)["ok"]), ("last sent only", None))

# ── I. the room at rest ──────────────────────────────────────────────────────────────────────────────────────────────
snapI = {TV: st("off", friendly_name="Den TV"), BOX: st("off", friendly_name="Den Streamer"), BAR: st("idle", friendly_name="Den Bar", volume_level=0.3)}
I = RC.chain(recA, snapI, actsA, {"activity_key": "off", "label": "Off"})
check("I · at rest: nothing is showing, nothing is asked of any part, and the room as built is still all there",
      (I["showing"], I["now"]["activity"], [x.get("should") for x in I["links"]], len(I["links"])), (None, None, [None, None, None], 3))

check("an unsaved or empty room is said plainly, never an error", (RC.chain(None, {}, {}, {}).get("error"), RC.chain({}, {}, {}, {}).get("error")), ("no saved room", "no saved room"))

SRC = open(os.path.join(HERE, "..", "proos", "roomchain.py"), encoding="utf-8").read().lower()
import re                                          # noqa: E402
code = "\n".join(l.split("#", 1)[0] for l in SRC.split('"""')[2].splitlines()) if SRC.count('"""') >= 2 else SRC
check("NOTHING IN IT NAMES A BRAND, A ROOM OR AN INPUT (every unit is different): none of these words in its code",
      sorted(set(re.findall(r"apple|samsung|sonos|shield|netflix|hdmi|family|kayo|heos|frame|lg\b|sony", code))), [])

SRV = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
check("WIRING: Core gives the reading for a real room from its saved record, its own activities and the live states — to a signed-in page, and to Assist's side",
      ('_rchain.chain(rec, snap, acts, dict(said.get("attributes") or {}))' in SRV, 'parts[0] == "rooms" and parts[2] == "chain"' in SRV, '"room_chain": _room_chain' in SRV), (True, True, True))

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
