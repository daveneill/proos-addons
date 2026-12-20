"""REGISTER MIC-2054f — TALK LIVE IS A FRONT DESK; ASSIST DOES THE THINKING (Dave 20 Dec 16:53–16:54: "this cant be the
first time this has been setup ? how is it suppoesed to work ?" → "yes i just dont want to test this needs to work like
your app does").

Seen 16:51 (iPad): the live voice refused "Is there any issues?" — the request was 128,240 tokens, because Talk Live was
handed the whole of Assist (every tool set, the platform's 77 tools). The standard design (OpenAI's Chat-Supervisor,
read 20 Dec): the voice model handles everyday things itself and hands anything needing thought or the big tool sets to
the text agent — here, typed Assist, unchanged. On the live voice (Connect) the session now holds a small kit plus
ask_assist, which Core answers with a typed Assist turn. ChatGPT's own road is unchanged.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import realtime as RT   # noqa: E402

passed = failed = 0


def ok(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print("  ok  ", label)
    else:
        failed += 1
        print("  FAIL", label)


KIT = ("area_control device_control room_on room_off room_activity room_activities room_volume room_media room_status "
       "rooms_overview home_status scene_apply scenes_list music_search_play music_play lock_control locks_status "
       "security_status cameras_status weather").split()

# A fake Assist holding the kit, the heavy ProOS tools and 77 big platform tools — the shape that made 128k.
BIG = {"type": "object", "properties": {"x%d" % i: {"type": "string", "description": "y" * 300} for i in range(10)}}
_tools = [{"name": n, "description": "d", "input_schema": {"type": "object", "properties": {}}} for n in KIT]
_tools += [{"name": n, "description": "heavy", "input_schema": BIG}
           for n in ("incident_fix", "health_incidents", "automation_create", "knowledge_write", "device_recover")]
_tools += [{"name": "ha_tool_%d" % i, "description": "platform", "input_schema": BIG} for i in range(77)]


class FakeAssist:
    _MORE_TOOLS = {"name": "more_tools"}

    @staticmethod
    def _active_tools(runner):
        return list(_tools) + [{"name": "more_tools", "description": "", "input_schema": {}}]

    @staticmethod
    def _web_on(cfg):
        return True

    @staticmethod
    def load_config():
        return {}

    @staticmethod
    def _platform_first(user):
        return False

    @staticmethod
    def _system_prompt(user, home, where, flag):
        return "ASSIST'S OWN INSTRUCTIONS"


class Runner:
    pass


ok(hasattr(RT, "FRONT_DESK") and set(KIT) <= set(RT.FRONT_DESK), "1 · the front desk kit is named in realtime.py")
ok(getattr(RT, "ASK_TOOL", {}).get("name") == "ask_assist"
   and "request" in json.dumps(RT.ASK_TOOL.get("parameters") or {}), "2 · ask_assist exists and takes the request")

fd = RT.front_desk_tools(FakeAssist, Runner()) if hasattr(RT, "front_desk_tools") else []
names = {t.get("name") for t in fd}
ok("ask_assist" in names and "web_search" in names and set(KIT) <= names,
   "3 · the live voice holds the kit, web_search and ask_assist")
ok(not any(n.startswith("ha_tool_") or n in ("incident_fix", "health_incidents", "more_tools") for n in names),
   "4 · the platform's tools and the heavy sets stay with Assist")
full = len(json.dumps(RT.tools(FakeAssist, Runner())))
ok(fd and len(json.dumps(fd)) < full / 5, "5 · the live voice's tools are a fraction of the whole (%d vs %d chars)"
   % (len(json.dumps(fd)), full))

got = RT.live_session(FakeAssist, {}, Runner(), {"id": "u", "name": "Dave"}, "Home", {},
                      mint=lambda: {"token": "t", "expires": "e"})
st = {t.get("name") for t in (got.get("session") or {}).get("tools") or []}
ok(got.get("ok") and st == names, "6 · the live session is opened with the front desk, not the whole of Assist")
ins = (got.get("session") or {}).get("instructions") or ""
ok("ask_assist" in ins and "Let me check" in ins and "ASSIST'S OWN INSTRUCTIONS" in ins,
   "7 · the live voice is told when to hand over, to say 'Let me check' first, and keeps Assist's instructions")

src = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
i = src.find('if b.get("name") == "ask_assist"')
seg = src[i:i + 2500]
ok(i > 0 and "_assist.chat(" in seg and "talklive-" in seg and "_speak_plain(" in seg,
   "8 · Core answers ask_assist with a typed Assist turn (its own session per person), spoken plain")
j = src.find('if parts in (["assist", "realtime", "session"], ["assist", "realtime", "tool"]):')
ok(0 < j < i, "9 · ask_assist is answered inside the Talk Live tool route (same sign-in, same person)")

rs = open(os.path.join(HERE, "..", "proos", "realtime.py"), encoding="utf-8").read()
ns = rs[rs.find("def new_session"):]
ok("tl = tools(assist_mod, runner)" in ns, "10 · ChatGPT's road is unchanged (still the whole of Assist)")

print("%d checks passed, %d failed" % (passed, failed))
sys.exit(1 if failed else 0)
