"""A person can read, correct and forget what was kept — run: python3 tests/a_person_can_read_correct_and_forget_what_was_kept_bench.py

Register 1759 — stage 5 of the memory plan (1753). Dave, 8 Dec 2026 19:41: "Is stage 5 a privacy issue?" — answered: it
can be, so it is built to help privacy: the HOUSE's notes are the installer's business and are read, corrected and
forgotten in Pro; a PERSON's notes are shown only to that person, in their own app — Pro sees how many, never what they
say; and each person can read, correct and forget their own, so nothing is kept that they cannot see. 19:45: "Go stage 5".

DRIVEN: the real note store (proos/quietwriter.py) and the door's own rule (server._notes_door), with no network.
"""
import json
import os
import sys
import tempfile

os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_s5_")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import quietwriter as Q                               # noqa: E402

Q.SWEEP = False
PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


T = 1_800_000_000.0


def keep(key, notes, now=T):
    Q.heard(key, "x", "y", where="Office", road="ai", now=now - 400)
    Q.write(key, lambda p: json.dumps({"notes": notes}), now=now, already=[])


keep(("dave", "s"), [
    {"scope": "person", "subject": "Films", "line": "What Dave likes to watch", "text": "Dave's favourite movie is Heat.", "kind": "worked out"},
    {"scope": "person", "subject": "Films", "line": "x", "text": "Dave dislikes musicals.", "kind": "told"},
    {"scope": "house", "subject": "Bedroom blinds", "line": "Where the shades are", "text": "The Bedroom blinds are in Ryan's room.", "kind": "worked out"}])
keep(("bec", "s"), [{"scope": "person", "subject": "Music", "line": "What Bec plays", "text": "Bec plays jazz at dinner.", "kind": "told"}])

texts = lambda subs: [n["text"] for s in subs for n in s["notes"]]

# the person's own
check("forget: the note is gone", (Q.forget("dave", "mine", "Dave dislikes musicals."), texts(Q.view("dave")["mine"])), (True, ["Dave's favourite movie is Heat."]))
check("forget something that is not there: said so, nothing changed", (Q.forget("dave", "mine", "no such note"), len(texts(Q.view("dave")["mine"]))), (False, 1))
check("one person can never forget another's", (Q.forget("dave", "mine", "Bec plays jazz at dinner."), texts(Q.view("bec")["mine"])), (False, ["Bec plays jazz at dinner."]))
ok = Q.correct("dave", "mine", "Dave's favourite movie is Heat.", "Dave's favourite movie is Top Gun: Maverick.", now=T + 50)
n = Q.view("dave")["mine"][0]["notes"][0]
check("correct: the words change, it stays under its subject", (ok, n["text"], Q.view("dave")["mine"][0]["title"]), (True, "Dave's favourite movie is Top Gun: Maverick.", "Films"))
check("…and it is now TOLD — a person put it right — with when and where", (n["kind"], n["when"], n["from"]), ("told", T + 50, {"where": "", "device": "memory page"}))
check("a correction to nothing is refused", Q.correct("dave", "mine", "Dave's favourite movie is Top Gun: Maverick.", "   "), False)
check("a PIN cannot be put in by correcting", (Q.correct("dave", "mine", "Dave's favourite movie is Top Gun: Maverick.", "The alarm PIN is 4417"), texts(Q.view("dave")["mine"])),
      (False, ["Dave's favourite movie is Top Gun: Maverick."]))

# the house's
check("the house's note is corrected for everyone", (Q.correct("anyone", "house", "The Bedroom blinds are in Ryan's room.", "The Bedroom blinds are in the main Bedroom.", now=T + 60),
                                                    texts(Q.view("bec")["house"])), (True, ["The Bedroom blinds are in the main Bedroom."]))
check("forgetting the last note of a subject removes the subject", (Q.forget("anyone", "house", "The Bedroom blinds are in the main Bedroom."), Q.view("dave")["house"]), (True, []))

# what Pro is told about people: how many, never what
check("counts: how many notes each person has — no words", Q.counts(), {"dave": 1, "bec": 1})

# the door's rule
sys.path.insert(0, os.path.join(HERE, ".."))
src = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
a = src.index('if parts == ["assist", "notes"]:')
# RE-PINNED, register 1760: the record-of-turns door now sits straight after this one (it is the installer's and does
# take ?user=), so the notes door is read up to where that one starts. The rule checked is unchanged.
door = src[a:src.index('if parts == ["assist", "turns"]:', a)]
check("reading: your own and the house's; nobody is handed another person's notes — not the installer either",
      ('q.get("user")' in door or "?user" in door, "_qw.view(u.get(\"id\"))" in door), (False, True))
check("…the installer is told how many each person has", 'people=_qw.counts()' in door and "_pro" in door, True)
b = src.index('if parts == ["assist", "notes", "forget"]')
post = src[b:b + 2600]
check("forgetting or correcting your own needs only a sign-in; the house's is the installer's",
      ('"house"' in post and "installer access required" in post, post.count("u.get(\"id\")") >= 2), (True, True))
check("there is one door each for forget and correct", (src.count('["assist", "notes", "forget"]'), src.count('["assist", "notes", "correct"]')), (1, 1))

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
