"""THE CONSOLE SIGN-IN KEEPS ITS COOKIE — register 1701 (Dave, 6 Dec 2026: Pro → UniFi → Network said "Couldn't read the network —
the console answered 401 for /proxy/network/api/s/default/stat/device" while the strip said "Signed In · Key Ready"; the
platform's own UniFi Network connection to the same console was running the whole time).
Run: python3 tests/the_console_sign_in_keeps_its_cookie_bench.py

DRIVEN: the REAL uniconsole._http against a little web server on this machine, and the real _login / _session / get_json
with a console that is played.
  1. a console that sends TWO cookies at sign-in: both are read (a dict of headers kept only the last)
  2. the sign-in presents every cookie it was given, the sign-in one among them
  3. a console that sends one cookie, as before: unchanged
  4. no CSRF header at sign-in: the token inside the sign-in cookie is used
  5. an empty CSRF header is never sent
  6. a read that is refused says the console's own reason
"""
import base64
import http.server
import json
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import uniconsole as uc                                 # noqa: E402

PASS, FAIL = 0, []


def ok(c, m):
    global PASS
    if c:
        PASS += 1
        print("  ok  " + m)
    else:
        FAIL.append(m)
        print("  FAIL " + m)


def jwt(payload):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return b({"alg": "none"}) + "." + b(payload) + ".sig"


TOK = jwt({"csrfToken": "csrf-from-inside", "userId": "u"})


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        self.send_response(200)
        self.send_header("Set-Cookie", "TOKEN=%s; path=/; secure; httponly" % TOK)
        self.send_header("Set-Cookie", "UOS_EXTRA=second; path=/")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


srv = http.server.HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
st, hd, raw = uc._http("POST", "http://127.0.0.1:%d/api/auth/login" % srv.server_port, {"username": "u", "password": "p"})
srv.shutdown()
allc = hd.get("set-cookie-all")
ok(st == 200 and isinstance(allc, list) and len(allc) == 2 and allc[0].startswith("TOKEN=") and allc[1].startswith("UOS_EXTRA="),
   "1 · MEASURED on a real answer with two Set-Cookie lines: both are read (got %r)" % (allc if not isinstance(allc, list) else [c.split("=")[0] for c in allc]))


def console(headers, read_status=200, read_body=b'{"data": [1]}'):
    seen = []

    def http(method, url, body=None, hdrs=None, timeout=8):
        seen.append((method, url, dict(hdrs or {})))
        if url.endswith("/api/auth/login"):
            return 200, dict(headers), b"{}"
        return read_status, {"content-type": "application/json"}, read_body
    return http, seen


class Creds:
    def get(self, k):
        return "pw"

    def meta(self, k):
        return {"user": "proos", "host": "10.0.0.1"}

    def status(self, k):
        return {"set": True}

    def put(self, *a, **k):
        pass


def fresh():
    uc._SESSION.update({"host": None, "cookie": None, "csrf": None, "at": 0.0})


# 2 — two cookies, the dict's own "set-cookie" being the LAST one, as urllib hands it over
fresh()
http, seen = console({"set-cookie": "UOS_EXTRA=second; path=/", "set-cookie-all": ["TOKEN=%s; path=/" % TOK, "UOS_EXTRA=second; path=/"]})
ok_, why, sess = uc._login("10.0.0.1", "proos", "pw", http)
ok(ok_ and ("TOKEN=" + TOK) in sess["cookie"] and "UOS_EXTRA=second" in sess["cookie"],
   "2 · the sign-in presents every cookie it was given — the sign-in cookie among them")
# 3 — one cookie, as before
http, seen = console({"set-cookie": "TOKEN=abc; path=/; secure", "x-csrf-token": "from-header"})
ok_, why, sess = uc._login("10.0.0.1", "proos", "pw", http)
ok(ok_ and sess["cookie"] == "TOKEN=abc" and sess["csrf"] == "from-header", "3 · a console that sends one cookie and a CSRF header: unchanged")
# 4 — no CSRF header: the one inside the sign-in cookie
http, seen = console({"set-cookie": "TOKEN=%s; path=/" % TOK})
ok_, why, sess = uc._login("10.0.0.1", "proos", "pw", http)
ok(ok_ and sess["csrf"] == "csrf-from-inside", "4 · no CSRF header at sign-in: the token inside the sign-in cookie is used")
# 5 — never an empty CSRF header
fresh()
http, seen = console({"set-cookie": "TOKEN=plain; path=/"})
d, why = uc.get_json(Creds(), "10.0.0.1", "/proxy/network/api/s/default/stat/device", http)
reads = [h for (m, u, h) in seen if "/stat/device" in u]
ok(d == {"data": [1]} and reads and all("x-csrf-token" not in h or h["x-csrf-token"] for h in reads) and reads[0].get("cookie") == "TOKEN=plain",
   "5 · with no CSRF token to send, none is sent — never an empty one")
# 6 — a refusal says the console's own reason
fresh()
http, seen = console({"set-cookie": "TOKEN=plain; path=/"}, 401, b'{"meta": {"rc": "error", "msg": "api.err.LoginRequired"}, "data": []}')
d, why = uc.get_json(Creds(), "10.0.0.1", "/proxy/network/api/s/default/stat/device", http)
ok(d is None and "401" in (why or "") and "LoginRequired" in (why or ""), "6 · a refused read says the console's own reason (got: %s)" % why)

print("\n%d passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
