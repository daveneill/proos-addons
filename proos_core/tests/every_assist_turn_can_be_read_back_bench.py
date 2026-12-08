"""Every Assist turn can be read back — run: python3 tests/every_assist_turn_can_be_read_back_bench.py

Register 1760 — stage 6 of the memory plan (1753). Dave, 8 Dec 2026 17:40: "I need to build ProOS to know that when I ask
or question or are just chatting that everthing it can do and it being leliable and trustworthy to be able to prove me
wrong on anything is actual not a development bug". 21:17: "Go".
When Assist is wrong there are three places the fault can be: ProOS handed it something false or stale (the 2 Dec
weather, 1755); a NOTE it was given is wrong; or it had the truth in front of it and judged badly. Until now the record
kept only the words and the tools' names. NOW every turn is kept whole: what was said, what Assist was GIVEN that turn
(the person, the clock, the room, the notes), every tool it used with what it asked and what came back, what it said,
which road and model, how long. A person's private notes are named in it by subject and count — never their words.

DRIVEN: the real record (proos/turnrecord.py), Assist's real record door (_hist_append) and its real turn reader.
"""
import json
import os
import sys
import tempfile

os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_tr_")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import turnrecord as R                                # noqa: E402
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


DAVE = {"id": "dave", "name": "Dave"}
Q.heard(("dave", "s0"), "x", "y", road="ai", now=1_796_000_000.0)
Q.write(("dave", "s0"), lambda p: json.dumps({"notes": [
    {"scope": "person", "subject": "Films", "line": "What Dave likes", "text": "Dave's favourite movie is Heat.", "kind": "told"},
    {"scope": "house", "subject": "Bedroom blinds", "line": "How they behave", "text": "The Bedroom blinds do not report their real position.", "kind": "worked out"}]}),
    now=1_796_000_400.0, already=[])

FULL = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
        {"role": "user", "content": "Are the bedroom blinds closed?"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "ha_get_state", "input": {"entity_id": "cover.home_bedroom_1"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": '{"state":"closed","assumed":true}'}]},
        {"role": "assistant", "content": [{"type": "text", "text": "They show closed, but these blinds don't report their real position."}]}]
calls = A._turn_calls(FULL, "Are the bedroom blinds closed?")
check("this turn's tools: what was asked of each and what came back — only this turn's",
      calls, [{"tool": "ha_get_state", "asked": {"entity_id": "cover.home_bedroom_1"}, "result": '{"state":"closed","assumed":true}'}])
check("the quiet writer's readings are the same reading, unchanged (1756)", A._turn_readings(FULL, "Are the bedroom blinds closed?"),
      [{"tool": "ha_get_state", "result": '{"state":"closed","assumed":true}'}])

where = {"area_id": "office", "area_name": "Office", "confidence": "certain"}
A._hist_append(DAVE, "s1", "Are the bedroom blinds closed?", "They show closed, but these blinds don't report their real position.", where,
               {"road": "ai", "tools": ["ha_get_state"]}, readings=A._turn_readings(FULL, "Are the bedroom blinds closed?"),
               turn={"calls": calls, "given": A._system_context(DAVE, where, for_record=True), "model": "claude-opus-5", "ms": 4200})
import time                                                      # noqa: E402
time.sleep(0.01)                                                 # real turns are seconds apart; the bench's are not
A._hist_append(DAVE, "s1", "lights off", "Office lights, off.", where, {"road": "instant", "matched": "lights off"})
time.sleep(0.01)
A._hist_append({"id": "bec"}, "s9", "hello", "I couldn't reach my assistant service just then", None, {"road": "ai", "failed": "HTTPError: 529", "after_s": 3.1})

V = R.view(limit=10)
check("every turn is in the record, newest first — every road, a failed one too", [(t["who"], t["road"]) for t in V["turns"]], [("bec", "ai"), ("dave", "instant"), ("dave", "ai")])
t = V["turns"][2]
check("the turn whole: what was said, what it said, where, the road, the model, how long",
      (t["said"], t["reply"][:16], t["where"], t["road"], t["model"], t["ms"], t["session"]),
      ("Are the bedroom blinds closed?", "They show closed", "Office", "ai", "claude-opus-5", 4200, "s1"))
check("…every tool with what was asked and what came back", t["calls"], calls)
g = t["given"]
check("…and what Assist was GIVEN that turn: the person, the room, the house's notes in full",
      ("speaking with Dave" in g, "Office" in g, "The Bedroom blinds do not report their real position. (worked out," in g), (True, True, True))
# RE-PINNED, register 1763 (Dave 9 Dec 2026: "this needs to be exactly the same as the conversations on iPads or mobiles" — one
# memory for the home). This check held the per-person wall his ruling took down; it now holds what he asked for.
check("in the record, a person's notes are named by subject and count — never their words", ("Heat" in g, "About Dave: [1 note — Films]" in g), (False, True))
check("…while Assist itself is still given them in full", "Dave's favourite movie is Heat." in A._system_context(DAVE, where), True)
check("an instant turn says what it matched; it used no AI, so nothing was 'given'", (V["turns"][1].get("matched"), V["turns"][1].get("given"), V["turns"][1].get("calls")), ("lights off", None, None))
check("a failed turn says what the AI service said", (V["turns"][0].get("failed"), V["turns"][0].get("after_s")), ("HTTPError: 529", 3.1))

# reading it back
check("one person's turns", [x["who"] for x in R.view(user="bec")["turns"]], ["bec"])
check("turns that mention a word — in what was said, the reply, a tool or its answer", len(R.view(q="assumed")["turns"]), 1)
check("older ones, a page at a time", (len(R.view(limit=1)["turns"]), R.view(limit=1)["more"], len(R.view(limit=5, before=R.view(limit=1)["next_before"])["turns"])), (1, True, 2))

# size: a huge tool answer is cut, and the file never grows without end
A._hist_append(DAVE, "s2", "big", "ok", None, {"road": "ai"}, turn={"calls": [{"tool": "t", "asked": {"a": "x" * 5000}, "result": "y" * 50000}], "given": "z" * 50000})
b = R.view(limit=1)["turns"][0]
check("a huge answer is cut to size, and says it was cut", (len(b["calls"][0]["result"]) <= R.MAX_RESULT + 20, b["calls"][0]["result"].endswith("…[cut]"), len(b["given"]) <= R.MAX_GIVEN + 20), (True, True, True))
old = R.MAX_BYTES
R.MAX_BYTES = 6000
for i in range(12):
    A._hist_append(DAVE, "s3", "fill %d" % i, "ok", None, {"road": "ai"}, turn={"given": "g" * 900})
R.MAX_BYTES = old
check("the file is kept to size — the oldest go, the newest stay", (os.path.getsize(R.PATH) < 14000, R.view(limit=1)["turns"][0]["said"]), (True, "fill 11"))

src = open(os.path.join(HERE, "..", "proos", "assist.py"), encoding="utf-8").read()
check("the AI road hands the record this turn's tools and what it was given", "turn={\"calls\": _turn_calls(full, text)" in src, True)
sv = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
a = sv.index('if parts == ["assist", "turns"]:')
check("reading the record is the installer's (it holds everyone's words)", "installer access required" in sv[a:a + 1400], True)
A.clear_data()
check("factory reset removes it", os.path.exists(R.PATH), False)

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
