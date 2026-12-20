"""TALK LIVE ON THE LIVE VOICE — INWORLD + CLAUDE THROUGH PROOS CONNECT (register MIC-2054, 20 Dec 2026).
Run: python3 tests/talk_live_uses_the_live_voice_through_connect_bench.py

Dave 13:32: "its hard to test anything it cant see my system"; 14:26 "yes" to step 1 — Talk Live (1148–1257: Assist's
own instructions and tools, every tool through Core's ToolRunner) moves onto the live voice: Core asks ProOS Connect for a
short-lived Inworld token (MIC-2051's door) instead of using a provider key on the box (gone since 1347), and hands the
screen the session settings to send. The brain is Claude Haiku 5.5 (Dave 07:41). 1203 stands: the page acts on the words
shown (the service does not answer by itself).

DRIVEN — the real proos/realtime.py; Connect's policy is the box's own cached copy; Connect's token door stood in:
 1. Connect holds the live voice → Talk Live is on for a signed-in person with Assist on Claude; the home and person
    switches still apply; Connect not holding it → still refused (the 1153 pins stand)
 2. the session: Core asks Connect, never a provider with a key; the screen gets Connect's token, the connection servers,
    Inworld's calls address and the session settings — and no key
 3. the settings are Assist's OWN instructions (voice preface + the person, the room, the house rules) and Assist's OWN
    tools for this person, on Claude Haiku 5.5; Inworld's own transcriber; the provider's turn detection that does NOT
    answer by itself (1203); by default the answer comes back as words for the home's own voice (1150)
 4. Connect refuses or cannot be reached → the reason in words, no token
 5. a home whose Assist holds its OWN OpenAI key and whose Connect does not hold the live voice keeps the old road
 6. WIRING (source): the dashboard's browser road connects where Core says, with the connection servers Core gives, sends
    Core's session settings once connected; Core's status route says which voice service it is
 7. (MIC-2054d, Dave 16:06: "all the IOS apps") the APP road: Core also gives the address an app connects to (Inworld's
    WebSocket with a fresh session id); the page hands the app that address and Core's settings, and offers the live voice
    only to an app build that says it can take them ('live2') — an older build keeps its microphone; the Apple app connects
    there with the token, sends the settings on "session created" and opens only once they are confirmed
 8. (MIC-2054d) when Talk Live is not on, Core says why in its log — never a silent microphone
"""
import json
import os
import sys
import tempfile
import time

_D = tempfile.mkdtemp(prefix="proos_tlc_")
os.environ["PROOS_DATA_DIR"] = _D
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
from proos import realtime as RT, assist as A, connectkeys as CK  # noqa: E402

passed = failed = 0


def ok(c, m):
    global passed, failed
    if c:
        passed += 1
        print("  ok  " + m)
    else:
        failed += 1
        print("  FAIL " + m)


def connect_says(ready):
    with open(CK.POLICY_PATH, "w", encoding="utf-8") as fh:
        json.dump({"provider": "anthropic", "model": "claude-opus-5-5", "ready": ready, "read_at": int(time.time())}, fh)


class Runner:
    user = {"id": "u", "name": "Dave", "is_owner": True}

    def __init__(self):
        self.ran = []

    def run(self, name, args):
        self.ran.append((name, args))
        return {"ok": True}


A._active_tools = lambda runner: [{"name": "area_control", "description": "d", "input_schema": {"type": "object"}},
                                  {"name": "health_incidents", "description": "h", "input_schema": {"type": "object"}},
                                  dict(A._MORE_TOOLS)]
A._system_prompt = lambda user, home, where, eng: "DOCTRINE for %s in %s | HOUSE RULES: lamps means lamps" % (
    user.get("name"), (where or {}).get("area_name"))
where = {"area_id": "office", "area_name": "Office", "confidence": "certain"}
CLAUDE = {"provider": "claude", "api_key": CK.CONNECT}
dave = {"id": "u", "name": "Dave"}

# 1 · availability
connect_says({"anthropic": True})
ok(RT.available_for(CLAUDE, dave)[0] is False, "1 · Connect does not hold the live voice → Talk Live off on Claude (1153 pin)")
connect_says({"anthropic": True, "live_voice": True})
ok(RT.available_for(CLAUDE, dave) == (True, ""), "1 · Connect holds the live voice → on for a signed-in person on Claude")
ok(RT.available_for(CLAUDE, {})[0] is False, "1 · nobody signed in → off")
ok(RT.available_for(dict(CLAUDE, realtime_enabled=False), dave)[0] is False
   and RT.available_for(dict(CLAUDE, realtime_off_for=["u"]), dave)[0] is False, "1 · the home and person switches still apply")

# 2 + 3 · the session
MINTS, POSTS = [], []


def mint():
    MINTS.append(1)
    return {"token": "eyJ.LIVE", "expires": "2026-12-20T09:00:00Z",
            "ice_servers": [{"urls": ["stun:stun.example:3478"]}], "calls_url": "https://api.inworld.ai/v1/realtime/calls",
            "model": "anthropic/claude-haiku-5-5"}


def post(url, body, headers):
    POSTS.append(url)
    return {"value": "ek_openai"}


r = RT.new_session(A, CLAUDE, Runner(), Runner.user, "Home", where, post=post, mint=mint)
ok(r.get("ok") and r.get("engine") == "inworld" and r.get("value") == "eyJ.LIVE", "2 · the screen gets Connect's token (%s)" % r.get("engine"))
ok(MINTS and not POSTS, "2 · Core asked Connect — no provider was asked with a key")
ok(r.get("calls_url") == "https://api.inworld.ai/v1/realtime/calls" and r.get("ice_servers") == [{"urls": ["stun:stun.example:3478"]}],
   "2 · the calls address and the connection servers are handed on")
ok(CK.CONNECT not in json.dumps(r) and "sk-" not in json.dumps(r), "2 · no key in what the screen gets")
s = r.get("session") or {}
ok(s.get("type") == "realtime" and s.get("model") == "anthropic/claude-haiku-5-5", "3 · on Claude Haiku 5.5 (%s)" % s.get("model"))
# RE-PINNED with cause MIC-2054f (20 Dec): the live voice is Assist's front desk — the front-desk line, then Assist's own
ok(s.get("instructions") == RT.FRONT_DESK_LINE + RT.instructions(A, Runner.user, "Home", where)
   and "DOCTRINE for Dave in Office" in s["instructions"] and s["instructions"].startswith("YOU ARE THE FRONT DESK"),
   "3 · Assist's OWN instructions for this person and room, under the voice preface")
names = [t["name"] for t in s.get("tools") or []]
# RE-PINNED with cause MIC-2054f (20 Dec): the front desk's tools (this person's own, the kit) + ask_assist
ok(names == [t["name"] for t in RT.front_desk_tools(A, Runner())] and "area_control" in names
   and A._MORE_TOOLS["name"] not in names, "3 · Assist's OWN tools for this person (the deferred door left out) (%s)" % names)
inp = ((s.get("audio") or {}).get("input") or {})
ok((inp.get("transcription") or {}).get("model") == "inworld/inworld-stt-1", "3 · Inworld's own transcriber")
td = inp.get("turn_detection") or {}
ok(td.get("type") == "server_vad" and td.get("create_response") is False and td.get("interrupt_response") is True,
   "3 · the service hears the turn but does not answer by itself — the page acts on the words shown (1203)")
ok(s.get("output_modalities") == ["text"] and r.get("voice") == "ryan", "3 · by default the answer comes back as words for the home's own voice (1150)")
r2 = RT.new_session(A, CLAUDE, Runner(), Runner.user, "Home", where, post=post, mint=mint, voice="provider")
ok("audio" in (r2.get("session") or {}).get("output_modalities", []), "3 · voice=provider → the service speaks")
ok(r.get("tools") == len(names) and isinstance(r.get("vad"), dict) and r["vad"]["normal"]["create_response"] is False,
   "3 · the tool count and the two hearing settings (1174) as before")

# 4 · Connect refuses
r = RT.new_session(A, CLAUDE, Runner(), Runner.user, "Home", where, post=post,
                   mint=lambda: {"error": "the live voice (Inworld) key is not set up on ProOS Connect yet"})
ok("error" in r and "Connect" in r["error"] and "value" not in r, "4 · Connect refuses → said in words, no token (%s)" % r.get("error"))


def boom():
    raise OSError("network down")


r = RT.new_session(A, CLAUDE, Runner(), Runner.user, "Home", where, post=post, mint=boom)
ok("error" in r and "value" not in r, "4 · Connect unreachable → said in words, no token")

# 5 · the old road, unchanged, for a home with its own OpenAI key and no live voice on Connect
connect_says({})
r = RT.new_session(A, {"provider": "openai", "api_key": "sk-home"}, Runner(), Runner.user, "Home", where, post=post, mint=mint)
ok(POSTS and POSTS[-1] == RT.CLIENT_SECRETS and r.get("value") == "ek_openai" and r.get("engine") != "inworld",
   "5 · own OpenAI key, Connect without the live voice → the provider's own road as before")

# 6 · WIRING (source)
dash = open(os.path.join(ROOT, "apps", "dashboard.html"), encoding="utf-8").read()
dep = open(os.path.join(ROOT, "..", "deploy", "dashboard.html"), encoding="utf-8").read()
ok(dash == dep, "6 · core/apps and deploy dashboards are the same file")
ok("s.calls_url" in dash and "iceServers:s.ice_servers" in dash, "6 · the browser road connects where Core says, with its connection servers")
ok("type:'session.update', session:s.session" in dash, "6 · and sends Core's session settings once connected")
srv = open(os.path.join(ROOT, "server.py"), encoding="utf-8").read()
ok('"engine": _rts.engine(' in srv, "6 · Core's status route says which voice service it is")

# 7 · the app road
connect_says({"anthropic": True, "live_voice": True})
r7 = RT.new_session(A, CLAUDE, Runner(), Runner.user, "Home", where, post=post, mint=mint)
r8 = RT.new_session(A, CLAUDE, Runner(), Runner.user, "Home", where, post=post, mint=mint)
ws = r7.get("ws_url") or ""
ok(ws.startswith("wss://api.inworld.ai/api/v1/realtime/session?key=") and ws.endswith("&protocol=realtime"),
   "7 · Core gives the app Inworld's WebSocket address (%s)" % ws[:70])
ok(ws != (r8.get("ws_url") or ""), "7 · a fresh session id each time")
ok("url:s.ws_url" in dash and "session:s.session" in dash, "7 · the page hands the app the address and Core's settings")
ok("_lvTakesLive2()" in dash and "indexOf('live2')" in dash, "7 · the live voice is offered only to an app build that can take it ('live2')")
app = open(os.path.join(ROOT, "..", "appshell", "src", "ContainerView.swift"), encoding="utf-8").read()
# RE-PINNED with cause MIC-2054m (20 Dec): the app also says 'live3' (it plays the streaming voice); 'live2' stays
ok("window._proosAppCaps=['live','live2','live3'];" in app, "7 · the Apple app says it can take it")
ok('o["url"] as? String' in app and 'o["session"]' in app, "7 · the Apple app reads the address and the settings")
ok('"session.update"' in app, "7 · the Apple app sends the settings itself")
ok("sessionJSON" in app and 'type == "session.created"' in app and "configured" in app,
   "7 · it sends them on 'session created' and opens only once they are confirmed")
# 8 · the reason, logged
ok("[assist] Talk Live did not start for %s: %s" in srv, "8 · Core logs why Talk Live did not start")

print("\n%d checks passed, %d failed" % (passed, failed))
sys.exit(1 if failed else 0)
