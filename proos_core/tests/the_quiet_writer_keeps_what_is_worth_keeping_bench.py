"""The quiet writer — run: python3 tests/the_quiet_writer_keeps_what_is_worth_keeping_bench.py

Register 1756 — stage 3 of the memory plan (1753). Dave, 8 Dec 2026: "I can talk ChatGPT, Claude, Gemini etc and all of
them can remember discussions that I have had with them in the past and reference these in current conversations why cant
assist be the same". Read on his box (1754): about 900 conversations kept, three things remembered — because remembering
depended on the AI thinking to save in the middle of a conversation.
NOW: when a conversation has gone quiet, Core itself asks the AI once what in it is worth keeping, and files the answer:
each note marked by how it is known (told · read · worked out), with where it came from, by subject, each subject with one
line saying what it holds. A room's microphone or panel identifies nobody, so it can only add to the HOUSE's notes
(Dave 18:18: "mics are just house and room allocated").

DRIVEN: the real module (proos/quietwriter.py) and Assist's real record-keeping door (_hist_append); the AI is a stand-in
that answers what the bench tells it to — what is tested is everything ProOS does around that answer.
"""
import json
import os
import sys
import tempfile

os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_qw_")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import quietwriter as Q                               # noqa: E402
from proos import assist as A                                    # noqa: E402

Q.SWEEP = False                                                  # the bench drives the clock itself
PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


NOW = 1_800_000_000.0
ASKED = []


def ai(answer):
    def _ask(prompt):
        ASKED.append(prompt)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)
    return _ask


DAVE, MIC = ("dave", "mxe7m4g9"), ("house_login", "panel-a0af0082")

# 1. an everyday command costs nothing: no AI turn in it, the AI is never asked
Q.heard(DAVE, "Turn the lights off", "Office lights, off.", where="Office", road="instant", now=NOW)
check("an everyday command is not due — the AI is not asked about it", Q.due(now=NOW + 3600), [])
check("…and it is not left waiting for ever", Q.pending_count(), 0)

# 2. a real conversation is due once it has gone quiet, not before
Q.heard(DAVE, "My favourite movie is Top Gun Maverick, and I like the Family Room at 22 degrees for movies",
        "Noted.", where="Office", road="ai", now=NOW)
Q.heard(DAVE, "Why did the Apple TV not come on?", "The Family Room Apple TV reports standby; I woke it and it now reports on.",
        where="Office", road="ai", now=NOW + 30,
        readings=[{"tool": "room_chain", "result": '{"links":[{"name":"Family Room Apple TV","is":"standby"}]}'}])
check("still talking: not due", Q.due(now=NOW + 60), [])
check("quiet for three minutes: due", Q.due(now=NOW + 30 + Q.QUIET_S + 1), [DAVE])

# 3. what the AI is shown, and what is kept from its answer
ANSWER = {"notes": [
    {"scope": "person", "subject": "Films", "line": "What Dave likes to watch", "text": "Dave's favourite movie is Top Gun: Maverick.", "kind": "told"},
    {"scope": "person", "subject": "Comfort", "line": "Temperatures Dave likes", "text": "Dave likes the Family Room at 22 degrees for movies.", "kind": "told"},
    {"scope": "house", "subject": "Family Room Apple TV", "line": "What has been found about the Family Room Apple TV",
     "text": "The Family Room Apple TV was in standby when the Watch Apple TV activity ran; waking it worked.", "kind": "read", "tool": "room_chain"},
    {"scope": "house", "subject": "Family Room Apple TV", "line": "x", "text": "The Apple TV's network is flaky.", "kind": "read", "tool": "network_scan"},
    {"scope": "person", "subject": "Alarm", "line": "x", "text": "The alarm PIN is 4417.", "kind": "told"},
]}
res = Q.write(DAVE, ai(ANSWER), now=NOW + 400, already=["Dave says 'lamps' means only the lamps."])
P = ASKED[-1]
check("the AI is shown the words said, the reading taken, and what is already kept",
      ("Top Gun Maverick" in P, "room_chain" in P and "standby" in P, "lamps" in P), (True, True, True))
check("it is asked ONCE for the whole conversation", len(ASKED), 1)
V = Q.view("dave")
mine = {s["title"]: s for s in V["mine"]}
house = {s["title"]: s for s in V["house"]}
check("the person's notes are filed by subject, each with its one line",
      (sorted(mine), mine["Films"]["line"]), (["Comfort", "Films"], "What Dave likes to watch"))
n = mine["Films"]["notes"][0]
check("a note carries how it is known and where it came from",
      (n["text"], n["kind"], n["from"]["where"], n["from"]["device"], n["when"]), ("Dave's favourite movie is Top Gun: Maverick.", "told", "Office", "app", NOW + 400))
hn = house["Family Room Apple TV"]["notes"]
check("what was read on the box is the house's, marked read, with the tool it was read by", (hn[0]["kind"], hn[0]["from"].get("tool")), ("read", "room_chain"))
check("a note that claims a reading nobody took is kept as WORKED OUT — the mark has to be true", (hn[1]["kind"], "tool" in hn[1]["from"]), ("worked out", False))
check("a PIN is never kept, whatever the AI answers", "Alarm" in mine, False)
check("the conversation is not asked about twice", (Q.due(now=NOW + 9999), Q.pending_count()), ([], 0))
check("the result says what was kept", (res.get("kept"), res.get("refused")), (4, 1))

# 4. the same thing said again is not kept twice; a correction replaces
Q.heard(DAVE, "Actually my favourite movie is Heat", "Got it.", road="ai", now=NOW + 5000)
Q.write(DAVE, ai({"notes": [
    {"scope": "person", "subject": "Films", "line": "What Dave likes to watch", "text": "Dave's favourite movie is Heat.", "kind": "told",
     "replaces": "Dave's favourite movie is Top Gun: Maverick."},
    {"scope": "person", "subject": "comfort", "line": "Temperatures Dave likes", "text": "dave likes the family room at 22 degrees for movies.", "kind": "told"}]}), now=NOW + 5400)
mine = {s["title"]: s for s in Q.view("dave")["mine"]}
check("a correction replaces the note it corrects", [x["text"] for x in mine["Films"]["notes"]], ["Dave's favourite movie is Heat."])
check("the same note is not kept twice (nor a second 'comfort' subject made)", (len(mine["Comfort"]["notes"]), len(mine)), (1, 2))

# 5. a room's microphone identifies nobody: house notes only
Q.heard(MIC, "The blinds in here stick halfway, remember that. And I hate jazz.", "Noted.", where="Office", road="ai", now=NOW + 6000)
Q.write(MIC, ai({"notes": [
    {"scope": "house", "subject": "Office blinds", "line": "What is known about the Office blinds", "text": "The Office blinds stick halfway.", "kind": "told"},
    {"scope": "person", "subject": "Music", "line": "x", "text": "Hates jazz.", "kind": "told"}]}), now=NOW + 6400)
check("the AI is told nobody is identified at a room device", "nobody is identified" in ASKED[-1], True)
V = Q.view("house_login")
check("from a microphone: the house's note is kept, as said at a room device", [(s["title"], s["notes"][0]["from"]["device"]) for s in V["house"] if s["title"] == "Office blinds"], [("Office blinds", "room device")])
check("…and nothing is filed against a person", V["mine"], [])
check("one person's notes are never another's; the house's are everyone's", (Q.view("bec")["mine"], len(Q.view("bec")["house"])), ([], 2))

# 6. the AI not answering loses nothing, and does not go round for ever
Q.heard(DAVE, "The pool pump should never run after 9 pm", "Understood.", road="ai", now=NOW + 7000)
for i in range(3):
    r = Q.write(DAVE, ai(RuntimeError("503")), now=NOW + 7400 + i)
check("the AI not answering: the conversation waits to be asked again", (r.get("ok"), Q.pending_count()), (False, 1))
Q.write(DAVE, ai("Sorry, I can't do that."), now=NOW + 7500)
check("…and after four tries it is let go, said in the log, never a loop", Q.pending_count(), 0)

# 7. Assist's own record door feeds it — every road, no second list of places to remember
src = open(os.path.join(HERE, "..", "proos", "assist.py"), encoding="utf-8").read()
A._hist_append({"id": "sam"}, "s1", "I'm allergic to nothing but I do hate the hallway light at full", "Noted.", {"area_name": "Hall"}, {"road": "ai"},
               readings=[{"tool": "room_status", "result": "{}"}])
A._hist_append({"id": "sam"}, "s2", "lights off", "Lights off.", None, {"road": "instant"})
A._hist_append({"id": "sam"}, "s3", "hello", "I couldn't reach my assistant service", None, {"road": "ai", "failed": "503"})
check("a turn kept in the record is heard by the writer — with its room and its readings; a failed turn is not",
      sorted((k[1], len(v)) for k, v in Q.pending().items() if k[0] == "sam"), [("s1", 1), ("s2", 1)])
check("the AI road hands over the readings it took this turn", "readings=_turn_readings(full, text)" in src, True)
check("nothing was added to Assist's instruction sheet or its tools for this",
      ("note" in A._platform_first_doctrine({"id": "x", "name": "X"}, "Home").lower(), any("note" in t for t in A._PLATFORM_FIRST_KEEP)), (False, False))
T = A._turn_readings([{"role": "user", "content": "old"}, {"role": "user", "content": "why"},
                      {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "room_chain", "input": {"room": "family"}}]},
                      {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": '{"is":"standby"}'}]},
                      {"role": "assistant", "content": [{"type": "text", "text": "It was in standby."}]}], "why")
check("this turn's readings: the tool and what it returned (Claude's shape)", T, [{"tool": "room_chain", "result": '{"is":"standby"}'}])
T2 = A._turn_readings([{"role": "user", "content": "why"},
                       {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "room_status", "arguments": "{}"}}]},
                       {"role": "tool", "tool_call_id": "c1", "content": '{"on":true}'}, {"role": "assistant", "content": "On."}], "why")
check("…and the other supplier's shape", T2, [{"tool": "room_status", "result": '{"on":true}'}])

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
