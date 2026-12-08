"""Assist has its memory in its hands on the platform road — run: python3 tests/assist_has_its_memory_on_the_platform_road_bench.py

Register 1754 (stage 2 of the plan in 1753). Dave, 8 Dec 2026 17:26: "all of them can remember discussions that I have had
with them in the past and reference these in current conversations why cant assist be the same"; 17:46, to stages 1 and 2
of the plan: "Yes approved".
READ ON HIS BOX (stage 1): five logins, about 900 conversations kept and still being kept — and ONE remembered fact, two
house rules, nothing learned. Since 9 Nov (1267, platform first) a person holding the platform's tools is offered only ten
of ProOS's own tools, and none of the memory tools is among them: Assist is shown what it remembered before, and can
neither remember anything new, nor look up a past conversation, nor read or write what the house has learned. Memory is
something the platform does not do — exactly what Assist is there to add.
NOW the six are kept on that road: memory_get, memory_set, history_search, knowledge_search, knowledge_read, knowledge_write.

DRIVEN: Assist's real tool list on the first round for a person holding the platform's tools, and the real tools run.
"""
import os
import sys
import tempfile

os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_mem_road_")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import assist as A                                    # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


PLATFORM = [{"name": "ha_search", "description": "find", "input_schema": {}, "read_only": True},
            {"name": "ha_call_service", "description": "act", "input_schema": {}, "read_only": False}]
MEMORY = ["history_search", "knowledge_read", "knowledge_search", "knowledge_write", "memory_get", "memory_set"]


def runner(user):
    r = object.__new__(A.ToolRunner)
    r.user, r.ma, r.actions, r.trace, r.project = user, None, [], [], None
    r.home_domains = lambda: {"light", "media_player"}
    r._mcp_list = lambda: list(PLATFORM)
    r.opened_tools = set()
    r.awareness = {}
    return r


DEV = {"id": "dev1", "name": "Dev", "is_owner": True, "is_admin": True}
r = runner(DEV)
got = [t["name"] for t in A._active_tools(r)]
check("a person holding the platform's tools is on the platform road (the platform's tools from the first word)", "ha_call_service" in got, True)
check("…and now holds the six memory tools on the first round, with no door to open first", [m for m in MEMORY if m not in got], [])
check("…beside the ten already kept, and nothing else of ProOS's", sorted(t for t in got if not t.startswith("ha_")),
      sorted(MEMORY + ["activity_rewrite", "activity_test", "app_launch", "app_shortcut_create", "music_search_play", "room_activities",
                       "room_activity", "room_off", "rooms_overview", "scene_dashboard"]))

# the tools themselves, run on this road
try:
    r.t_memory_set({"fact": "likes the Office at 21 degrees"})
    ctx = A._system_context(DEV, None)
except Exception as e:                                           # noqa: BLE001
    ctx = "ERR %s" % e
check("REMEMBER: told a thing, it is in front of Assist on the next turn", "likes the Office at 21 degrees" in ctx, True)
try:
    r.t_memory_set({"fact": "likes the Office at 21 degrees", "forget": True})
    ctx2 = A._system_context(DEV, None)
except Exception as e:                                           # noqa: BLE001
    ctx2 = "likes the Office at 21 degrees ERR %s" % e
check("FORGET: asked to forget it, it is gone", "likes the Office at 21 degrees" in ctx2, False)
A._hist_append(DEV, "s1", "what did we decide about the garage door sensor", "You decided to leave it on the side door.")
try:
    hs = r.t_history_search({"query": "garage door sensor"})
except Exception as e:                                           # noqa: BLE001
    hs = {"error": str(e)}
check("PAST CONVERSATIONS: a thing said before is found, with what was answered", "side door" in str(hs), True)
OTHER = runner({"id": "someone_else", "name": "Other", "is_owner": True, "is_admin": True})
try:
    ho = OTHER.t_history_search({"query": "garage door sensor"})
except Exception as e:                                           # noqa: BLE001
    ho = {"error": str(e)}
# RE-PINNED, register 1763 (Dave 9 Dec 2026: "this needs to be exactly the same as the conversations on iPads or mobiles" — one
# memory for the home). This check held the per-person wall his ruling took down; it now holds what he asked for.
check("…and it is the home's: somebody else's search finds it too", "side door" in str(ho), True)
try:
    ks = r.t_knowledge_search({"query": "awareness"})
    kok = isinstance(ks, (dict, list, str))
except Exception as e:                                           # noqa: BLE001
    kok = "ERR %s" % e
check("WHAT THE HOUSE HAS LEARNED: the search answers (never an error)", kok, True)

src = open(os.path.join(HERE, "..", "proos", "assist.py"), encoding="utf-8").read()
check("the sheet is untouched: the four agreed lines, nothing about memory added (the tools carry their own words)",
      ("memory" in A._platform_first_doctrine(DEV, "Home").lower(), "READ, WRITE, RUN, READ BACK, FIX, RUN AGAIN" in A._platform_first_doctrine(DEV, "Home")), (False, True))

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
