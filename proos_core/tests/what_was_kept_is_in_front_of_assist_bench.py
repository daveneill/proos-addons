"""What was kept is in front of Assist — run: python3 tests/what_was_kept_is_in_front_of_assist_bench.py

Register 1758 — stage 4 of the memory plan (1753). Dave, 8 Dec 2026 19:02: "continue with stage 4".
Stage 3 keeps notes; until now Assist never saw them. NOW: every turn, what has been kept — this person's notes and the
house's — is in front of Assist, each note with how it is known and the day it was kept. While the notes are few they are
all there in full. When there are more than fit, the subjects most recently added to stay in full and the rest are listed
by subject with their one line; Assist's own memory tool (memory_get, already in its hands) returns every note.
Nothing was added to Assist's instruction sheet and no tool was added.

DRIVEN: the real writer store, Assist's real per-turn context (_system_context) and its real memory tool.
"""
import json
import os
import sys
import tempfile

os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_front_")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import quietwriter as Q                               # noqa: E402
from proos import assist as A                                    # noqa: E402

Q.SWEEP = False
A._MEM_PATH = os.path.join(os.environ["PROOS_DATA_DIR"], "mem.json")
PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


DAVE, BEC, MIC = {"id": "dave", "name": "Dave"}, {"id": "bec", "name": "Bec"}, {"id": "house_login", "name": "Panel"}
T = 1796716800.0                                                 # Tue 8 Dec 2026, Melbourne evening
before = A._system_context(DAVE, None)
check("nothing kept: nothing is added to what Assist is given", "KEPT FROM EARLIER" in before, False)


def keep(key, notes, now):
    Q.heard(key, "x", "y", where="Office", road="ai", now=now - 400,
            readings=[{"tool": "room_chain", "result": "{}"}])
    Q.write(key, lambda p: json.dumps({"notes": notes}), now=now, already=[])


keep(("dave", "s1"), [
    {"scope": "person", "subject": "Films", "line": "What Dave likes to watch", "text": "Dave's favourite movie is Heat.", "kind": "told"},
    {"scope": "house", "subject": "Bedroom blinds", "line": "Where the bedroom shades are and how they behave",
     "text": "The Bedroom blinds do not report their real position.", "kind": "worked out"},
    {"scope": "house", "subject": "Family Room Apple TV", "line": "What has been found about it",
     "text": "The Family Room Apple TV was in standby when Watch Apple TV ran.", "kind": "read", "tool": "room_chain"}], T)

c = A._system_context(DAVE, None)
check("Dave's turn: his own note is in front, with how it is known and the day", "Dave's favourite movie is Heat. (told, 8 Dec)" in c, True)
check("…and the house's, each with its mark", ("(worked out, 8 Dec)" in c, "(read by room_chain, 8 Dec)" in c), (True, True))
check("…filed under their subjects, the person's apart from the house's",
      (c.index("About Dave") < c.index("Films") < c.index("About the house") < c.index("Bedroom blinds")), True)
check("what Assist was given before is all still there, unchanged, ahead of it", c.startswith(before.split("\nThey are")[0][:60]), True)
cb = A._system_context(BEC, None)
# RE-PINNED, register 1763 (Dave 9 Dec 2026: "this needs to be exactly the same as the conversations on iPads or mobiles" — one
# memory for the home). This check held the per-person wall his ruling took down; it now holds what he asked for.
check("Bec's turn: the house's notes, and Dave's under his name", ("Bedroom blinds" in cb, "Heat" in cb, "About Bec" in cb), (True, True, False))
cm = A._system_context(MIC, {"area_id": "office", "area_name": "Office", "confidence": "certain"})
# RE-PINNED, register 1763 (Dave 9 Dec 2026: "this needs to be exactly the same as the conversations on iPads or mobiles" — one
# memory for the home). This check held the per-person wall his ruling took down; it now holds what he asked for.
check("a room's microphone: the house's notes, and each person's under their name", ("Family Room Apple TV" in cm, "Heat" in cm), (True, True))
check("the room is still said, after the notes (unchanged)", cm.rindex("Office") > cm.index("KEPT FROM EARLIER"), True)

# memory_get — the tool it already holds — returns every note
r = A.ToolRunner(object(), None, object(), DAVE).t_memory_get({})
check("memory_get returns the notes too — his and the house's, with their marks",
      (sorted(r["notes"]), r["notes"]["mine"][0]["notes"][0]["kind"], len(r["notes"]["house"])), (["house", "mine"], "told", 2))
check("…and what it returned before is unchanged", sorted(k for k in r if k != "notes"), ["declines", "facts", "learned"])

# more than fits: the newest subjects in full, the rest by subject and line
for i in range(40):
    keep(("dave", "b%d" % i), [{"scope": "house", "subject": "Old subject %02d" % i, "line": "What is known about old thing %02d" % i,
                                "text": "Old finding %02d " % i + "word " * 60, "kind": "told"}], T + 1000 + i)
keep(("dave", "new"), [{"scope": "house", "subject": "Pool pump", "line": "How the pool pump is run", "text": "The pool pump never runs after 9 pm.", "kind": "told"}], T + 5000)
c = A._system_context(DAVE, None)
block = c[c.index("KEPT FROM EARLIER"):]
check("more than fits: what Assist is given stays within the room allowed", len(block) <= Q.FRONT_BUDGET + 2500, True)
check("…the newest is there in full", "The pool pump never runs after 9 pm. (told, " in block, True)
check("…the oldest are listed by subject and their one line, not dropped", ("Old subject 00 — What is known about old thing 00" in block, "Old finding 00" in block), (True, False))
check("…and the person's own notes are never the ones squeezed out", "Dave's favourite movie is Heat." in block, True)
r = A.ToolRunner(object(), None, object(), DAVE).t_memory_get({})
check("memory_get still returns every one of them", len(r["notes"]["house"]), 43)

src = open(os.path.join(HERE, "..", "proos", "assist.py"), encoding="utf-8").read()
d = A._platform_first_doctrine(DAVE, "Home")
check("nothing was added to the instruction sheet; no tool was added", ("KEPT" in d or "note" in d.lower(), len(A._PLATFORM_FIRST_KEEP)), (False, 16))
check("the heading says what the marks mean and nothing else", Q.FRONT_HEAD,
      "KEPT FROM EARLIER CONVERSATIONS — each with how it is known (told by a person; read from the house by a tool; worked out, so less sure) and the day it was kept.")

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
