"""A REMOTE PAIRS AGAIN AFTER IT WAS PAIRED BEFORE — register 1953 (12 Dec 2026).  DRIVEN.
Run: python3 tests/a_remote_pairs_again_after_it_was_paired_bench.py

Dave 17:34 (picture of Pro › Dashboards › Remotes, "New Remote Waiting 9689 · HA100 · 0127A260301T0326"): the remote asked to pair
again and Accept failed with "config/auth_provider/homeassistant/admin_change_password failed: {'code': 'unauthorized'}". READ: the
remote's own platform login already existed (paired 20 Oct), so accept() reset its password, and that call needs the OWNER's rights,
which Core's connection does not hold (provision.py says so). A first pairing never hit it: that path CREATES the login.
NOW: when the password cannot be reset, the old login is removed and a fresh one made, the same road a first pairing takes.
 1. a remote paired before is accepted again when the password reset is refused
 2. …its old login is removed and a new one made under the same username
 3. a remote whose password reset works is still accepted the old way (nothing removed)
 4. a first pairing is unchanged
"""
import os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.join(HERE, ".."))
os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_remote_pair_")
from proos import remotes as R  # noqa: E402
PASS, FAIL = 0, []
def check(n, got, want=True):
    global PASS
    if got == want: PASS += 1; print("PASS  " + n)
    else: FAIL.append(n); print("FAIL  %s  wanted %r got %r" % (n, want, got))
SER = "0127A260301T0326"
def wait():
    d = R._load(); d["pending"][SER] = {"model": "HA100", "nonce": "n", "app": "1.0", "code": "9689"}; R._save(d)
def ws_factory(existing, refuse):
    calls = []
    def ws(cmd, **kw):
        calls.append((cmd, kw))
        if cmd == "config/auth/list":
            return [{"id": "old", "username": "proos-remote-" + SER.lower()}] if existing else []
        if cmd == "config/auth_provider/homeassistant/admin_change_password" and refuse:
            raise RuntimeError("config/auth_provider/homeassistant/admin_change_password failed: {'code': 'unauthorized'}")
        if cmd == "config/auth/create":
            return {"user": {"id": "new"}}
        return {}
    return ws, calls
mint = lambda u, p, n: "tok"
wait(); ws, calls = ws_factory(True, True)
r = R.accept(SER, ws, mint)
check("1 · a remote paired before is accepted again when the reset is refused", r.get("accepted"), True)
cmds = [c for c, _ in calls]
check("2 · …its old login is removed", ("config/auth/delete", {"user_id": "old"}) in calls)
check("2 · …and a fresh one made under the same username", any(c == "config/auth_provider/homeassistant/create" and k.get("username") == "proos-remote-" + SER.lower() and k.get("user_id") == "new" for c, k in calls))
check("2 · …and the remote is held under the new login", R._load()["remotes"][SER]["user_id"], "new")
wait(); ws, calls = ws_factory(True, False)
r = R.accept(SER, ws, mint)
check("3 · a reset that works is the old way: accepted, nothing removed", (r.get("accepted"), any(c == "config/auth/delete" for c, _ in calls)), (True, False))
wait(); ws, calls = ws_factory(False, False)
r = R.accept(SER, ws, mint)
check("4 · a first pairing creates the login, as before", (r.get("accepted"), any(c == "config/auth/create" for c, _ in calls)), (True, True))
print("\n%d checks passed, %d failed" % (PASS, len(FAIL)) + ("  " + repr(FAIL) if FAIL else "")); sys.exit(1 if FAIL else 0)
