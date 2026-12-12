"""THE EVERYDAY MODEL ANSWERS, AND HANDS UP WHAT IT SHOULDN'T — register 1946 (12 Dec 2026).  DRIVEN.
Run: python3 tests/everyday_model_answers_and_hands_up_bench.py

Dave 12 Dec 11:48: Assist must do the common things ultra fast and only use the big AI when the request is complex;
11:51 (ProOS Connect: Installer Jobs = Opus, Everyday Questions = Haiku) "we are already doing the 2 levels"; 12:06
"okay as long as you confirm this has not already been done". READ (1945): _route_model sent the small model only a
turn of 40 characters or fewer with no question — every question went to the big model, so "Everyday Questions" hardly
ever answered anything. NOW, on the Claude road: when an everyday model is set, a person's turn starts on it; it answers
itself, or hands the job up and the installer model carries on the SAME turn with the whole conversation.

 1. a person's turn starts on the everyday model, which is offered the hand-up
 2. it answers by itself: one round, the big model never called
 3. it hands up: that round is neither run nor stored; the next round is the installer model, without the hand-up
 4. a hand-up asked for beside another tool runs neither — nothing half-done on the small model's say
 5. Health's own turns (the engine) are installer jobs: the big model from the first round, no hand-up
 6. no everyday model set: the big model for everything and no hand-up (unchanged)
 7. the cost ledger puts each model's rounds on its own line
"""
import os
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_everyday_")

from proos import assist  # noqa: E402
from proos import aiusage  # noqa: E402

PASS, FAIL = 0, []
MAIN, FAST = "claude-opus-5-5", "claude-haiku-5-5"


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  %s  wanted %r got %r" % (name, want, got))


class Runner:
    def __init__(self, engine=False):
        self.user = {"id": "dave", **({"engine": True} if engine else {})}
        self.ran = []

    def run(self, name, args):
        self.ran.append(name)
        return {"state": "on"}


def drive(rounds, fast=FAST, engine=False, said="any issues?"):
    seq, seen = list(rounds), []

    def provider(url, payload, headers, on_text=None):
        seen.append({"model": payload.get("model"),
                     "tools": [t.get("name") for t in payload.get("tools") or []],
                     "n": len(payload.get("messages") or [])})
        return seq.pop(0)

    real = (assist._http_stream_claude, assist._claude_tools, assist._claude_system)
    assist._http_stream_claude = provider
    assist._claude_tools = lambda r: [{"name": "ha_get_state", "description": "", "input_schema": {"type": "object"}}]
    assist._claude_system = lambda d, c: "sys"
    r = Runner(engine)
    try:
        reply, msgs = assist._chat_claude({"model": MAIN, "fast_model": fast, "api_key": "k"}, "doc", "ctx",
                                          [{"role": "user", "content": said}], r)
    finally:
        assist._http_stream_claude, assist._claude_tools, assist._claude_system = real
    return reply, msgs, seen, r


U = {"input_tokens": 100, "output_tokens": 10}
ANSWER = {"content": [{"type": "text", "text": "All good — nothing needs you."}], "stop_reason": "end_turn", "usage": U}
HANDUP = {"content": [{"type": "tool_use", "id": "h1", "name": assist.HAND_UP, "input": {}}],
          "stop_reason": "tool_use", "usage": U}
BOTH = {"content": [{"type": "tool_use", "id": "a1", "name": "ha_get_state", "input": {}},
                    {"type": "tool_use", "id": "h2", "name": assist.HAND_UP, "input": {}}],
        "stop_reason": "tool_use", "usage": U}
BIG = {"content": [{"type": "text", "text": "The Family Room TV isn't answering; I'll power cycle it."}],
       "stop_reason": "end_turn", "usage": U}

reply, msgs, seen, r = drive([ANSWER])
check("1 · a person's turn starts on the everyday model", seen[0]["model"], FAST)
check("1 · …which is offered the hand-up", assist.HAND_UP in seen[0]["tools"])
check("2 · it answers by itself — one round, the big model never called", (len(seen), reply), (1, "All good — nothing needs you."))

reply, msgs, seen, r = drive([HANDUP, BIG], said="the family room tv won't turn on, can you fix it")
check("3 · after a hand-up the next round is the installer model", [s["model"] for s in seen], [FAST, MAIN])
check("3 · …the installer model is not offered the hand-up", assist.HAND_UP in seen[1]["tools"], False)
check("3 · …the hand-up round is not stored (the big model sees the same conversation)", seen[1]["n"], seen[0]["n"])
check("3 · …and the reply is the installer model's", reply, BIG["content"][0]["text"])
check("3 · …nothing about the hand-up is kept in the session",
      any(assist.HAND_UP in str(m) for m in msgs), False)

reply, msgs, seen, r = drive([BOTH, BIG])
check("4 · a hand-up beside another tool runs neither", r.ran, [])
check("4 · …and the installer model carries on", [s["model"] for s in seen], [FAST, MAIN])

reply, msgs, seen, r = drive([BIG], engine=True)
check("5 · Health's own turns start on the installer model, with no hand-up",
      (seen[0]["model"], assist.HAND_UP in seen[0]["tools"]), (MAIN, False))

reply, msgs, seen, r = drive([BIG], fast="")
check("6 · no everyday model set: the big model, no hand-up (unchanged)",
      (seen[0]["model"], assist.HAND_UP in seen[0]["tools"]), (MAIN, False))

aiusage.clear()
drive([HANDUP, BIG])
d = (aiusage._load().get(aiusage._day()) or {})
check("7 · the ledger puts each model's rounds on its own line",
      ((d.get("assist:" + FAST) or {}).get("responses"), (d.get("assist:" + MAIN) or {}).get("responses")), (1, 1))

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)) + ("  " + repr(FAIL) if FAIL else ""))
sys.exit(1 if FAIL else 0)
