"""PROOS ASSIST, SPOKEN IN REAL TIME — the prototype (register 1148; 1 Nov 2026).

Dave, 15:27: "I was using the new chatGPT realtime conversation can we replace our current AI assist with [it]";
15:32: "sort those and then build the prototype so we can see as no matter what way we go it will need the ProOS assist
to be rock solid to communicate with".

THE PLATFORM FIRST (CLAUDE.md). Read 1 Nov: the platform's Assist pipeline is speech-to-text → agent → text-to-speech;
audio-to-audio engines are its own work in progress ("Pluggable Voice Pipeline Engines", drafts in Sep 2026), not in the
box's version. So the voice mics stay on the platform's pipeline, and this prototype is for a screen (the phone, a
panel) whose browser can talk to the provider directly.

THE SHAPE — ONE BRAIN, A NEW MOUTH:
  - the browser talks AUDIO straight to the provider's realtime model over WebRTC, with a SHORT-LIVED key Core asks the
    provider for. The home's own key never leaves the box.
  - the model is given the SAME instructions as Assist (the doctrine, the person, the house rules, the room they are in
    with each device's id and reading — 1136/1137) and the SAME tools, filtered for the same person (_active_tools).
  - every tool the model calls comes back to Core, which runs it through the SAME ToolRunner: the same consent, the same
    house rules, the same "part of the TV" and "hidden from Assist" refusals, the same read-back. Nothing is rebuilt;
    nothing reaches the platform except through Core.

Limits, stated: the deferred tool groups (more_tools) are not offered — a realtime tool call carries no runner from one
call to the next; one session per press.

REGISTER 1153 — FOR EVERYONE IN THE HOME (Dave, 1 Nov 18:41: "its a bit useless if it does not work for homeowner as that
what is meant for"; rulings: every mic becomes Live; everyone, switchable). Talk Live is on for every signed-in person
unless the installer turns it off for the home (assist.json realtime_enabled) or for one person (realtime_off_for).
AND THE TOOL ROUTE NOW CHECKS THE PERSON. The model only ever SEES this person's tools, but the tool route takes a name
from a page — before this build any name ToolRunner knew would have run, whoever asked. run_tool now runs only a tool in
this person's own list (the same _active_tools a chat turn offers); anything else is refused in words.
"""
from __future__ import annotations

import json
import time
import uuid

CLIENT_SECRETS = "https://api.openai.com/v1/realtime/client_secrets"
# REGISTER MIC-2054 (20 Dec 2026) — THE LIVE VOICE THROUGH PROOS CONNECT. Dave 13:32: "its hard to test anything it cant see
# my system"; 14:26 "yes". When ProOS Connect holds the live voice (Inworld, MIC-2051), Talk Live uses it: Core asks
# Connect for a short-lived token with the box's own Connect credential (no key on the box, 1347), and hands the screen
# Assist's own session settings to send — the brain Claude Haiku 5.5 (Dave 07:41). Everything else is Talk Live as built.
LIVE_TOKEN_PATH = "/v1/voice/live/token"
LIVE_MODEL = "anthropic/claude-haiku-5-5"           # read on Inworld 20 Dec 08:14 (MIC-2052): answered
LIVE_TRANSCRIBER = "inworld/inworld-stt-1"
LIVE_VOICE_MODEL = "inworld-tts-2"
# MIC-2054l (Dave 21:55: "Inworld streaming voice"): the voice the service speaks in; Inworld's WebSocket page's own
# example voice until Dave picks one from Inworld's voice library. 24 kHz PCM, what the app's player takes.
LIVE_VOICE_NAME = "Dennis"
LIVE_VOICE_FORMAT = {"type": "audio/pcm", "rate": 24000}
# MIC-2054d (Dave 16:06: "all the IOS apps"): an app connects to Inworld's WebSocket (Inworld's doc: key = the app's own
# session id, protocol=realtime; the token as Bearer) and sends these settings itself. Android takes the same.
LIVE_WS = "wss://api.inworld.ai/api/v1/realtime/session?key=%s&protocol=realtime"
DEFAULT_MODEL = "gpt-realtime-2"     # the provider's current realtime model (May 2026); assist.json "realtime_model"
DEFAULT_VOICE = "marin"              # assist.json "realtime_voice"

VOICE_PREFACE = (
    "YOU ARE SPEAKING OUT LOUD, IN REAL TIME. Keep every answer short and natural — one or two sentences unless asked "
    "for more. Never read out ids, entity names in brackets, or lists of settings. Before a tool that changes or reads "
    "something in the house, SAY NOTHING — it is done before your words could be heard; after it answers, say the "
    "result in a few words, and only what it confirmed. Only before web_search may you say a short 'One moment'. "
    "If you did not hear something clearly, ask — never guess a room, a device or a number. For anything outside this "
    "house — news, who holds an office, sport, weather, what's on — call web_search and answer from what it finds; "
    "never say you cannot check. "
    # REGISTER 1175 — Dave 21:00 (photo): a quiet, arm's-length phrase came back from the transcriber as Spanish ("Por
    # supuesto que lo pienso.") and the answer was in Spanish. The home's language is English.
    "Always answer in English, whatever language the words you are given are in. "
    # REGISTER 1179: an activity's outcome is only known when the room confirms it (a TV takes up to ~90 s); ProOS then
    # tells the person itself, in the conversation or on their phone.
    "When you start an activity, a TV or an app, say it is starting — never that it is on; ProOS tells the person "
    "when the room confirms it.\n\n")
_ACTIVITY_LINE = ("When you start an activity, a TV or an app, say it is starting — never that it is on; ProOS tells the person "
                  "when the room confirms it.")


def instructions(assist_mod, user: dict, home_name: str, where: dict | None) -> str:
    """Assist's own instructions for this person and this room, with the voice preface."""
    pre = VOICE_PREFACE
    if getattr(assist_mod, "_platform_first", None) and assist_mod._platform_first(user):
        # REGISTER 1267d: no ProOS activities on the platform road, so not the activity sentence either
        pre = pre.replace(_ACTIVITY_LINE, "")
    return pre + assist_mod._system_prompt(user, home_name, where or {}, False)


# REGISTER 1159 — THE WEB, IN TALK LIVE TOO. Dave 21:30, screenshot: asked "current president" and "Is Donald Trump the
# current president?" — Talk Live answered "I can't check current world leaders with the tools I have here". Typed Assist
# searches the web as standard (register 970mm: the provider's own web_search tool, switched on, nothing of ours built);
# the provider's realtime voice offers no such tool, and the doctrine forbids guessing, so it refused. Now the realtime
# model is given ONE function, web_search, and Core answers it with the SAME provider search typed Assist uses (the
# Responses API with its web_search tool and the home's country and time zone) — a short answer and its sources. What it
# finds is someone else's claim, never a reading of the house; the doctrine is unchanged.
WEB_TOOL = {"type": "function", "name": "web_search",
            "description": ("Look something up on the web — news, people in office, sport, weather, opening hours, what's "
                            "on, anything outside this house. Returns a short answer with its sources. Use it instead of "
                            "saying you cannot check."),
            "parameters": {"type": "object", "properties": {"query": {"type": "string",
                                                                       "description": "what to look up, in plain words"}},
                           "required": ["query"]}}


def _web_lookup_claude(assist_mod, cfg: dict, runner, query: str, post=None) -> dict:
    """MIC-2054i — seen on Dave's box 20:04: the voice's web search refused at once ("needs Assist on OpenAI") because
    this home's Assist is on Claude. Claude's own web search (the server tool typed Assist switches on, 970mm), on the
    fast model (Haiku, WORDS_MODELS) with its thinking off (1991), through the same road as Assist's quick answers —
    Connect's key where Connect holds it."""
    model = (getattr(assist_mod, "WORDS_MODELS", {}) or {}).get("claude") or "claude-haiku-5-5"
    body = {"model": model, "max_tokens": 600, "thinking": {"type": "disabled"},
            "tools": [assist_mod._web_tool_claude(runner)],
            "messages": [{"role": "user", "content": (
                "Today is %s. Look this up on the web and answer in one or two short sentences that can be spoken "
                "aloud, with no links in the text: %s" % (time.strftime("%A %d %B %Y"), query))}]}
    hdr = {"x-api-key": cfg["api_key"], "anthropic-version": "2023-06-01"}
    post = post or assist_mod._http_json
    t0 = time.time()
    try:
        r = post("https://api.anthropic.com/v1/messages", body, hdr) or {}
    except Exception as e:                                       # noqa: BLE001
        if "thinking" in str(e).lower():                         # 1991: a model that refuses it is asked without it
            body.pop("thinking", None)
            try:
                r = post("https://api.anthropic.com/v1/messages", body, hdr) or {}
            except Exception as e2:                              # noqa: BLE001
                return {"error": "the web search failed: %s" % str(e2)[:160]}
        else:
            return {"error": "the web search failed: %s" % str(e)[:160]}
    text, sources = [], []
    for c in (r.get("content") or []):
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text":
            text.append(c.get("text") or "")
        elif c.get("type") == "web_search_tool_result":
            for res in (c.get("content") or []) if isinstance(c.get("content"), list) else []:
                if isinstance(res, dict) and res.get("url") and len(sources) < 3:
                    sources.append({"title": res.get("title") or "", "url": res.get("url")})
    answer = " ".join(x.strip() for x in text if x.strip()).strip()
    try:                                                         # 1162: the lookup's cost is counted too
        from . import aiusage as _aiu
        _u = r.get("usage") or {}
        _aiu.record_turn("assist", model, [{"input": int(_u.get("input_tokens") or 0),
                                            "cached": int(_u.get("cache_read_input_tokens") or 0),
                                            "output": int(_u.get("output_tokens") or 0),
                                            "web": int(((_u.get("server_tool_use") or {}).get("web_search_requests")) or 0)}])
    except Exception:                                            # noqa: BLE001
        pass
    if not answer:
        return {"error": "the web search found nothing to say", "ms": int((time.time() - t0) * 1000)}
    return {"answer": answer[:900], "sources": sources, "ms": int((time.time() - t0) * 1000),
            "note": "found on the web — someone else's claim, not a reading of the house"}


def web_lookup(assist_mod, cfg: dict, runner, query: str, post=None) -> dict:
    """The provider's own web search (the one typed Assist uses), asked for a short spoken answer."""
    query = " ".join(str(query or "").split())[:300]
    if not query:
        return {"error": "nothing to look up"}
    cfg = cfg or {}
    if not assist_mod._web_on(cfg):
        return {"error": "web search is turned off for this home"}
    if cfg.get("provider") == "claude" and cfg.get("api_key"):
        return _web_lookup_claude(assist_mod, cfg, runner, query, post)      # MIC-2054i
    if cfg.get("provider") != "openai" or not cfg.get("api_key"):
        return {"error": "web search needs Assist's AI set up"}
    body = {"model": cfg.get("fast_model") or cfg.get("model") or "gpt-4.1-mini",
            "tools": [assist_mod._web_tool_openai(runner)],
            "input": ("Today is %s. Look this up on the web and answer in one or two short sentences that can be "
                      "spoken aloud, with no links in the text: %s" % (time.strftime("%A %d %B %Y"), query)),
            "max_output_tokens": 400}
    post = post or assist_mod._http_json
    t0 = time.time()
    try:
        r = post(assist_mod._OPENAI_RESPONSES, body, {"Authorization": "Bearer %s" % cfg["api_key"]}) or {}
    except Exception as e:                                       # noqa: BLE001
        return {"error": "the web search failed: %s" % str(e)[:160]}
    try:                                                         # register 1162: the lookup's cost is counted too
        from . import aiusage as _aiu
        _u = r.get("usage") or {}
        _aiu.record_turn("assist", body["model"], [{
            "input": int(_u.get("input_tokens") or 0),
            "cached": int(((_u.get("input_tokens_details") or {}).get("cached_tokens")) or 0),
            "output": int(_u.get("output_tokens") or 0),
            "web": sum(1 for o in (r.get("output") or []) if isinstance(o, dict) and o.get("type") == "web_search_call")}])
    except Exception:                                            # noqa: BLE001
        pass
    text, sources = [], []
    for item in (r.get("output") or []):
        for c in (item.get("content") or []) if isinstance(item, dict) else []:
            if c.get("type") == "output_text":
                text.append(c.get("text") or "")
                for a in (c.get("annotations") or []):
                    if a.get("type") == "url_citation" and a.get("url") and len(sources) < 3:
                        sources.append({"title": a.get("title") or "", "url": a.get("url")})
    answer = (r.get("output_text") or " ".join(text)).strip()
    if not answer:
        return {"error": "the web search found nothing to say", "ms": int((time.time() - t0) * 1000)}
    return {"answer": answer[:900], "sources": sources, "ms": int((time.time() - t0) * 1000),
            "note": "found on the web — someone else's claim, not a reading of the house"}


LIVE_SETS = ("diagnostics", "platform")                          # register 1256: opened for every Talk Live session


def tools(assist_mod, runner) -> list:
    """Assist's own tools for this person, in the provider's realtime shape; the deferred-group door left out.

    REGISTER 1256 — TALK LIVE HOLDS WHAT THE TYPED ROAD HOLDS. Measured 8 Nov: a Talk Live session was handed 44 tools
    and never the fault-finding set or the platform's tools, because a realtime session's tools are fixed when it opens
    and the "load more" door was left out — yet it was told it held the platform's tools. Dave typed "fix the bedroom"
    into Talk Live and it handed the job to the installer. The session now opens with those sets already loaded."""
    try:
        runner.opened_tools = set(getattr(runner, "opened_tools", None) or ()) | set(LIVE_SETS)
    except Exception:                                            # noqa: BLE001
        pass
    out = []
    for t in assist_mod._active_tools(runner):
        if t.get("name") == assist_mod._MORE_TOOLS.get("name"):
            continue
        out.append({"type": "function", "name": t["name"], "description": t.get("description") or "",
                    "parameters": t.get("input_schema") or {"type": "object", "properties": {}}})
    try:
        if assist_mod._web_on(assist_mod.load_config()) and not any(t["name"] == "web_search" for t in out):
            out.append(dict(WEB_TOOL))                           # register 1159
    except Exception:                                            # noqa: BLE001
        pass
    return out


# REGISTER MIC-2054f — THE FRONT DESK (Dave 20 Dec 16:53 "how is it suppoesed to work ?", 16:54 "yes … needs to work like
# your app does"). Seen 16:51: the live voice refused "Is there any issues?" at 128,240 tokens — Talk Live was handed the
# whole of Assist (1256). The standard design (OpenAI's Chat-Supervisor, read 20 Dec): the voice model does everyday
# things itself and hands the rest to the text agent. On the live voice the session holds this kit, web_search and
# ask_assist; Core answers ask_assist with a typed Assist turn (server.py). ChatGPT's road keeps the whole of Assist.
FRONT_DESK = ("area_control", "device_control", "room_on", "room_off", "room_activity", "room_activities", "room_volume",
              "room_media", "room_status", "rooms_overview", "home_status", "scene_apply", "scenes_list",
              "music_search_play", "music_play", "lock_control", "locks_status", "security_status", "cameras_status",
              "weather", "web_search")
ASK_TOOL = {"type": "function", "name": "ask_assist",
            "description": ("Hand the person's request to ProOS Assist, which holds everything about this house. Use it for "
                            "faults and issues, fixing or testing anything, the platform, automations, creating or "
                            "changing scenes, what ProOS knows or remembers, history and health, and anything your own "
                            "tools cannot do or that needs thought. Returns Assist's answer: say it in a sentence or two."),
            "parameters": {"type": "object", "properties": {"request": {
                "type": "string", "description": "the person's request, in their own words, with anything said before "
                                                  "that it depends on"}}, "required": ["request"]}}
FRONT_DESK_LINE = ("YOU ARE THE FRONT DESK FOR PROOS ASSIST. Your own tools cover everyday control. For anything else — "
                   "issues, faults, fixing, the platform, automations, changing scenes, knowledge, history — call "
                   "ask_assist with the request; before it, say only 'Let me check.' Then say its answer briefly. "
                   "ANY question about issues, problems, faults, something not working or whether anything is wrong "
                   "goes to ask_assist — never home_status or room_status, which cannot see faults. "
                   "When Assist's answer asks a question, ask the person that question and wait for their answer — "
                   "never answer it yourself, and never pass on a yes they did not say. "
                   "Never say you cannot do something until ask_assist has said so.\n\n")


_ASKED = [{"role": "assistant", "content": "Shall I go ahead?"}]


def handover_text(assist_mod, request, heard):
    """MIC-2054h — what the voice hands to Assist. Rig 20 Dec 18:04: the voice answered Assist's question itself
    ("Yes, go ahead…"). Assist proves a yes from the words of the turn (_consent_proven), so a yes may only come from the
    person: when the request reads as a plain yes, the words the app heard from the person must be a yes too.
    Returns (text, None) to hand over, or (None, why) to refuse."""
    req = " ".join(str(request or "").split())[:2000]
    said = " ".join(str(heard or "").split())[:600]
    if not req:
        req = said
    if not req:
        return None, "nothing was asked"
    try:
        if said and assist_mod._consent_proven(_ASKED, said):
            return said, None          # the person's own yes, in their own words — Assist proves it from these (1213)
        if assist_mod._consent_proven(_ASKED, req):
            return None, ("Only the person can say yes. Ask them Assist's question and wait for their answer — "
                          "do not answer it for them.")
    except Exception:                                            # noqa: BLE001
        pass
    return req, None


def front_desk_tools(assist_mod, runner) -> list:
    """MIC-2054f: the live voice's own tools — the everyday kit, web_search and ask_assist.

    MIC-2054i (seen on Dave's box 20:04 — the voice held only rooms_overview, web_search and ask_assist): typed Assist's
    list (_active_tools) is platform-first (1267) and drops ProOS's own reads for the platform's (_MIRROR_DUPLICATES);
    the voice holds none of the platform's tools, so its kit is built from ProOS's OWN tools for this home and person —
    the same gates typed Assist applies (pro, engine, the home's domains), nothing else."""
    own = getattr(assist_mod, "TOOLS", None)
    if not own:                                                  # an Assist without its own list: as before
        out = [t for t in tools(assist_mod, runner) if t.get("name") in FRONT_DESK]
        out.append(dict(ASK_TOOL))
        return out
    gates = getattr(assist_mod, "_TOOL_GATES", {}) or {}
    user = getattr(runner, "user", None) or {}
    try:
        doms = set(runner.home_domains() or ())
    except Exception:                                            # noqa: BLE001
        doms = set()
    try:
        pro = bool(assist_mod._is_pro(user)) or bool(assist_mod._is_home(user))
    except Exception:                                            # noqa: BLE001
        pro = False
    out = []
    for t in own:
        n = t.get("name")
        if n not in FRONT_DESK:
            continue
        g = gates.get(n) or {}
        if (g.get("pro") and not pro) or (g.get("engine") and not getattr(runner, "ma", None)) \
                or (g.get("domain") and g["domain"] not in doms):
            continue
        out.append({"type": "function", "name": n, "description": t.get("description") or "",
                    "parameters": t.get("input_schema") or {"type": "object", "properties": {}}})
    try:
        if assist_mod._web_on(assist_mod.load_config()):
            out.append(dict(WEB_TOOL))                           # register 1159
    except Exception:                                            # noqa: BLE001
        pass
    out.append(dict(ASK_TOOL))
    return out


def transcription(hints=None) -> dict:
    """REGISTER 1158 — THE CAPTION. Dave 20:48, screenshot: he said "turn the bedroom TV off", the TV went off and
    Assist confirmed it — but the chat showed his words as "Gym TV呀". The realtime model hears the audio itself (it
    acted rightly); the line in the chat comes from a SEPARATE transcriber that only captions, and the small one
    misheard with no language and no idea of the home's names. Now: the full transcriber, told it is English, and
    handed the home's own words — its room names and the devices in the room the person is in."""
    words = []
    for h in (hints or []):
        h = " ".join(str(h or "").split())
        if h and h not in words:
            words.append(h)
    # REGISTER 1163 — THE NAMES CAME OUT AS WORDS. Dave 2 Nov 06:47, screenshots: "lights on" captioned "Office.",
    # another command "Office Blinds". The list of the home's names handed to the transcriber (1158) made it write a
    # NAME for a short command. The list is gone; English and the full transcriber stay. (hints are accepted, unused.)
    return {"model": "gpt-4o-transcribe", "language": "en"}


# REGISTER 1174 — HOW SURE THE PROVIDER MUST BE THAT SOMEONE IS SPEAKING (its turn detection, 0–1). Dave 20:15, after
# the phone's echo canceller started working (1173): "was hearing a lot I had tv on in the room but it was pretty bad" —
# read: eight turns in 30 s that were the TV ("Era correcta", "Churchill", "The streets"…), each cutting Ryan off and
# sent as a question. His voice at the phone reached ~17,000 on the microphone, the TV 3,000–9,000. Ruled "let's try it":
# less sensitive to distant sound (was 0.5), and stricter still while Ryan is speaking, so stopping him takes a clear,
# close voice; the page switches between the two (session.update) as Ryan starts and finishes. Plumbing — both values
# are a first setting to tune by what Dave's trace shows.
# REGISTER 1193 — Dave 3 Nov 17:39: "ours gets everything I say wrong since we were playing with settings for noise".
# Read 17:36: his voice reached 2,200–4,400 on the microphone (1174 had switched the phone's own voice level off), and
# at 0.7 the start of a quieter sentence was caught late — words cut, misheard. Listening is back to the provider's
# standard 0.5; only while Ryan speaks does it stay at 0.9, so a TV still cannot cut him off.
VAD_NORMAL = 0.5
VAD_WHILE_SPEAKING = 0.9


def turn_detection(threshold: float) -> dict:
    """The provider's turn detection at the given certainty — the same shape everywhere it is sent."""
    return {"type": "server_vad", "threshold": threshold, "prefix_padding_ms": 300, "silence_duration_ms": 500,
            "create_response": False, "interrupt_response": True}


def live_held(pol=None) -> bool:
    """MIC-2054: does ProOS Connect hold the live voice? Only what Connect itself said (connectkeys' cached policy)."""
    try:
        from . import connectkeys
        return connectkeys.holds("live_voice", pol)
    except Exception:                                            # noqa: BLE001
        return False


def engine(cfg: dict | None = None) -> str:
    """Which voice service Talk Live uses now: 'inworld' (through Connect) or 'openai' (the box's own key)."""
    return "inworld" if live_held() else "openai"


def _connect_live_token():
    """POST Connect's live-voice door with this box's Connect credential → {token, expires, ice_servers, calls_url}."""
    import urllib.error
    import urllib.request
    from . import connectkeys, connectvoice
    req = urllib.request.Request(connectvoice.CONNECT_URL + LIVE_TOKEN_PATH, data=b"{}", method="POST",
                                 headers=dict(connectkeys._creds(), **{"Content-Type": "application/json",
                                                                       "User-Agent": "proos-core"}))
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return {"error": (json.loads(e.read() or b"{}").get("error") or "ProOS Connect answered %s" % e.code)}
        except Exception:                                        # noqa: BLE001
            return {"error": "ProOS Connect answered %s" % e.code}


def live_session(assist_mod, cfg: dict, runner, user: dict, home_name: str, where: dict | None, voice: str = "ryan",
                 mint=None) -> dict:
    """MIC-2054. A Talk Live session on the live voice: Connect's short-lived token for the screen, and the session
    settings the screen sends once connected — Assist's own instructions and tools, on Claude Haiku."""
    t0 = time.time()
    try:
        got = (mint or _connect_live_token)() or {}
    except Exception as e:                                       # noqa: BLE001
        return {"error": "ProOS Connect could not be reached for the live voice: %s" % str(e)[:160]}
    if not got.get("token"):
        return {"error": got.get("error") or "ProOS Connect gave no live voice token"}
    tl = front_desk_tools(assist_mod, runner)                    # MIC-2054f: the front desk, not the whole of Assist
    sess = {"type": "realtime", "model": LIVE_MODEL,
            "instructions": FRONT_DESK_LINE + instructions(assist_mod, user, home_name, where),
            "tools": tl, "tool_choice": "auto",
            # MIC-2054g: Inworld's default (auto_tool_response true) starts the reply itself after a tool answer, and the
            # app's own response.create then cancels it ("superseded", rig 20 Dec 17:45). Inworld's doc: false is
            # OpenAI's behaviour — the client sends response.create — which is what the app and page do.
            "providerData": {"auto_tool_response": False},
            # 1203 stands: the service hears the turn but does not answer by itself; the page hands the caption over
            "audio": {"input": {"transcription": {"model": LIVE_TRANSCRIBER, "language": "en"},
                                "turn_detection": turn_detection(VAD_NORMAL)}}}
    if voice == "provider":
        sess["output_modalities"] = ["audio", "text"]
        sess["audio"]["output"] = {"model": LIVE_VOICE_MODEL, "voice": LIVE_VOICE_NAME,
                                   "format": dict(LIVE_VOICE_FORMAT)}               # MIC-2054l
    else:
        sess["output_modalities"] = ["text"]                     # 1150: the home's own voice speaks the words
    try:                                                         # MIC-2054i: the box says what the voice holds
        print("  [assist] Talk Live opened for %s: %d tools (%s), %d chars"
              % ((user or {}).get("name") or "someone", len(tl), ", ".join(t.get("name") or "?" for t in tl),
                 len(json.dumps(sess))), flush=True)
    except Exception:                                            # noqa: BLE001
        pass
    return {"ok": True, "engine": "inworld", "value": got["token"], "expires_at": got.get("expires"),
            "ice_servers": list(got.get("ice_servers") or []),
            "calls_url": got.get("calls_url") or "https://api.inworld.ai/v1/realtime/calls",
            "ws_url": LIVE_WS % ("proos-" + uuid.uuid4().hex),         # MIC-2054d: a fresh session id each time
            "model": LIVE_MODEL, "session": sess, "tools": len(tl), "ms": int((time.time() - t0) * 1000),
            "voice": "provider" if voice == "provider" else "ryan",
            "vad": {"normal": turn_detection(VAD_NORMAL), "speaking": turn_detection(VAD_WHILE_SPEAKING)}}


def new_session(assist_mod, cfg: dict, runner, user: dict, home_name: str, where: dict | None, post=None,
                voice: str = "ryan", hints=None, mint=None) -> dict:
    """Ask the provider for a short-lived key for ONE realtime session configured as ProOS Assist.

    REGISTER 1150 — voice "ryan" (the default, Dave 1 Nov 17:16 "okay go"): the model answers in TEXT and the page speaks
    each sentence in the HOME'S OWN voice through Core (/assist/speak — the ProOS voice pipeline's en_GB-ryan, the same
    voice as every room), so the product keeps one voice; the provider's spoken output is not used (and not paid for).
    voice "provider": the provider speaks with its own voice, the fastest road."""
    if live_held():                                              # MIC-2054: Connect holds the live voice — it is used
        return live_session(assist_mod, cfg, runner, user, home_name, where, voice=voice, mint=mint)
    if (cfg or {}).get("provider") != "openai" or not cfg.get("api_key"):
        return {"error": "the realtime voice needs Assist on OpenAI with its key set (Pro › Tech Tools)"}
    model = cfg.get("realtime_model") or DEFAULT_MODEL
    tl = tools(assist_mod, runner)
    sess = {"type": "realtime", "model": model,
            "instructions": instructions(assist_mod, user, home_name, where),
            "tools": tl, "tool_choice": "auto",
            # REGISTER 1154: the hearing is SAID, not left to the provider's defaults — 24 kHz 16-bit audio (what the app
            # sends), the provider's own turn detection (it decides when the person has finished, and lets them talk over
            # an answer), room (far-field) noise reduction — 1198, and the words transcribed for the chat.
            "audio": {"input": {"format": {"type": "audio/pcm", "rate": 24000},
                                # REGISTER 1163 → 1199. The provider does not answer by itself: the page waits for the
                                # caption, so a scrap or a non-English mishearing can be dropped unanswered (1174/1175).
                                # 1199 (the model answering the SOUND) was undone by 1203 (Dave 4 Nov): the caption is
                                # handed to the model as the person's words — what is shown is what is acted on.
                                "turn_detection": turn_detection(VAD_NORMAL),
                                # REGISTER 1198 — Dave 3 Nov 20:18: heard only "a couple of inches from the screen and
                                # talking loud", where ChatGPT hears him "anywhere in the room". 1154 chose the
                                # provider's headset kind ("for close-talking microphones such as headphones"), which
                                # suppresses a voice that is not at the microphone. The room kind ("for far-field
                                # microphones such as laptop or conference room microphones") is what a phone or iPad is.
                                "noise_reduction": {"type": "far_field"},
                                "transcription": transcription(hints)}}}
    if voice == "provider":
        sess["audio"]["output"] = {"voice": cfg.get("realtime_voice") or DEFAULT_VOICE}
    else:
        sess["output_modalities"] = ["text"]      # register 1150: the home's own voice speaks the words
    body = {"session": sess}
    post = post or assist_mod._http_json
    t0 = time.time()
    r = post(CLIENT_SECRETS, body, {"Authorization": "Bearer %s" % cfg["api_key"]})
    value = (r or {}).get("value") or ((r or {}).get("client_secret") or {}).get("value")
    if not value:
        return {"error": "the provider gave no session key", "detail": str(r)[:200]}
    return {"ok": True, "value": value, "expires_at": r.get("expires_at"), "model": model,
            "tools": len(tl), "ms": int((time.time() - t0) * 1000), "voice": "provider" if voice == "provider" else "ryan",
            # 1174: the two settings the page switches between as Ryan starts and stops speaking
            "vad": {"normal": turn_detection(VAD_NORMAL), "speaking": turn_detection(VAD_WHILE_SPEAKING)}}


def available_for(cfg: dict, user: dict) -> tuple:
    """(True, "") when this person may use Talk Live now; else (False, the reason in words)."""
    cfg = cfg or {}
    if not (user or {}).get("id"):
        return False, "sign in first"
    if not live_held() and (cfg.get("provider") != "openai" or not cfg.get("api_key")):     # MIC-2054
        return False, "Talk Live needs Assist on OpenAI with its key set (Pro › Tech Tools)"
    if cfg.get("realtime_enabled", True) is False:
        return False, "Talk Live is turned off for this home"
    if str(user.get("id")) in {str(x) for x in (cfg.get("realtime_off_for") or [])}:
        return False, "Talk Live is turned off for you"
    return True, ""


# REGISTER 1288 — THE ASSIST AI DECIDES HOW A CONVERSATION IS HELD. Dave, 10 Nov 15:50: "can we have both options in Pro
# like we have now but by changing the AI it would take over the assist". ChatGPT chosen → Talk Live (above). Claude chosen
# → Claude has no live voice of its own, so the ordinary microphone holds the conversation: after each spoken answer it
# listens again by itself. The SAME home and person switches in Pro decide both — one setting, two roads.
def conversation_for(cfg: dict, user: dict) -> tuple:
    """(True, "") when this person's microphone should listen again after each answer (Assist AI is Claude)."""
    cfg = cfg or {}
    if not (user or {}).get("id"):
        return False, "sign in first"
    if cfg.get("provider") != "claude":
        return False, "Conversation mode is for Assist on Claude — ChatGPT uses Talk Live"
    if cfg.get("realtime_enabled", True) is False:
        return False, "Hands-free talking is turned off for this home"
    if str(user.get("id")) in {str(x) for x in (cfg.get("realtime_off_for") or [])}:
        return False, "Hands-free talking is turned off for you"
    return True, ""


def allowed_names(assist_mod, runner) -> set:
    """The tools this person may call — exactly the lists the model is given (the whole of Assist on ChatGPT's road;
    the front desk on the live voice, MIC-2054i)."""
    names = {t["name"] for t in tools(assist_mod, runner)}
    try:
        names |= {t["name"] for t in front_desk_tools(assist_mod, runner)}
    except Exception:                                            # noqa: BLE001
        pass
    return names


# REGISTER 1213 — "How many times do I have to say yes" (Dave 5 Nov 16:34, Talk Live on the iPhone: "Can you try and fix
# it?" → asked for permission → "Yes." → "Please reply with exactly 'Yes, try fixing Bec's Lamp'" → "Yes." → the same).
# Core proves a yes itself (ruling 5 Oct, _consent_proven): the last thing Assist said was a question and these words
# are a plain yes. The typed road holds that conversation on the box; Talk Live never handed it over, so every tool that
# needs a yes was refused on this road, however often he said it. The page now sends, with each tool call, what Assist
# last said before the person's latest words and those words (both shown on his screen), and the SAME check decides.
def consent_from(assist_mod, asked, heard) -> bool:
    """The typed road's own yes-check, on what Talk Live showed: Assist's last line before the words, and the words."""
    asked = str(asked or "")[-600:]
    heard = str(heard or "")[:300]
    if not asked.strip() or not heard.strip():
        return False
    return bool(assist_mod._consent_proven([{"role": "assistant", "content": asked}], heard))


def run_tool(runner, name: str, arguments, allowed=None, assist_mod=None, cfg=None) -> dict:
    """One tool the realtime model called, run through Assist's own ToolRunner — every rule applies.
    `allowed`: this person's own tool names (register 1153) — any other name is refused before anything runs."""
    if allowed is not None and name not in allowed:
        return {"error": "that tool is not available to you", "_ms": 0}
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except Exception:                                        # noqa: BLE001
            return {"error": "the tool's arguments were not readable"}
    if not isinstance(arguments, dict):
        arguments = {}
    if name == "web_search" and assist_mod is not None:          # register 1159: the provider's own search, via Core
        return web_lookup(assist_mod, cfg if cfg is not None else assist_mod.load_config(), runner,
                          arguments.get("query") or "")
    t0 = time.time()
    try:
        out = runner.run(name, arguments)
    except Exception as e:                                       # noqa: BLE001
        out = {"error": str(e)[:200]}
    if not isinstance(out, dict):
        out = {"result": out}
    out.setdefault("_ms", int((time.time() - t0) * 1000))
    return out


# ── MIC-2054j — TALK LIVE TESTS ITSELF ON THE BOX (Dave 20 Dec 20:31: "Just get it finished you do all the testing and
# test, test and test and if you think it's done test again"). Core opens Talk Live exactly as the app does — its own
# session (new_session), the live voice's WebSocket, the same tools through the same ToolRunner, ask_assist through
# the same typed Assist — asks read-only questions as text, and logs every timing. Started by the platform's button
# input_button.proos_talk_live_test (server.py). The words go in as text: the hearing is the service's own.
TEST_QUESTIONS = ("What's playing in the office?", "What's the weather tomorrow?", "Is there any issues?",
                  "Who won the cricket today?")


class LiveSocket:
    """A minimal WebSocket client (the standard library only): masked text frames out, text frames in."""

    def __init__(self, url, headers, timeout=30, connect=None):
        import base64 as _b64
        import os as _os
        import socket as _socket
        import ssl as _ssl
        host, rest = url[len("wss://"):].split("/", 1)
        raw = (connect or _socket.create_connection)((host, 443), timeout=timeout)
        self.s = _ssl.create_default_context().wrap_socket(raw, server_hostname=host) if connect is None else raw
        key = _b64.b64encode(_os.urandom(16)).decode()
        req = ("GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n" % (rest, host, key))
        req += "".join("%s: %s\r\n" % kv for kv in headers.items()) + "\r\n"
        self.s.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            d = self.s.recv(4096)
            if not d:
                raise RuntimeError("the live voice closed the connection")
            resp += d
        head, self.buf = resp.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise RuntimeError("the live voice refused: %s" % head.split(b"\r\n")[0].decode(errors="replace"))

    @staticmethod
    def frame(text):
        import os as _os
        import struct as _st
        data = text.encode()
        mask = _os.urandom(4)
        n = len(data)
        if n < 126:
            hdr = bytes([0x81, 0x80 | n])
        elif n < 65536:
            hdr = bytes([0x81, 0x80 | 126]) + _st.pack(">H", n)
        else:
            hdr = bytes([0x81, 0x80 | 127]) + _st.pack(">Q", n)
        return hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))

    def _read(self, n):
        while len(self.buf) < n:
            d = self.s.recv(65536)
            if not d:
                raise RuntimeError("the live voice closed the connection")
            self.buf += d
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, obj):
        self.s.sendall(self.frame(json.dumps(obj)))

    def _frame_ready(self):
        """(header length, payload length) when a whole frame is in the buffer, else None — nothing is consumed."""
        import struct as _st
        b = self.buf
        if len(b) < 2:
            return None
        n, h = b[1] & 0x7F, 2
        if n == 126:
            if len(b) < 4:
                return None
            n, h = _st.unpack(">H", b[2:4])[0], 4
        elif n == 127:
            if len(b) < 10:
                return None
            n, h = _st.unpack(">Q", b[2:10])[0], 10
        if b[1] & 0x80:
            h += 4
        return (h, n) if len(b) >= h + n else None

    def recv(self, timeout=60):
        """The next whole message. A timeout leaves every byte read so far in the buffer (MIC-2054k: the voice test
        polls while it streams audio), so a later call carries on where this one stopped."""
        self.s.settimeout(timeout)
        while True:
            got = self._frame_ready()
            if got is None:
                d = self.s.recv(65536)                           # a timeout here consumes nothing
                if not d:
                    raise RuntimeError("the live voice closed the connection")
                self.buf += d
                continue
            h, n = got
            b1 = self.buf[0]
            payload, self.buf = self.buf[h:h + n], self.buf[h + n:]
            op = b1 & 0x0F
            if op == 8:
                raise RuntimeError("the live voice closed: %r" % payload[:120])
            if op in (9, 10):
                continue
            self._part = getattr(self, "_part", b"") + payload
            if b1 & 0x80 and op in (0, 1):
                msg, self._part = self._part, b""
                return json.loads(msg.decode())

    def close(self):
        try:
            self.s.close()
        except Exception:                                        # noqa: BLE001
            pass


def selftest(opened: dict, run_call, questions=TEST_QUESTIONS, socket_factory=None, log=print) -> list:
    """Talk Live as the app runs it, with the words given as text. `opened` is new_session's answer; run_call(name,
    arguments, heard) runs one tool exactly as Core's tool route does. Returns one reading per question."""
    if not (opened or {}).get("ok"):
        log("  [assist] TALK LIVE TEST: no session — %s" % ((opened or {}).get("error") or "no answer"))
        return []
    sess = json.loads(json.dumps(opened["session"]))
    sess.setdefault("audio", {}).setdefault("input", {})["turn_detection"] = None   # text in: no turn to detect
    t0 = time.time()
    ws = (socket_factory or LiveSocket)(opened["ws_url"], {"Authorization": "Bearer " + opened["value"]})
    out = []
    try:
        ev = ws.recv(20)
        log("  [assist] TALK LIVE TEST: connected (%s) in %d ms — %d tools, %d chars"
            % (ev.get("type"), (time.time() - t0) * 1000, len(sess.get("tools") or []), len(json.dumps(sess))))
        ws.send({"type": "session.update", "session": sess})
        while True:
            ev = ws.recv(20)
            if ev.get("type") == "error":
                log("  [assist] TALK LIVE TEST: settings refused — %s" % json.dumps(ev.get("error"))[:300])
                return out
            if ev.get("type") == "session.updated":
                break
        for q in questions:
            r = {"asked": q, "tools": [], "said": "", "first_word_s": None, "error": None}
            a = time.time()
            ws.send({"type": "conversation.item.create", "item": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": q}]}})
            ws.send({"type": "response.create"})
            for _round in range(4):
                calls, text = [], ""
                while True:
                    ev = ws.recv(120)
                    t = ev.get("type")
                    if t == "response.output_text.delta" and r["first_word_s"] is None:
                        r["first_word_s"] = round(time.time() - a, 2)
                    elif t == "response.function_call_arguments.done":
                        calls.append(ev)
                    elif t == "response.output_text.done":
                        text += ev.get("text") or ""
                    elif t == "error":
                        r["error"] = json.dumps(ev.get("error"))[:300]
                    elif t == "response.done":
                        resp = ev.get("response") or {}
                        if resp.get("status") not in (None, "completed"):
                            r["error"] = "%s %s" % (resp.get("status"), json.dumps(resp.get("status_details"))[:200])
                        break
                if text.strip():
                    r["said"] = (r["said"] + " " + text.strip()).strip()
                if not calls:
                    break
                for c in calls:
                    b = time.time()
                    res = run_call(c.get("name"), c.get("arguments") or "{}", q) or {}
                    r["tools"].append({"name": c.get("name"), "ms": int((time.time() - b) * 1000),
                                       "error": (str(res.get("error"))[:160] if res.get("error") else None)})
                    ws.send({"type": "conversation.item.create", "item": {
                        "type": "function_call_output", "call_id": c.get("call_id"),
                        "output": json.dumps(res, default=str)[:12000]}})
                ws.send({"type": "response.create"})
            r["total_s"] = round(time.time() - a, 2)
            log("  [assist] TALK LIVE TEST: \"%s\" → %s → first words %ss, done %ss%s — said: %s"
                % (q, ", ".join("%s %dms%s" % (x["name"], x["ms"], " ERROR " + x["error"] if x["error"] else "")
                                for x in r["tools"]) or "no tool", r["first_word_s"], r["total_s"],
                   " ERROR " + r["error"] if r["error"] else "", r["said"][:240]))
            out.append(r)
    finally:
        ws.close()
    return out


# MIC-2054k — THE HEARING AND THE SPEAKING, MEASURED ON THE BOX. The question is spoken by the home's own voice as 24 kHz
# audio (speak_pcm) and streamed in real time into the live voice with the app's own turn detection; the clock starts
# when the speech ends. Then as the app does (1203): the caption is answered (response.create), tools run through Core,
# and the first whole sentence is made into the home's voice (speak_time) — "you stop talking → first sound".
VOICE_QUESTIONS = ("What's the weather tomorrow?", "What's playing in the office?")
_SENTENCE_END = (". ", "? ", "! ", ".\n", "?\n", "!\n")


def _first_sentence(text):
    t = text.strip()
    for i, ch in enumerate(t):
        if ch in ".?!" and (i + 1 == len(t) or t[i + 1] in " \n"):
            if i + 1 < len(t) or text.endswith((" ", "\n")):
                return t[:i + 1]
    return None


def selftest_voice(opened: dict, run_call, speak_pcm, speak_time, questions=VOICE_QUESTIONS, socket_factory=None,
                   log=print, pace=0.1) -> list:
    """Returns one reading per question: heard, stopped_s, heard_s, first_sentence, first_sentence_s, speak_s,
    first_sound_s, tools, error. Times are seconds after the spoken question ended."""
    import base64 as _b64
    import socket as _socket
    if not (opened or {}).get("ok"):
        log("  [assist] TALK LIVE VOICE TEST: no session — %s" % ((opened or {}).get("error") or "no answer"))
        return []
    sess = json.loads(json.dumps(opened["session"]))
    ws = (socket_factory or LiveSocket)(opened["ws_url"], {"Authorization": "Bearer " + opened["value"]})
    quiet = (TimeoutError, _socket.timeout)
    out = []

    def poll(t):
        try:
            return ws.recv(t)
        except quiet:
            return None
    try:
        ws.recv(20)
        ws.send({"type": "session.update", "session": sess})
        while True:
            ev = ws.recv(20)
            if ev.get("type") == "error":
                log("  [assist] TALK LIVE VOICE TEST: settings refused — %s" % json.dumps(ev.get("error"))[:300])
                return out
            if ev.get("type") == "session.updated":
                break
        for q in questions:
            r = {"asked": q, "heard": None, "stopped_s": None, "heard_s": None, "first_sentence": None,
                 "first_sentence_s": None, "speak_s": None, "first_sound_s": None, "tools": [], "error": None,
                 "first_audio_s": None, "events": {}}
            try:
                pcm = speak_pcm(q) or b""
            except Exception as e:                               # noqa: BLE001
                r["error"] = "the home's voice could not say it: %s" % str(e)[:120]
                log("  [assist] TALK LIVE VOICE TEST: \"%s\" — %s" % (q, r["error"]))
                out.append(r)
                continue
            chunk = 4800                                         # 100 ms of 24 kHz 16-bit mono
            for i in range(0, len(pcm), chunk):
                ws.send({"type": "input_audio_buffer.append", "audio": _b64.b64encode(pcm[i:i + chunk]).decode()})
                if pace:
                    time.sleep(pace)
            t_end = time.time()
            silence = _b64.b64encode(b"\x00" * chunk).decode()
            # the person has stopped: the line carries silence, as a real microphone does, until the caption is in
            while r["heard"] is None and time.time() - t_end < 8:
                ws.send({"type": "input_audio_buffer.append", "audio": silence})
                deadline = time.time() + (pace or 0.01)
                while True:
                    ev = poll(max(0.005, deadline - time.time()))
                    if ev is None:
                        break
                    t = ev.get("type")
                    if t == "input_audio_buffer.speech_stopped" and r["stopped_s"] is None:
                        r["stopped_s"] = round(time.time() - t_end, 2)
                    elif t == "conversation.item.input_audio_transcription.completed":
                        r["heard"] = (ev.get("transcript") or "").strip()
                        r["heard_s"] = round(time.time() - t_end, 2)
                        break
                    elif t == "error":
                        r["error"] = json.dumps(ev.get("error"))[:200]
                    if time.time() >= deadline:
                        break
            if r["heard"] is None:
                r["error"] = r["error"] or "nothing was heard within 8 s of the end of speech"
            else:
                ws.send({"type": "response.create"})              # 1203: the app hands the caption over
                text = ""
                for _round in range(4):
                    calls = []
                    while True:
                        ev = ws.recv(120)
                        t = ev.get("type")
                        r["events"][t] = r["events"].get(t, 0) + 1          # MIC-2054l: what the service sends
                        if t and t.endswith("audio.delta") and "backchannel" not in t and r["first_audio_s"] is None:
                            r["first_audio_s"] = round(time.time() - t_end, 2)
                        if t == "response.output_audio_transcript.delta":   # the streaming voice's words
                            t, ev = "response.output_text.delta", {"delta": ev.get("delta")}
                        elif t == "response.output_audio_transcript.done":
                            t, ev = "response.output_text.done", {"text": ev.get("transcript")}
                        if t == "response.output_text.delta":
                            text += ev.get("delta") or ""
                            if r["first_sentence"] is None:
                                fs = _first_sentence(text)
                                if fs:
                                    r["first_sentence"], r["first_sentence_s"] = fs, round(time.time() - t_end, 2)
                        elif t == "response.output_text.done":
                            if r["first_sentence"] is None and (ev.get("text") or "").strip():
                                fs = _first_sentence((ev.get("text") or "").strip() + " ") or ev["text"].strip()
                                r["first_sentence"], r["first_sentence_s"] = fs, round(time.time() - t_end, 2)
                            text += " "
                        elif t == "response.function_call_arguments.done":
                            calls.append(ev)
                        elif t == "error":
                            r["error"] = json.dumps(ev.get("error"))[:200]
                        elif t == "response.done":
                            break
                    if not calls:
                        break
                    for c in calls:
                        b = time.time()
                        res = run_call(c.get("name"), c.get("arguments") or "{}", r["heard"]) or {}
                        r["tools"].append("%s %dms" % (c.get("name"), (time.time() - b) * 1000))
                        ws.send({"type": "conversation.item.create", "item": {
                            "type": "function_call_output", "call_id": c.get("call_id"),
                            "output": json.dumps(res, default=str)[:12000]}})
                    ws.send({"type": "response.create"})
                if r["first_audio_s"] is not None:
                    r["first_sound_s"] = r["first_audio_s"]                 # the service speaks as it writes
                elif r["first_sentence"]:
                    try:
                        r["speak_s"] = round(float(speak_time(r["first_sentence"])), 2)
                        r["first_sound_s"] = round(r["first_sentence_s"] + r["speak_s"], 2)
                    except Exception as e:                       # noqa: BLE001
                        r["error"] = "the home's voice could not say the answer: %s" % str(e)[:120]
            log("  [assist] TALK LIVE VOICE TEST: \"%s\" heard \"%s\" — after you stop: knew %ss, caption %ss, "
                "%s, first sentence %ss, voice made it in %ss → FIRST SOUND %ss%s — \"%s\""
                % (q, r["heard"], r["stopped_s"], r["heard_s"], ", ".join(r["tools"]) or "no tool",
                   r["first_sentence_s"], r["speak_s"], r["first_sound_s"],
                   " ERROR " + r["error"] if r["error"] else "", (r["first_sentence"] or "")[:160]))
            if r["first_audio_s"] is not None or "audio" in (sess.get("output_modalities") or []):
                log("  [assist] TALK LIVE VOICE TEST (streaming voice): first audio %ss — events %s"
                    % (r["first_audio_s"], json.dumps(r["events"], sort_keys=True)[:600]))
            out.append(r)
            time.sleep(pace * 5 if pace else 0)
    finally:
        ws.close()
    return out


# MIC-2054q — TALK-OVER, MEASURED ON THE BOX. A question with a long answer; once the voice has started answering, a
# second question is spoken over it — as the page does: the hearing goes strict while the voice speaks (1174), and when
# the person is heard the page stops the phone's player, cancels the answer and goes back to normal hearing. Measured:
# when the cut-in was heard, whether the service's answer stopped (and any audio still sent after), the second caption,
# and the second answer's first audio after the person stops.
CUT_FIRST = "Tell me about the weather for the next few days."
CUT_SECOND = "Actually, what's playing in the office?"


def selftest_cut_in(opened: dict, run_call, speak_pcm, first_q=CUT_FIRST, cut_q=CUT_SECOND, socket_factory=None,
                    log=print, pace=0.1) -> dict:
    import base64 as _b64
    import socket as _socket
    r = {"first_audio_s": None, "cut_heard_s": None, "stopped": None, "audio_after_cut": 0, "late_audio_s": None,
         "cut_caption": None, "second_first_audio_s": None, "error": None}
    if not (opened or {}).get("ok"):
        log("  [assist] TALK LIVE CUT-IN TEST: no session — %s" % ((opened or {}).get("error") or "no answer"))
        return r
    sess = json.loads(json.dumps(opened["session"]))
    vad = (opened.get("vad") or {})
    ws = (socket_factory or LiveSocket)(opened["ws_url"], {"Authorization": "Bearer " + opened["value"]})
    quiet = (TimeoutError, _socket.timeout)
    chunk = 4800
    silence = _b64.b64encode(b"\x00" * chunk).decode()

    def poll(t):
        try:
            return ws.recv(t)
        except quiet:
            return None

    def answer_tools(ev, heard):
        res = run_call(ev.get("name"), ev.get("arguments") or "{}", heard) or {}
        ws.send({"type": "conversation.item.create", "item": {"type": "function_call_output", "call_id": ev.get("call_id"),
                                                              "output": json.dumps(res, default=str)[:12000]}})
    try:
        ws.recv(20)
        ws.send({"type": "session.update", "session": sess})
        while True:
            ev = ws.recv(20)
            if ev.get("type") in ("session.updated", "error"):
                break
        # 1 — the first question, then silence until its caption
        pcm = speak_pcm(first_q) or b""
        for i in range(0, len(pcm), chunk):
            ws.send({"type": "input_audio_buffer.append", "audio": _b64.b64encode(pcm[i:i + chunk]).decode()})
            if pace:
                time.sleep(pace)
        t_end, heard = time.time(), None
        while heard is None and time.time() - t_end < 8:
            ws.send({"type": "input_audio_buffer.append", "audio": silence})
            ev = poll(pace or 0.01)
            while ev is not None:
                if ev.get("type") == "conversation.item.input_audio_transcription.completed":
                    heard = (ev.get("transcript") or "").strip()
                    break
                ev = poll(0.005)
        if heard is None:
            r["error"] = "the first question was not heard"
            return r
        ws.send({"type": "response.create"})
        # 2 — wait for the voice to start answering (tools answered as Core does)
        pending = 0
        while r["first_audio_s"] is None and time.time() - t_end < 30:
            ev = ws.recv(30)
            t = ev.get("type")
            if t == "response.output_audio.delta":
                r["first_audio_s"] = round(time.time() - t_end, 2)
            elif t == "response.function_call_arguments.done":
                answer_tools(ev, heard)
                pending += 1
            elif t == "response.done" and pending:
                pending = 0
                ws.send({"type": "response.create"})
        if r["first_audio_s"] is None:
            r["error"] = "the voice never started answering"
            return r
        if vad.get("speaking"):                                      # 1174: strict hearing while the voice speaks
            ws.send({"type": "session.update", "session": {"type": "realtime",
                                                           "audio": {"input": {"turn_detection": vad["speaking"]}}}})
        time.sleep(0.6 if pace else 0)                               # the voice has been speaking a moment
        # 3 — talk over it
        cut = speak_pcm(cut_q) or b""
        t_cut, t_heard = time.time(), None

        def take(ev):
            nonlocal t_heard
            t = ev.get("type")
            if t == "input_audio_buffer.speech_started" and t_heard is None:
                t_heard = time.time()
                r["cut_heard_s"] = round(t_heard - t_cut, 2)
                ws.send({"type": "response.cancel"})                 # the page, as built: stop the answer
                if vad.get("normal"):
                    ws.send({"type": "session.update", "session": {"type": "realtime",
                                                                   "audio": {"input": {"turn_detection": vad["normal"]}}}})
            elif t == "response.output_audio.delta" and t_heard is not None:
                r["audio_after_cut"] += 1
                r["late_audio_s"] = round(time.time() - t_heard, 2)
            elif t == "response.done" and t_heard is not None and r["stopped"] is None:
                r["stopped"] = (ev.get("response") or {}).get("status")
            elif t == "conversation.item.input_audio_transcription.completed" and t_heard is not None:
                r["cut_caption"] = (ev.get("transcript") or "").strip()
        for i in range(0, len(cut), chunk):
            ws.send({"type": "input_audio_buffer.append", "audio": _b64.b64encode(cut[i:i + chunk]).decode()})
            if pace:
                time.sleep(pace)
            ev = poll(0.005)
            while ev is not None:
                take(ev)
                ev = poll(0.005)
        t_end2 = time.time()
        while r["cut_caption"] is None and time.time() - t_end2 < 8:
            ws.send({"type": "input_audio_buffer.append", "audio": silence})
            ev = poll(pace or 0.01)
            while ev is not None:
                take(ev)
                ev = poll(0.005)
        if r["cut_caption"] is None:
            r["error"] = "the cut-in was not captioned" + ("" if t_heard else " (not even heard)")
        else:
            # 4 — the new question answered
            ws.send({"type": "response.create"})
            pending = 0
            while time.time() - t_end2 < 30:
                ev = ws.recv(30)
                t = ev.get("type")
                if t == "response.output_audio.delta" and r["second_first_audio_s"] is None:
                    r["second_first_audio_s"] = round(time.time() - t_end2, 2)
                elif t == "response.function_call_arguments.done":
                    answer_tools(ev, r["cut_caption"])
                    pending += 1
                elif t == "response.done":
                    if pending:
                        pending = 0
                        ws.send({"type": "response.create"})
                    elif r["second_first_audio_s"] is not None:
                        break
    except Exception as e:                                           # noqa: BLE001
        r["error"] = str(e)[:200]
    finally:
        ws.close()
        log("  [assist] TALK LIVE CUT-IN TEST: voice started %ss after the first question; talked over → heard in %ss, "
            "the answer %s, %d audio chunk(s) still came after (last %ss after); new question \"%s\" → its first sound "
            "%ss after you stop%s"
            % (r["first_audio_s"], r["cut_heard_s"], r["stopped"] or "NOT stopped", r["audio_after_cut"], r["late_audio_s"],
               r["cut_caption"], r["second_first_audio_s"], " ERROR " + r["error"] if r["error"] else ""))
    return r

