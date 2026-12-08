"""One memory for the home — run: python3 tests/one_memory_for_the_home_bench.py

Register 1763. Dave, 9 Dec 2026 05:47: "Jarvis still does not know my favourite movie this needs to be exactly the same as
the conversations on iPads or mobiles"; 05:59: "you need to look into why this mic is independant of the rest of assist".
READ ON HIS BOX (the record of turns): the Office microphone speaks to Assist as the house's own login. What Dave told
Assist on the iPad was kept under DAVE's login, and a login was only ever given its own — so at the microphone Assist was
handed nothing of his, looked, found nothing, and said so. Not a mishearing (05:49 was heard right). ProOS kept one
memory per login; he is asking for one Assist with one memory.
NOW: what anyone has told Assist, anywhere, is in front of Assist everywhere — each thing under the name of the person it
is about — and it can look through the whole home's past conversations, not one login's. Telling it to forget something
strikes it wherever it is kept.

DRIVEN: Assist's real per-turn context, its real memory and history tools, the real writer store.
"""
import json
import os
import sys
import tempfile

os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_home_")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import quietwriter as Q                               # noqa: E402
from proos import assist as A                                    # noqa: E402

Q.SWEEP = False
A._MEM_PATH = os.path.join(os.environ["PROOS_DATA_DIR"], "mem.json")
A._HIST_DIR = os.path.join(os.environ["PROOS_DATA_DIR"], "hist")
PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


DAVE, BEC, MIC = {"id": "dave", "name": "Dave"}, {"id": "bec", "name": "Bec"}, {"id": "house_login", "name": "ProOS Panel"}
OFFICE = {"area_id": "office", "area_name": "Office", "confidence": "certain"}
A.know_people({"dave": "Dave", "bec": "Bec", "house_login": "ProOS Panel"})
run = lambda u: A.ToolRunner(object(), None, object(), u)

# his test: told on the iPad, asked at the microphone
run(DAVE).t_memory_set({"fact": "Favourite movie is Top Gun: Maverick"})
mic = A._system_context(MIC, OFFICE)
check("HIS TEST: told on the iPad as Dave — at the Office microphone it is in front of Assist, under his name",
      "What you remember about Dave (they told you): Favourite movie is Top Gun: Maverick." in mic, True)
check("…and on Bec's iPad too", "about Dave (they told you): Favourite movie is Top Gun: Maverick." in A._system_context(BEC, None), True)
own = A._system_context(DAVE, None)
check("on his own iPad it is said once, as before", own.count("Favourite movie is Top Gun: Maverick"), 1)

# the writer's notes: everyone's, under their names
Q.heard(("bec", "s"), "x", "y", road="ai", now=1_796_000_000.0)
Q.write(("bec", "s"), lambda p: json.dumps({"notes": [
    {"scope": "person", "subject": "Music", "line": "What Bec plays", "text": "Bec plays jazz at dinner.", "kind": "told"},
    {"scope": "house", "subject": "Pool", "line": "The pool", "text": "The pool pump never runs after 9 pm.", "kind": "told"}]}), now=1_796_000_400.0, already=[])
mic = A._system_context(MIC, OFFICE)
check("a note kept from Bec's conversation is in front of Assist at the microphone, under her name",
      (mic.index("About Bec:") < mic.index("Bec plays jazz at dinner. (told,") < mic.index("About the house:")), True)
check("…and on Dave's iPad", "Bec plays jazz at dinner." in A._system_context(DAVE, None), True)

# the memory tool: the whole home's
g = run(MIC).t_memory_get({})
check("memory_get at the microphone: what each person told it, by name", g.get("people", {}).get("Dave", {}).get("facts"), ["Favourite movie is Top Gun: Maverick"])
check("…and the notes kept about each person", [n["text"] for s in g["people"]["Bec"]["notes"] for n in s["notes"]], ["Bec plays jazz at dinner."])

# the home's past conversations, not one login's
A._hist_append(DAVE, "ipad", "Remember my favourite movie is Top Gun Maverick", "I'll remember that.", OFFICE, {"road": "instant"})
h = run(MIC).t_history_search({"query": "favourite movie"})
check("history_search at the microphone finds what was said on the iPad — and says who said it", [(x.get("who"), "Top Gun" in x["you"]) for x in h["hits"]], [("Dave", True)])
check("a turn at a room device is marked as that, never as a person", A._person_name("house_login"), "a room device")

# told at the microphone: kept, and known on the iPad
run(MIC).t_memory_set({"fact": "The cleaner comes on Thursdays"})
check("told at the microphone: known on Dave's iPad, as told at a room device",
      "told at a room device: The cleaner comes on Thursdays." in A._system_context(DAVE, None), True)

# forget, by telling it
check("the writer's brief shows what is kept about EVERYONE, so nothing is kept twice across people",
      "Bec plays jazz at dinner." in Q._brief(("dave", "s2"), [{"you": "x", "assist": "y"}], Q.view_all(), []), True)
Q.heard(("dave", "s2"), "Forget that Bec plays jazz at dinner", "Done.", road="ai", now=1_796_001_000.0)
r = Q.write(("dave", "s2"), lambda p: json.dumps({"notes": [], "forget": ["Bec plays jazz at dinner."]}), now=1_796_001_400.0, already=[])
check("told to forget: the note is struck wherever it is kept", (r.get("forgotten"), "Bec plays jazz" in A._system_context(MIC, OFFICE)), (1, False))
run(BEC).t_memory_set({"fact": "The pool pump never runs after 9 pm.", "forget": True})
check("memory_set forget strikes a kept note as well as a told fact", "pool pump" in A._system_context(DAVE, None), False)
run(BEC).t_memory_set({"fact": "Favourite movie is Top Gun: Maverick", "forget": True})
check("…and anyone in the home can have it forget what anyone told it (one memory)", "Top Gun" in A._system_context(MIC, OFFICE), False)

# nothing changed that he did not ask for
d = A._platform_first_doctrine(DAVE, "Home")
check("no line added to the instruction sheet; no tool added", ("About " in d, len(A._PLATFORM_FIRST_KEEP)), (False, 16))
check("a room device still adds only to the house's notes (it cannot tell who is speaking)", Q.is_room_device("panel-a0af"), True)

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
