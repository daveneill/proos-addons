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

# MIC-2054g — Inworld's providerData.auto_tool_response defaults to true (Inworld starts the reply after a tool answer;
# the client must NOT send response.create). The app and page answer the OpenAI way (they send response.create), so the
# rig saw every reply cancelled "superseded" (20 Dec 17:45). The live session turns it off: the OpenAI behaviour.
ok(((got.get("session") or {}).get("providerData") or {}).get("auto_tool_response") is False,
   "11 · the live session asks for OpenAI's tool behaviour (auto_tool_response false) — the app sends response.create")

# MIC-2054g — rig 18:03: "Is there any issues?" was answered from home_status (which sees no faults) instead of Assist.
ok("issues" in RT.FRONT_DESK_LINE and "never home_status" in RT.FRONT_DESK_LINE
   and "issues" in RT.ASK_TOOL["description"] and "faults" in RT.ASK_TOOL["description"],
   "12 · any question about issues, faults or something wrong goes to Assist, never to the house summary")

# MIC-2054h — rig 18:04: Assist asked "Want me to try reconnecting the Bedroom TV?" and the VOICE answered it itself
# ("Yes, go ahead and try reconnecting the Bedroom TV.") — a yes the person never said. Only the person's own words may
# carry a yes into Assist: Core checks the words it heard (the caption the app sends), and the voice is told to ask.
from proos import assist as REAL_A   # noqa: E402
ok(hasattr(RT, "handover_text"), "13 · Core has one gate for what the voice hands to Assist")
if hasattr(RT, "handover_text"):
    t, e = RT.handover_text(REAL_A, "Yes, go ahead and try reconnecting the Bedroom TV.", "Can you try and fix the bedroom TV?")
    ok(e and not t, "13 · a yes the person did not say is refused (%s)" % (e or t))
    t, e = RT.handover_text(REAL_A, "Yes, go ahead and reconnect it.", "yes please")
    ok(t and not e, "13 · the person's own yes goes through")
    # rig 18:05: the person said "Yes please." and the voice handed over "Dave said yes: please try reconnecting…" —
    # not a plain yes, so Assist would ask again (the 1213 loop). The person's own yes goes over in their own words.
    t, e = RT.handover_text(REAL_A, "Dave said yes: please try reconnecting the Bedroom TV.", "Yes please.")
    ok(t == "Yes please." and not e, "13 · the person's own yes is handed over in their own words (%s)" % t)
    t, e = RT.handover_text(REAL_A, "Is there any issues?", "Is there any issues?")
    ok(t == "Is there any issues?" and not e, "13 · an ordinary request goes through as asked")
ok("never answer" in RT.FRONT_DESK_LINE and "ask the person" in RT.FRONT_DESK_LINE,
   "14 · the voice puts Assist's questions to the person and never answers them itself")

# MIC-2054i — SEEN on Dave's box 20:04: "the weather" went web_search (OpenAI only → error) then ask_assist (14.8 s).
# On his box Assist is platform-first (1267): _active_tools keeps only a handful of ProOS's tools and drops weather,
# locks, cameras, alarm (_MIRROR_DUPLICATES) for the platform's own — which the voice does not hold. The front desk is
# now built from ProOS's own tools for THIS home and person (the gates only: pro, engine, domain).
class PlatformFirst(FakeAssist):
    TOOLS = [{"name": n, "description": "d", "input_schema": {"type": "object", "properties": {}}} for n in KIT]
    _TOOL_GATES = {"weather": {"domain": "weather"}, "lock_control": {"domain": "lock"},
                   "locks_status": {"domain": "lock"}, "incident_fix": {"pro": True}}

    @staticmethod
    def _active_tools(runner):
        return [{"name": "rooms_overview", "description": "d", "input_schema": {}},
                {"name": "ha_tool_1", "description": "platform", "input_schema": BIG}]

    @staticmethod
    def _is_pro(user):
        return False

    @staticmethod
    def _is_home(user):
        return True


class HomeRunner:
    user = {"id": "u", "name": "Dave"}
    ma = None

    @staticmethod
    def home_domains():
        return {"weather", "light", "media_player"}


pf = {t["name"] for t in RT.front_desk_tools(PlatformFirst, HomeRunner())}
ok({"weather", "room_status", "device_control", "room_media", "music_search_play"} <= pf,
   "15 · on a platform-first box the voice still holds ProOS's own everyday tools, weather included (%s)" % sorted(pf))
ok(not ({"lock_control", "locks_status"} & pf) and not any(n.startswith("ha_tool") for n in pf),
   "16 · a home with no locks gets no lock tools; the platform's tools stay with Assist")
ok("weather" in RT.allowed_names(PlatformFirst, HomeRunner()),
   "17 · Core's tool route lets the voice run what it was given (weather)")


class ClaudeAssist(FakeAssist):
    @staticmethod
    def _web_tool_claude(runner):
        return {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}


sent = {}


def fake_post(url, body, hdr):
    sent.update(url=url, body=body)
    return {"content": [{"type": "server_tool_use", "name": "web_search"},
                        {"type": "web_search_tool_result", "content": [{"type": "web_search_result",
                                                                         "url": "https://bom.gov.au", "title": "BOM"}]},
                        {"type": "text", "text": "Tomorrow in Melbourne: 27 degrees and sunny."}]}


w = RT.web_lookup(ClaudeAssist, {"provider": "claude", "api_key": "k"}, HomeRunner(), "weather tomorrow", post=fake_post)
ok("anthropic.com" in sent.get("url", "") and "haiku" in str((sent.get("body") or {}).get("model"))
   and any(t.get("type") == "web_search_20250305" for t in (sent.get("body") or {}).get("tools") or []),
   "18 · on a Claude home the voice's web search is Claude's own search, on the fast model")
ok(w.get("answer") == "Tomorrow in Melbourne: 27 degrees and sunny." and w.get("sources"),
   "18 · …and it answers with what was found (%s)" % (w.get("answer") or w.get("error")))

# MIC-2054i — the box says what the voice holds: my rig built its own list and missed the box's (owned). Every live
# session opened is logged with its tools and size, so it is read on the box, not assumed.
rsrc = open(os.path.join(HERE, "..", "proos", "realtime.py"), encoding="utf-8").read()
ok("[assist] Talk Live opened for %s: %d tools (%s), %d chars" in rsrc,
   "19 · each live session logs, on the box, the tools the voice holds and the session's size")

src = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
i = src.find('if b.get("name") == "ask_assist"')
# RE-PINNED with cause MIC-2054j (20 Dec): the hand-off moved into _talklive_ask so the box's own test runs the same one
k = src.find("def _talklive_ask(")
seg = src[k:k + 2500]
ok(i > 0 and k > 0 and "_talklive_ask(uinfo" in src[i:i + 400] and "_assist.chat(" in seg and "talklive-" in seg
   and "_speak_plain(" in seg and "handover_text(" in seg,
   "8 · Core answers ask_assist with a typed Assist turn (its own session per person), spoken plain")
j = src.find('if parts in (["assist", "realtime", "session"], ["assist", "realtime", "tool"]):')
ok(0 < j < i, "9 · ask_assist is answered inside the Talk Live tool route (same sign-in, same person)")

# MIC-2054j — TALK LIVE TESTS ITSELF ON THE BOX (Dave 20:31 "you do all the testing"). A scripted live voice:
class FakeSock:
    def __init__(self, url, headers):
        self.sent = []
        self.q = [{"type": "session.created"}, {"type": "session.updated"},
                  {"type": "response.function_call_arguments.delta"},
                  {"type": "response.function_call_arguments.done", "name": "weather", "arguments": "{}", "call_id": "c1"},
                  {"type": "response.done", "response": {"status": "completed"}},
                  {"type": "response.output_text.delta", "delta": "Sunny"},
                  {"type": "response.output_text.done", "text": "Sunny and 27 tomorrow."},
                  {"type": "response.done", "response": {"status": "completed"}}]
        FakeSock.last = self

    def send(self, o):
        self.sent.append(o)

    def recv(self, timeout=60):
        return self.q.pop(0)

    def close(self):
        pass


ran = []
lines = []
res = RT.selftest({"ok": True, "session": {"tools": [{"name": "weather"}], "audio": {"input": {"turn_detection": {"x": 1}}}},
                   "ws_url": "wss://x/y", "value": "t"},
                  lambda n, a, h: ran.append((n, h)) or {"tomorrow": "sunny 27"}, questions=("What's the weather?",),
                  socket_factory=FakeSock, log=lines.append)
sent = FakeSock.last.sent
ok(sent and sent[0]["type"] == "session.update" and sent[0]["session"]["audio"]["input"]["turn_detection"] is None,
   "20 · the box's test opens Talk Live with Core's own session settings (words as text, so no turn detection)")
ok(ran == [("weather", "What's the weather?")] and any(o.get("item", {}).get("type") == "function_call_output" for o in sent),
   "20 · …runs the tool the voice chose through Core's own road and hands the answer back")
ok(res and res[0]["said"] == "Sunny and 27 tomorrow." and res[0]["first_word_s"] is not None
   and any("TALK LIVE TEST" in l and "weather" in l for l in lines),
   "20 · …and logs what was asked, the tool, the times and what was said")
fr = RT.LiveSocket.frame("hi")
ok(fr[0] == 0x81 and fr[1] == 0x82 and bytes(b ^ fr[2:6][i % 4] for i, b in enumerate(fr[6:])) == b"hi",
   "21 · the box's own WebSocket client frames text as the standard asks (masked)")
# MIC-2054k — THE HEARING AND THE SPEAKING, MEASURED ON THE BOX: the question is spoken by the home's own voice as 24 kHz
# audio and streamed in real time into the live voice with the app's own turn detection; the clock starts when the
# speech ends. Measured: the service's "you stopped" (speech_stopped), the caption, the first sentence, and the home's
# voice making that sentence — "you stop talking → first sound".
class VoiceSock(FakeSock):
    def __init__(self, url, headers):
        FakeSock.__init__(self, url, headers)
        self.q = [{"type": "session.created"}, {"type": "session.updated"}]
        self.after_audio = [{"type": "input_audio_buffer.speech_started"}, {"type": "input_audio_buffer.speech_stopped"},
                            {"type": "conversation.item.input_audio_transcription.completed",
                             "transcript": "What's the weather tomorrow?"}]
        self.after_create = [{"type": "response.output_text.delta", "delta": "Sunny and 27. "},
                             {"type": "response.output_text.done", "text": "Sunny and 27. Light wind."},
                             {"type": "response.done", "response": {"status": "completed"}}]

    def send(self, o):
        self.sent.append(o)
        if o.get("type") == "input_audio_buffer.append" and self.after_audio:
            self.q.extend(self.after_audio)
            self.after_audio = []
        if o.get("type") == "response.create":
            self.q.extend(self.after_create)

    def recv(self, timeout=60):
        if not self.q:
            raise TimeoutError("quiet")
        return self.q.pop(0)


spoken = []
vlines = []
vres = RT.selftest_voice({"ok": True, "session": {"tools": [], "audio": {"input": {"turn_detection": {"type": "server_vad"}}}},
                          "ws_url": "wss://x/y", "value": "t"},
                         lambda n, a, h: {}, lambda text: b"\x00\x00" * 4800,
                         lambda text: spoken.append(text) or 0.4, questions=("What's the weather tomorrow?",),
                         socket_factory=VoiceSock, log=vlines.append, pace=0) if hasattr(RT, "selftest_voice") else []
vs = VoiceSock.last.sent if hasattr(VoiceSock, "last") else []
ok(vs and vs[0]["type"] == "session.update" and vs[0]["session"]["audio"]["input"]["turn_detection"] == {"type": "server_vad"}
   and any(o.get("type") == "input_audio_buffer.append" for o in vs),
   "23 · the voice test streams the spoken question with the app's own turn detection")
ok(vres and vres[0].get("heard") == "What's the weather tomorrow?" and vres[0].get("stopped_s") is not None
   and vres[0].get("first_sentence") == "Sunny and 27." and spoken == ["Sunny and 27."]
   and vres[0].get("first_sound_s") is not None and any("TALK LIVE VOICE TEST" in l for l in vlines),
   "23 · …and measures what it heard, when it knew you stopped, the first sentence and the first sound")
# MIC-2054l — Dave 21:55 chose "Inworld streaming voice": the service speaks as it writes. Inworld's WebSocket page sets
# the voice under audio.output (model, voice — its example "Dennis"; format {type, rate}) but documents no per-chunk event
# for the main answer's audio, so the box's test RECORDS what arrives (every event type) and when the first audio came.
ps = RT.live_session(FakeAssist, {}, Runner(), {"id": "u", "name": "Dave"}, "Home", {}, voice="provider",
                     mint=lambda: {"token": "t", "expires": "e"})
pa = ((ps.get("session") or {}).get("audio") or {}).get("output") or {}
ok("audio" in ((ps.get("session") or {}).get("output_modalities") or []) and pa.get("model") == "inworld-tts-2"
   and pa.get("voice") and (pa.get("format") or {}).get("rate") == 24000,
   "25 · the streaming voice: audio out, Inworld's voice model and a named voice, 24 kHz")


class AudioSock(VoiceSock):
    def __init__(self, url, headers):
        VoiceSock.__init__(self, url, headers)
        self.after_create = [{"type": "response.output_audio.delta", "delta": "AAAA"},
                             {"type": "response.output_audio_transcript.delta", "delta": "Sunny and 27. "},
                             {"type": "response.output_audio_transcript.done", "transcript": "Sunny and 27."},
                             {"type": "response.done", "response": {"status": "completed"}}]


AudioSock.last = None
alines = []
ares = RT.selftest_voice({"ok": True, "session": {"tools": [], "output_modalities": ["audio", "text"],
                                                  "audio": {"input": {"turn_detection": {"type": "server_vad"}}}},
                          "ws_url": "wss://x/y", "value": "t"},
                         lambda n, a, h: {}, lambda text: b"\x00\x00" * 4800, lambda text: 9.9,
                         questions=("What's the weather tomorrow?",), socket_factory=AudioSock, log=alines.append, pace=0)
ok(ares and ares[0].get("first_audio_s") is not None and ares[0].get("first_sound_s") == ares[0].get("first_audio_s")
   and "response.output_audio.delta" in (ares[0].get("events") or {}) and ares[0].get("first_sentence") == "Sunny and 27.",
   "26 · with the streaming voice the first sound is the first audio the service sends; every event type is recorded")
ok("def _talklive_test(" in src and '"input_button.proos_talk_live_test"' in src
   and "if eid == _TALKLIVE_TEST_BUTTON:" in src and "_rt.selftest(" in src,
   "22 · the platform's button input_button.proos_talk_live_test runs the test on the box")
ok("_rt.selftest_voice(" in src and "preferred_sample_rate" in src and "_glass_voice_audio(" in src[src.find("def _talklive_test("):],
   "24 · the box's test also runs the voice test: the home's voice speaks the question at 24 kHz, and the answer's speech is timed")
ok('voice="provider"' in src[src.find("def _talklive_test("):],
   "27 · the box's test also runs the streaming voice, so the two are compared on the same box")

rs = open(os.path.join(HERE, "..", "proos", "realtime.py"), encoding="utf-8").read()
ns = rs[rs.find("def new_session"):]
ok("tl = tools(assist_mod, runner)" in ns, "10 · ChatGPT's road is unchanged (still the whole of Assist)")

# MIC-2054m — THE APP SPEAKS WITH THE STREAMING VOICE. Seen on Dave's box 22:32 (1.0.1967): with the streaming voice the
# first sound came 1.64 / 2.38 s after he stopped (Ryan: 3.1 / 3.88 s), and the service sent its voice as
# response.output_audio.delta (9–20 a turn) with its words as response.output_audio_transcript.delta / .done, and one
# response.output_text.done. The app plays the audio chunks on its one engine (the echo canceller and "stop when they
# talk" unchanged); the page asks for the streaming voice only from an app that says it can ('live3'), shows the
# spoken words, and fetches no Ryan.
DASH = open(os.path.join(HERE, "..", "apps", "dashboard.html"), encoding="utf-8").read()
SW = open(os.path.join(HERE, "..", "..", "appshell", "src", "ContainerView.swift"), encoding="utf-8").read()
ok("function _lvStreams(" in DASH and "indexOf('live3')" in DASH and "voice:(_lvStreams()?'provider':'ryan')" in DASH,
   "28 · the page asks Core for the streaming voice only from an app that can play it ('live3')")
k = DASH.find("async function lvEvent(lv, ev){")
ok(k > 0 and "response.output_audio_transcript.delta" in DASH[k:k + 1800] and "lv.streams" in DASH[k:k + 1800]
   and "if(lv.streams){ lvVad(lv, 'speaking'); return; }" in DASH,
   "29 · with the streaming voice the page shows the spoken words and fetches no Ryan")
ok("window._proosAppCaps=['live','live2','live3'];" in SW and 'type == "response.output_audio.delta"' in SW
   and "func playPCM(" in SW and '"response.output_audio_transcript.delta"' in SW,
   "30 · the app plays the streaming voice's audio on its one engine and passes the spoken words to the page")

# MIC-2054o — Dave 21 Dec 06:30: "I was hoping to not have a prompt at the start as I would prefer a home owner not know
# the services behind it as it is our product they purchased". Talk Live starts without asking, and nothing on screen
# names a supplier: the service's own error text goes to the trace, the person reads a plain ProOS sentence.
st = DASH[DASH.find("async function lvStart("):][:1500] if "async function lvStart(" in DASH else DASH[DASH.find("function lvStart("):][:1500]
ok("lvAsk(from)" not in st, "31 · Talk Live starts without a prompt naming the services behind it")
ok("showToast('Voice service: '" not in DASH and "Assist couldn" in DASH[DASH.find("case 'error':", k):DASH.find("case 'error':", k) + 400],
   "32 · a voice-service error shows a plain ProOS sentence; the supplier's own text goes to the trace only")

# MIC-2054q — TALK-OVER. Dave 21 Dec 06:51 "continue"; ruled "Phone only": Talk Live answers on the device being talked to,
# never repeated through the room speaker (which deafened the phone for the words' length, 1157). And the box measures a
# cut-in: a long answer is talked over by a second question; does the service stop its voice, and how fast.
k2 = DASH.find("case 'response.output_text.done':", DASH.find("async function lvEvent(lv, ev){"))
ok(k2 > 0 and "lvSayInRoom(lv, said)" not in DASH[k2:k2 + 600],
   "33 · Talk Live answers on the device only — the room speaker does not repeat it (so the phone never goes deaf)")
ok("lvSend({type:'response.cancel'})" in DASH[DASH.find("function lvHush(lv){"):DASH.find("function lvHush(lv){") + 600],
   "34 · when the person cuts in, the page also tells the service to stop its answer (not only the phone's player)")


class CutSock(VoiceSock):
    def __init__(self, url, headers):
        VoiceSock.__init__(self, url, headers)
        self.n_append = 0
        self.after_create = [{"type": "response.output_audio.delta", "delta": "AAAA"},
                             {"type": "response.output_audio_transcript.delta", "delta": "The week looks warm. "}]

    def send(self, o):
        self.sent.append(o)
        t = o.get("type")
        if t == "input_audio_buffer.append":
            self.n_append += 1
            if self.n_append == 1:
                self.q.extend(self.after_audio)
            if getattr(self, "cutting", False) and self.n_append == self.cut_at + 1:
                self.q.extend([{"type": "input_audio_buffer.speech_started"},
                               {"type": "response.done", "response": {"status": "cancelled"}},
                               {"type": "input_audio_buffer.speech_stopped"},
                               {"type": "conversation.item.input_audio_transcription.completed",
                                "transcript": "What's playing in the office?"}])
        if t == "response.create":
            if not getattr(self, "cutting", False):
                self.cutting, self.cut_at = True, self.n_append
                self.q.extend(self.after_create)
            else:
                self.q.extend([{"type": "response.output_audio.delta", "delta": "AAAA"},
                               {"type": "response.done", "response": {"status": "completed"}}])


clines = []
cres = RT.selftest_cut_in({"ok": True, "session": {"tools": [], "output_modalities": ["audio", "text"],
                                                   "audio": {"input": {"turn_detection": {"type": "server_vad"}}}},
                           "ws_url": "wss://x/y", "value": "t", "vad": {"speaking": {"type": "server_vad", "threshold": 0.9}}},
                          lambda n, a, h: {}, lambda text: b"\x00\x00" * 4800,
                          socket_factory=CutSock, log=clines.append, pace=0) if hasattr(RT, "selftest_cut_in") else {}
ok(cres.get("cut_heard_s") is not None and cres.get("stopped") == "cancelled" and cres.get("cut_caption") == "What's playing in the office?"
   and cres.get("second_first_audio_s") is not None and any("TALK LIVE CUT-IN TEST" in l for l in clines),
   "35 · the box's cut-in test: talked over mid-answer — heard, the answer cancelled, the new question captioned and answered")
ok("_rt.selftest_cut_in(" in src, "35 · …and the box's test button runs it")

print("%d checks passed, %d failed" % (passed, failed))
sys.exit(1 if failed else 0)
