"""
A conversation survives a Core restart — run: python3 tests/assist_sessions_persist_bench.py

12 Sep 2026 (register 426). _SESSIONS lived only in memory, so every Core
restart dropped every thread — and every ProOS build Dave uploads restarts
Core. A homeowner mid-conversation lost it without a word. The window is
now written to /data on every turn and read back at import.

What this holds: the round trip is exact (tool blocks included, both
provider shapes), the key survives (user id + session), a bad file is an
empty start rather than a crash, and factory reset removes it.
"""
import os
import sys
import json
import tempfile
import importlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from proos import assist                                        # noqa: E402

PASS, FAIL = 0, []


def check(name, cond):
    global PASS
    if cond:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name)


tmp = tempfile.mkdtemp()
assist._SESS_PATH = os.path.join(tmp, "assist_sessions.json")
assist._SESSIONS.clear()

# a Claude-shaped thread with a tool call, and an OpenAI-shaped one
claude_thread = [
    {"role": "user", "content": "mute the office"},
    {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "room_status",
                                      "input": {"room": "office"}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "{}"}]},
    {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
]
openai_thread = [
    {"role": "user", "content": "what's playing"},
    {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function",
                                                            "function": {"name": "room_status", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    {"role": "assistant", "content": "Triple M."},
]
with assist._LOCK:
    assist._SESSIONS[("u1", "default")] = claude_thread
    assist._SESSIONS[("u2", "ipad")] = openai_thread
    assist._sess_save()

check("the file is written", os.path.exists(assist._SESS_PATH))
raw = json.load(open(assist._SESS_PATH))
check("…keyed by user id AND session, so two people's threads never merge",
      # RE-PINNED, register 1755 (8 Dec 2026): the file now also carries ONE extra entry, the time each conversation
      # was last used ("__last_used__"). The rule is unchanged and still read: two conversations, each keyed by both.
      len([k for k in raw if k != "__last_used__"]) == 2 and all("\x1f" in k for k in raw if k != "__last_used__"))

# "restart": forget everything in memory, load from disk
assist._SESSIONS.clear()
loaded = assist._sess_load()
check("after a restart the threads come back", set(loaded) == {("u1", "default"), ("u2", "ipad")})
check("…byte-for-byte, tool blocks included (Claude shape)", loaded[("u1", "default")] == claude_thread)
check("…and the OpenAI shape too", loaded[("u2", "ipad")] == openai_thread)

# a loaded thread must still pass the orphan-safe trim
check("a restored thread trims cleanly",
      assist._safe_trim(loaded[("u1", "default")], assist._MAX_TURNS)[0]["role"] == "user")

# a bad file is an empty start, never a crash
with open(assist._SESS_PATH, "w") as fh:
    fh.write("{not json")
check("a corrupt file loads as empty rather than raising", assist._sess_load() == {})
with open(assist._SESS_PATH, "w") as fh:
    json.dump({"no-separator": [1], "u3\x1fs": "not a list"}, fh)
check("…and rows of the wrong shape are skipped", assist._sess_load() == {})

# factory reset removes it with the rest
with open(assist._SESS_PATH, "w") as fh:
    fh.write("{}")
assist._CFG_PATH = os.path.join(tmp, "assist.json")
assist._MEM_PATH = os.path.join(tmp, "assist_memory.json")
assist.clear_data()
check("factory reset removes the sessions file", not os.path.exists(assist._SESS_PATH))

# and the save is wired into the chat path, under the lock
SRC = open(os.path.join(os.path.dirname(__file__), "..", "proos", "assist.py"), encoding="utf-8").read()
check("every turn saves — the write sits beside the in-memory store, under the lock",
      # RE-PINNED, register 1755: the store is now written through _sess_put, which also stamps the time. Same place,
      # same lock, the save still on the very next line.
      "_sess_put(key, _safe_trim(full, _MAX_TURNS))\n        _sess_save()" in SRC)
check("the file is loaded once at import", "_SESSIONS.update(_sess_load())" in SRC)

print(f"\n{PASS} checks passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
