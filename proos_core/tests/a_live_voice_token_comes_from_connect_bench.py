"""THE ROOM MIC'S LIVE VOICE: ITS KEY LIVES ON CONNECT; A BOX GETS ONLY A SHORT-LIVED TOKEN (register 2051, 20 Dec 2026).
Run: python3 tests/a_live_voice_token_comes_from_connect_bench.py

Dave 20 Dec 07:51–07:55: ProOS ships like Josh.ai — one ProOS account, never one per unit; "setup the connection on
ProConnect". The room mic's live conversation runs on Inworld's Realtime API (docs/ProOS_Room_Mic_Review_2026-12-20.md
§7). Inworld's documented pattern: the backend holds the API key and mints a session token (POST
https://api.inworld.ai/v1/sessionTokens/token:generate, Basic <key>, body {}); the device connects with the token.

DRIVEN — the real Connect relay (LIVE/connect/relay/relay.py + gateway.py) over real HTTP, Inworld stood in:
 1. no Inworld key on Connect → said plainly (503)
 2. an unknown box, a pending box and a suspended home get no token (403)
 3. an approved box gets {token, expires} — Inworld asked with ProOS's key, Basic, body {}; the key never comes back;
    nothing else of Inworld's answer comes back; not cached (no-store)
 4. Inworld refuses → said (502), no token, nothing counted
 5. the ledger counts one 'live' token per box per month — and the month's totals carry it
 6. the admin page: an Inworld Key row (Set / Not Set, never a character of it) in a Live Voice card; a key Inworld
    refuses is not saved; a good one is
 7. the box is told whether Connect can give it a live voice (ready.live_voice)
"""
import http.client
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
_D = tempfile.mkdtemp(prefix="proos_live_")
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
for bid, status, plan in (("px-good", "approved", "active"), ("px-wait", "pending", "trial"),
                          ("px-off", "approved", "suspended")):
    st["boxes"][bid] = {"secret_hash": relay._h("s-" + bid), "status": status, "plan": plan, "name": bid}
relay.save(st)


def call(method, path, body=None, box="px-good", headers_out=None):
    h = {"Content-Type": "application/json"}
    if box:
        h.update({"X-ProOS-Box": box, "Authorization": "Bearer s-" + box})
    req = urllib.request.Request(B + path, data=json.dumps(body).encode() if body is not None else None,
                                 method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            if headers_out is not None:
                headers_out.update({k.lower(): v for k, v in r.headers.items()})
            data = r.read()
            return r.status, json.loads(data or b"{}"), data
    except urllib.error.HTTPError as e:
        data = e.read()
        return e.code, json.loads(data or b"{}"), data


# ── Inworld stood in (only api.inworld.ai is answered; the bench's own HTTP is plain, so untouched) ──────────────────
ASKED = []
INWORLD = {"status": 200, "body": {"token": "eyJ.LIVE.TOKEN", "type": "Bearer",
                                   "expirationTime": "2026-12-20T12:00:00Z", "sessionId": "proos:1f0d8e9a"}}


class FakeInworld:
    def __init__(self, host, timeout=None):
        self.host = host

    def request(self, method, path, body=None, headers=None):
        ASKED.append({"host": self.host, "method": method, "path": path, "body": body, "headers": dict(headers or {})})

    def getresponse(self):
        s, b = INWORLD["status"], INWORLD["body"]

        class R:
            status = s

            def read(self_inner):
                return json.dumps(b).encode()
        return R()

    def close(self):
        pass


_real_https = http.client.HTTPSConnection
http.client.HTTPSConnection = FakeInworld

KEY = "aW53b3JsZC1QUk9PUy1LRVk6c2VjcmV0"          # stands in for the Base64 key from Inworld's Portal

# 1 · no key yet
code, r, _ = call("POST", "/v1/voice/live/token", {})
ok(code == 503 and "not set up" in (r.get("error") or ""), "1 · no Inworld key on Connect: said plainly (%s)" % code)
ok(not ASKED, "1 · Inworld not asked without a key")

st = relay.load()
st.setdefault("keys", {})["inworld"] = KEY
relay.save(st)

# 2 · who gets nothing
for who, why in (("px-nobody", "unknown"), ("px-wait", "pending"), ("px-off", "suspended")):
    code, r, _ = call("POST", "/v1/voice/live/token", {}, box=who)
    ok(code == 403, "2 · a %s box gets no token (%s)" % (why, code))
code, r, _ = call("POST", "/v1/voice/live/token", {}, box=None)
ok(code == 403, "2 · no box at all gets no token (%s)" % code)
ok(not ASKED, "2 · Inworld never asked for a box that is not served")

# 3 · an approved box
hdrs = {}
code, r, raw = call("POST", "/v1/voice/live/token", {}, headers_out=hdrs)
ok(code == 200, "3 · approved box: 200 (%s)" % code)
# RE-PINNED WITH CAUSE (MIC-2054, 20 Dec): a browser's WebRTC call to Inworld also needs Inworld's connection servers and
# its calls address (Inworld's WebRTC doc), and the box must know the model — so the door hands those too. Still never
# the key, never Inworld's session id.
ok(set(r) == {"token", "expires", "ice_servers", "calls_url", "model"} and r["token"] == "eyJ.LIVE.TOKEN"
   and r["expires"] == "2026-12-20T12:00:00Z" and r["calls_url"] == "https://api.inworld.ai/v1/realtime/calls"
   and r["model"] == "anthropic/claude-haiku-5-5" and isinstance(r["ice_servers"], list) and "sessionId" not in r,
   "3 · the box gets the token, its expiry, the connection servers, the calls address and the model — nothing else (%s)" % r)
ok(KEY.encode() not in raw, "3 · ProOS's Inworld key never comes back to the box")
ok(hdrs.get("cache-control") == "no-store", "3 · not cached (%s)" % hdrs.get("cache-control"))
a = next((x for x in ASKED if x.get("path") == "/v1/sessionTokens/token:generate"), {})
ok(a.get("host") == "api.inworld.ai" and a.get("method") == "POST"
   and a.get("path") == "/v1/sessionTokens/token:generate", "3 · Inworld's own mint door was asked (%s)" % a.get("path"))
ok((a.get("headers") or {}).get("Authorization") == "Basic " + KEY, "3 · asked with ProOS's key, Basic")
ok(json.loads(a.get("body") or b"null") == {}, "3 · body {} — a token for ProOS's own workspace")

# 4 · Inworld refuses
n_before = len(ASKED)
INWORLD.update(status=401, body={"error": "unauthorized"})
code, r, raw = call("POST", "/v1/voice/live/token", {})
ok(code == 502 and "Inworld" in (r.get("error") or "") and "token" not in r,
   "4 · Inworld refused: said, no token (%s %s)" % (code, r))
ok(len(ASKED) == n_before + 1, "4 · asked once")
INWORLD.update(status=200, body={"token": "eyJ.LIVE.TOKEN", "expirationTime": "2026-12-20T12:00:00Z"})

# 5 · the ledger
st = relay.load()
month = relay.time.strftime("%Y-%m")
row = ((st.get("ledger") or {}).get(month) or {}).get("px-good", {}).get("live:token") or {}
ok(row.get("calls") == 1, "5 · one live token counted for px-good — the refused one not (%s)" % row.get("calls"))
tot = G.month_totals(st).get("px-good") or {}
ok(tot.get("live") == 1, "5 · the month's totals carry it (%s)" % tot.get("live"))
for who in ("px-wait", "px-off", "px-nobody"):
    ok(not (((st.get("ledger") or {}).get(month) or {}).get(who) or {}).get("live:token"),
       "5 · nothing counted for %s" % who)

# 7 · ready
ok(G.ready({"inworld": KEY}).get("live_voice") is True and G.ready({}).get("live_voice") is False,
   "7 · ready.live_voice follows the key")
code, r, _ = call("GET", "/v1/ai/policy")
ok(code == 200 and (r.get("ready") or {}).get("live_voice") is True, "7 · the box is told (%s)" % r.get("ready"))

# 6 · the admin page
ok("inworld" in G.KEY_NAMES, "6 · inworld is a key Connect keeps")
ok(G.keys_view({"inworld": KEY}).get("inworld") is True and G.keys_view({}).get("inworld") is False,
   "6 · the page sees Set / Not Set only")
INWORLD.update(status=401, body={})
good, words = G.check_key("inworld", "bad-key")
ok(good is False and words, "6 · a key Inworld refuses is not good (%s)" % words)
INWORLD.update(status=200, body={"token": "eyJ.CHECK", "expirationTime": "2026-12-20T12:00:00Z"})
good, words = G.check_key("inworld", KEY)
ok(good is True, "6 · a key Inworld accepts is good (%s)" % words)

# drive the real admin page: sign in, read it, save a refused key, save a good key
relay._sessions["adm"] = relay.time.time() + 3600
st = relay.load()
st["admin"] = st.get("admin") or relay._h("pw")
st["keys"].pop("inworld", None)
relay.save(st)


def admin(method, path, form=None):
    req = urllib.request.Request(B + path, data=urllib.parse.urlencode(form).encode() if form else None, method=method,
                                 headers={"Cookie": "pc=adm", "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


_ok_fn = relay.H._admin_ok
relay.H._admin_ok = lambda self: True
code, page = admin("GET", "/admin")
ok(code == 200 and "Live Voice" in page and "Inworld Key" in page and 'value=inworld' in page,
   "6 · the admin page has the Live Voice card with an Inworld Key row")
INWORLD.update(status=401, body={})
code, page = admin("POST", "/admin/keys", {"which": "inworld", "value": "refused-key"})
ok("Not saved" in page and not (relay.load().get("keys") or {}).get("inworld"), "6 · a refused key is not saved")
INWORLD.update(status=200, body={"token": "eyJ.CHECK", "expirationTime": "2026-12-20T12:00:00Z"})
code, page = admin("POST", "/admin/keys", {"which": "inworld", "value": KEY})
ok("Checked and saved" in page and (relay.load().get("keys") or {}).get("inworld") == KEY, "6 · a good key is saved")
ok(KEY not in page, "6 · the page never shows a character of the key")
relay.H._admin_ok = _ok_fn

http.client.HTTPSConnection = _real_https
srv.shutdown()
print("\n%d checks passed, %d failed" % (passed, failed))
sys.exit(1 if failed else 0)
