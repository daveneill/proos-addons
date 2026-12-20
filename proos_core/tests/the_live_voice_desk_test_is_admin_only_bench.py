"""THE LIVE VOICE DESK TEST — ON CONNECT'S ADMIN PAGES ONLY (register 2052, 20 Dec 2026).
Run: python3 tests/the_live_voice_desk_test_is_admin_only_bench.py

Dave 08:13 "yes": the room mic's conversation tried on his desk before any hardware (order step 2,
docs/ProOS_Room_Mic_Review_2026-12-20.md). A page on Connect's admin pages (office address + admin sign-in) joins a live
Inworld session with a token Connect mints; a hard question is handed up to Claude Opus through Connect's own Claude key
(Inworld's free plan refuses Opus — read 2052, 08:14).

DRIVEN — the real Connect relay over real HTTP, with the real admin sign-in check; Inworld and Anthropic stood in:
 1. the page, the token door and the hand-up door are refused without the admin sign-in
 2. signed in: the page is served — Join, the 'oai-events' channel Inworld's WebRTC doc names — and holds no key
 3. the token door gives {token, expires, ice servers, Inworld's calls address, the Haiku model} — never the key,
    never cached — and is counted under 'admin-desk', not under any home
 4. no Inworld key → said (503); Inworld refuses → said (502)
 5. the hand-up goes to Anthropic with ProOS's Claude key and the installer model (Opus), the box's words only, and
    comes back as plain text; counted with its cost under 'admin-desk'; no Claude key → said; an empty question → 400
 6. the admin page's Live Voice card offers Open Desk Test only once the Inworld key is set
 7. (2052e) the desk test's timings are kept on Connect — numbers and the setting only, never words; admin only
"""
import http.client
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
_D = tempfile.mkdtemp(prefix="proos_desk_")
os.environ["PROOS_CONNECT_DIR"] = os.path.join(_D, "connect")
os.environ["PROOS_CONNECT_HOMES"] = os.path.join(_D, "pub", "homes.caddy")
import importlib.util                                                # noqa: E402

RELAY_DIR = os.path.join(HERE, "..", "..", "connect", "relay")
sys.path.insert(0, RELAY_DIR)
_spec = importlib.util.spec_from_file_location("relay", os.path.join(RELAY_DIR, "relay.py"))
relay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(relay)
G = relay.gateway

passed = failed = 0


def ok(c, m):
    global passed, failed
    if c:
        passed += 1
        print("  ok  " + m)
    else:
        failed += 1
        print("  FAIL " + m)


relay.publish_homes = lambda st=None: "skipped"
relay.time.sleep = lambda s: None
srv = relay.ThreadingHTTPServer(("127.0.0.1", 0), relay.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:%d" % srv.server_address[1]

st = relay.load()
st["admin"] = relay._h("a-long-admin-password")
st["boxes"]["px-good"] = {"secret_hash": relay._h("s-px-good"), "status": "approved", "plan": "active", "name": "Home"}
relay.save(st)
relay._sessions["ADM"] = relay.time.time() + 3600        # a real admin sign-in, checked by the real _admin_ok


def call(method, path, body=None, admin=True, ctype="application/json", hdr_out=None):
    h = {"Content-Type": ctype}
    if admin:
        h["Cookie"] = "pc=ADM"
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(B + path, data=data, method=method, headers=h)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=10) as r:
            if hdr_out is not None:
                hdr_out.update({k.lower(): v for k, v in r.headers.items()})
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        if hdr_out is not None:
            hdr_out.update({k.lower(): v for k, v in e.headers.items()})
        return e.code, e.read()


def js(b):
    try:
        return json.loads(b or b"{}")
    except Exception:                                            # noqa: BLE001
        return {}


# ── Inworld stood in ─────────────────────────────────────────────────────────
INW = {"mint": 200}
ASKED = []


class FakeInworld:
    def __init__(self, host, timeout=None):
        self.host = host

    def request(self, method, path, body=None, headers=None):
        ASKED.append((self.host, method, path, dict(headers or {})))
        self.path = path

    def getresponse(self):
        if self.path == "/v1/realtime/ice-servers":
            s, b = 200, {"ice_servers": [{"urls": ["stun:stun.example:3478"]},
                                         {"urls": ["turn:turn.example:3478"], "username": "u", "credential": "c"}]}
        else:
            s, b = INW["mint"], ({"token": "eyJ.DESK", "type": "Bearer", "expirationTime": "2026-12-20T12:00:00Z",
                                  "sessionId": "ws:1"} if INW["mint"] == 200 else {"error": "no"})

        class R:
            status = s

            def read(self_inner):
                return json.dumps(b).encode()
        return R()

    def close(self):
        pass


_real_https = http.client.HTTPSConnection
http.client.HTTPSConnection = FakeInworld

# ── Anthropic stood in ───────────────────────────────────────────────────────
SEEN = []


class AResp:
    status = 200

    def __init__(self, body, status=200):
        self.body, self.status = body, status

    def read(self, n=-1):
        return self.body

    def getheader(self, k, d=None):
        return "application/json" if k.lower() == "content-type" else d


class AConn:
    def close(self):
        pass


ANSWER = {"content": [{"type": "text", "text": "Check the amp's standby first, "}, {"type": "text", "text": "then its input."}],
          "usage": {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 0}}


def fake_open(prov, rest, body, headers, key, timeout=180):
    SEEN.append({"prov": prov, "rest": rest, "body": js(body), "headers": dict(headers), "key": key})
    return AConn(), AResp(json.dumps(ANSWER).encode())


G.open_provider = fake_open

IKEY, AKEY = "aW53b3JsZC1ERVNLOnNlY3JldA==", "sk-ant-PROOS-OWN"

# 1 · refused without the admin sign-in
code, b = call("GET", "/admin/livetest", admin=False)
ok(code == 303 and b"oai-events" not in b, "1 · the page without the admin sign-in: sent to sign in (%s)" % code)
code, b = call("GET", "/admin/livetest/config", admin=False)
ok(code == 403 and "token" not in js(b), "1 · the token door without the admin sign-in: 403 (%s)" % code)
code, b = call("POST", "/admin/livetest/senior", {"question": "x"}, admin=False)
ok(code == 403 and not SEEN, "1 · the hand-up without the admin sign-in: 403, Anthropic not asked (%s)" % code)
code, b = call("GET", "/admin/livetest/config", admin=False, hdr_out=None)
ok(not ASKED, "1 · Inworld never asked without the admin sign-in")

# 2 · the page
code, b = call("GET", "/admin/livetest")
page = b.decode("utf-8", "replace")
ok(code == 200 and "oai-events" in page and ">Join<" in page, "2 · signed in: the page is served (%s)" % code)
ok(IKEY not in page and AKEY not in page, "2 · the page holds no key")

# 6 (before) · no Open Desk Test until the key is set
code, b = call("GET", "/admin")
ok(code == 200 and "Open Desk Test" not in b.decode(), "6 · no Open Desk Test while the Inworld key is not set")

# 4 · no Inworld key
code, b = call("GET", "/admin/livetest/config")
ok(code == 503 and "not set up" in (js(b).get("error") or ""), "4 · no Inworld key: said (%s)" % code)

st = relay.load()
st.setdefault("keys", {}).update({"inworld": IKEY})
relay.save(st)

# 3 · the token door
h = {}
code, b = call("GET", "/admin/livetest/config", hdr_out=h)
d = js(b)
ok(code == 200 and d.get("token") == "eyJ.DESK" and d.get("expires") == "2026-12-20T12:00:00Z",
   "3 · a token and its expiry (%s)" % code)
ok(isinstance(d.get("ice_servers"), list) and len(d["ice_servers"]) == 2, "3 · Inworld's ICE servers passed on")
ok(d.get("calls_url") == "https://api.inworld.ai/v1/realtime/calls", "3 · Inworld's calls address (%s)" % d.get("calls_url"))
ok(d.get("model") == "anthropic/claude-haiku-5-5", "3 · the conversation model is Haiku 5.5 (%s)" % d.get("model"))
ok(IKEY.encode() not in b and "sessionId" not in d, "3 · never the key, nothing else of Inworld's answer")
ok(h.get("cache-control") == "no-store", "3 · not cached (%s)" % h.get("cache-control"))
paths = [a[2] for a in ASKED]
ok("/v1/sessionTokens/token:generate" in paths and "/v1/realtime/ice-servers" in paths
   and all(a[3].get("Authorization") == "Basic " + IKEY for a in ASKED), "3 · Inworld asked with ProOS's key, Basic")
st = relay.load()
month = relay.time.strftime("%Y-%m")
led = (st.get("ledger") or {}).get(month) or {}
ok((led.get("admin-desk") or {}).get("live:desk", {}).get("calls") == 1, "3 · counted under admin-desk")
ok(not (led.get("px-good") or {}).get("live:desk"), "3 · not counted against any home")

# 4 · Inworld refuses
INW["mint"] = 401
code, b = call("GET", "/admin/livetest/config")
ok(code == 502 and "token" not in js(b), "4 · Inworld refuses: said, no token (%s)" % code)
INW["mint"] = 200

# 6 (after) · Open Desk Test offered
code, b = call("GET", "/admin")
ok("Open Desk Test" in b.decode() and 'href="/admin/livetest"' in b.decode(), "6 · Open Desk Test offered once the key is set")

# 5 · the hand-up
code, b = call("POST", "/admin/livetest/senior", {"question": "The Family Room amp has no sound — what first?"})
ok(code == 503 and "Claude" in (js(b).get("error") or "") and not SEEN, "5 · no Claude key: said (%s)" % code)
st = relay.load()
st["keys"]["anthropic"] = AKEY
relay.save(st)
code, b = call("POST", "/admin/livetest/senior", {"question": "   "})
ok(code == 400 and not SEEN, "5 · an empty question: 400 (%s)" % code)
code, b = call("POST", "/admin/livetest/senior", {"question": "The Family Room amp has no sound — what first?"})
d = js(b)
ok(code == 200 and d.get("answer") == "Check the amp's standby first, then its input.", "5 · the answer comes back as plain text (%s)" % d)
s = SEEN[-1] if SEEN else {}
ok(s.get("prov") == "anthropic" and s.get("rest") == "/v1/messages" and s.get("key") == AKEY, "5 · to Anthropic with ProOS's key")
ok((s.get("body") or {}).get("model") == "claude-opus-5-5", "5 · the installer model, Opus (%s)" % (s.get("body") or {}).get("model"))
msgs = (s.get("body") or {}).get("messages") or []
ok(len(msgs) == 1 and "amp has no sound" in json.dumps(msgs), "5 · the question is what is sent")
ok(AKEY.encode() not in b, "5 · the key never comes back")
st = relay.load()
row = (((st.get("ledger") or {}).get(month) or {}).get("admin-desk") or {}).get("ai:claude-opus-5-5") or {}
ok(row.get("calls") == 1 and abs(row.get("usd", 0) - (1000 * 4 + 100 * 20) / 1e6) < 1e-9,
   "5 · counted with its cost under admin-desk (%s)" % row)

# 7 · register 2052e — the tuning round's timings are kept on Connect: numbers only, admin only
code, b = call("POST", "/admin/livetest/readings", {"kind": "turn", "total": 2400}, admin=False)
ok(code == 403, "7 · timings without the admin sign-in: 403 (%s)" % code)
code, b = call("POST", "/admin/livetest/readings",
               {"kind": "turn", "mode": "sil300", "hush": True, "rtt_ms": 182, "total": 1510, "decide": 410, "think": 690,
                "voice": 410, "transcript": "turn the office lights off", "evil": "x" * 50, "heard": "not a number"})
ok(code == 200, "7 · timings kept (%s)" % code)
code, b = call("POST", "/admin/livetest/readings", {"kind": "cut", "mode": "sem_high", "hush": False, "total": 2112, "heard": 650})
path = os.path.join(os.environ["PROOS_CONNECT_DIR"], "livetest", "readings.jsonl")
rows = [json.loads(l) for l in open(path)] if os.path.exists(path) else []
ok(len(rows) == 2, "7 · two rows kept (%s)" % len(rows))
r0 = rows[0] if rows else {}
ok(r0.get("total") == 1510 and r0.get("decide") == 410 and r0.get("think") == 690 and r0.get("voice") == 410
   and r0.get("mode") == "sil300" and r0.get("hush") is True and r0.get("rtt_ms") == 182 and r0.get("kind") == "turn"
   and isinstance(r0.get("at"), int), "7 · the numbers, the setting and the time are kept (%s)" % r0)
ok("transcript" not in r0 and "evil" not in r0 and "heard" not in r0 and "office" not in json.dumps(rows),
   "7 · never words, never an unknown field, never a non-number")
code, b = call("POST", "/admin/livetest/readings", {"kind": "turn", "mode": "mine300", "total": 1200, "decide": 290})
rows = [json.loads(l) for l in open(path)]
ok(code == 200 and rows[-1].get("mode") == "mine300" and rows[-1].get("decide") == 290,
   "7 · (2052g) 'the mic decides' is a setting Connect keeps (%s)" % rows[-1])
code, b = call("POST", "/admin/livetest/readings", {"kind": "rm -rf", "total": 1})
ok(code == 400, "7 · an unknown kind is refused (%s)" % code)

http.client.HTTPSConnection = _real_https
srv.shutdown()
print("\n%d checks passed, %d failed" % (passed, failed))
sys.exit(1 if failed else 0)
