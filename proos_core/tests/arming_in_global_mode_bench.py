# ARMING IN GLOBAL MODE — register 1702 (Dave, 6 Dec 2026: UniFi's "firmware has just been updated to be able to arm and
# disarm while in global alarm mode"; "go").   Run: python3 core/tests/arming_in_global_mode_bench.py
#
# Protect 7.4 (UniFi OS 6.1) moves every console to Global and adds the EXTERNAL arm profiles to the official interface:
#   GET /v1/external/arm-profiles · POST /v1/external/arm-profiles/{id}/actions/arm|disarm   (no body; answer = the profile)
# The old /v1/arm-profiles still answers 400 in Global. DRIVEN: Core's real alarm_view and handle() over a played console.
#   1. a 7.4 console: the page's read says "external" and lists each profile by id, name and state — named fields only
#   2. an older console (the new address answers 404) in Global: still "global", as before
#   3. a Local console: still "profiles", as before
#   4. Arm goes to that profile's own arm action, and "confirmed" comes only from the console's read-back
#   5. a profile the console does not list is never sent
#   6. the console's refusal is said in its own words, never dressed as done
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp()
from proos import unifi as U
P = F = 0
def ok(c, m):
    global P, F
    if c: P += 1; print("  ok  " + m)
    else: F += 1; print("  FAIL " + m)

class Console:
    """A played console. kind: '74' (external profiles), 'old-global' (404 new, 400 old), 'local' (old profiles)."""
    def __init__(self, kind, refuse=None, stuck=False):
        self.kind, self.refuse, self.stuck, self.calls = kind, refuse, stuck, []
        self.prof = [{"id": "a1", "name": "Away", "state": "disarmed", "pin": "SECRET-PIN", "webhookUrl": "https://x/secret"},
                     {"id": "n2", "name": "Night", "state": "armed"}]
    def configured(self): return True
    def _req(self, method, base, path, **kw):
        self.calls.append((method, path))
        if path.startswith("/v1/external/arm-profiles"):
            if self.kind != "74": raise U.ProtectError(404, "upstream 404: Not Found")
            bits = path.split("/")[4:]
            if not bits: return list(self.prof)
            one = next((x for x in self.prof if x["id"] == bits[0]), None)
            if one is None: raise U.ProtectError(404, "upstream 404: no such profile")
            if len(bits) == 3 and method == "POST":
                if self.refuse: raise U.ProtectError(400, "upstream 400: " + self.refuse)
                if not self.stuck: one["state"] = "arming" if bits[2] == "arm" else "disarmed"
            return dict(one)
        if path == "/v1/arm-profiles":
            if self.kind == "local": return {"armProfiles": [{"id": "p1", "name": "Away"}], "currentArmProfileId": "p1"}
            raise U.ProtectError(400, "upstream 400: This operation is not available when global alarm manager is enabled")
        return []
    def arm_profiles(self): return self._req("GET", None, "/v1/arm-profiles")

have = all(hasattr(U.ProtectClient, n) for n in ("external_arm_profiles", "external_arm_profile", "external_arm_action"))
ok(have, "Core's console client knows the external arm profiles (list, one, arm/disarm)")
if have:
    for n in ("external_arm_profiles", "external_arm_profile", "external_arm_action"):
        setattr(Console, n, getattr(U.ProtectClient, n))
    c = Console("74"); v = U.alarm_view(c)
    ok(v.get("mode") == "external", "1. a 7.4 console reads as 'external' (got %r)" % v.get("mode"))
    pr = v.get("profiles") or []
    ok([(x.get("id"), x.get("name"), x.get("state")) for x in pr] == [("a1", "Away", "disarmed"), ("n2", "Night", "armed")],
       "1. each profile by id, name and state")
    ok("SECRET" not in repr(v) and "secret" not in repr(v), "1. named fields only — nothing else the console said leaves Core")
    ok(isinstance(v.get("triggers"), list), "1. the saved triggers still ride along")
    v2 = U.alarm_view(Console("old-global")); ok(v2.get("mode") == "global", "2. an older console in Global is still 'global'")
    v3 = U.alarm_view(Console("local")); ok(v3.get("mode") == "profiles", "3. a Local console is still 'profiles'")
    U._get_client = lambda creds: c
    st, _ct, d = U.handle("POST", ["protect", "external-arm", "a1", "arm"], {}, {}, None)
    ok(("POST", "/v1/external/arm-profiles/a1/actions/arm") in c.calls, "4. Arm goes to that profile's own arm action")
    ok(st == 200 and d.get("ok") and d.get("confirmed") is True and d.get("state") == "arming", "4. confirmed from the read-back (console says arming) — %r" % d)
    st, _ct, d = U.handle("POST", ["protect", "external-arm", "n2", "disarm"], {}, {}, None)
    ok(d.get("ok") and d.get("confirmed") is True and d.get("state") == "disarmed", "4. Disarm confirmed from the read-back")
    c2 = Console("74", stuck=True); U._get_client = lambda creds: c2
    st, _ct, d = U.handle("POST", ["protect", "external-arm", "a1", "arm"], {}, {}, None)
    ok(d.get("ok") and d.get("confirmed") is False and d.get("state") == "disarmed", "4. sent but the console still says disarmed → NOT confirmed")
    n = len(c2.calls); st, _ct, d = U.handle("POST", ["protect", "external-arm", "zz9", "arm"], {}, {}, None)
    ok(not d.get("ok") and not any("zz9" in p for _m, p in c2.calls[n:] if _m == "POST"), "5. a profile the console does not list is never sent")
    c3 = Console("74", refuse="Profile has no alarms"); U._get_client = lambda creds: c3
    st, _ct, d = U.handle("POST", ["protect", "external-arm", "a1", "arm"], {}, {}, None)
    ok(d.get("ok") is False and "no alarms" in str(d.get("why", "")), "6. a refusal is said in the console's own words — %r" % d.get("why"))
# 7. REGISTER 1703 — MEASURED on Dave's console (Protect 7.4, 6 Dec 2026): a profile's fields are activation_delay, alarm_ids,
#    arms_without_pin, created_at, has_pin, id, skips_pin_lockout, state, state_set_at, title, updated_at. Its NAME is "title".
if have:
    real = [{"id": "01a1e31c-2022", "title": "Away", "state": "disarmed", "has_pin": False, "arms_without_pin": True,
             "activation_delay": 30, "alarm_ids": ["x"], "skips_pin_lockout": False, "state_set_at": 1, "created_at": 1, "updated_at": 1}]
    got = U._ext_list(real)
    ok(got and got[0].get("name") == "Away", "7. the console's own field for a profile's name is 'title' — shown as the name (got %r)" % (got and got[0].get("name")))
    # RE-PINNED WITH CAUSE (register 1704 — Dave, 6 Dec 07:11: "want all the arming and disarming delays and pin … show in
    # dashboard"): the PIN flags, the delay and when the state was set now leave Core too. Still a NAMED list — nothing else.
    ok(got and set(got[0]) == {"id", "name", "state", "has_pin", "arms_without_pin", "delay", "set_at"}, "7. named fields only — now with the PIN flags, the delay and when the state was set (got %r)" % (got and sorted(got[0])))
    ok(got and got[0]["has_pin"] is False and got[0]["arms_without_pin"] is True and got[0]["delay"] == 30 and got[0]["set_at"] == 1, "7. … each as the console said it")
    # 8. REGISTER 1704 — the dashboard's read: GET protect/security, the profiles and nothing else
    cs = Console("74"); U._get_client = lambda creds: cs
    st, _ct, d = U.handle("GET", ["protect", "security"], {}, None, None)
    ok(st == 200 and d.get("ok") is True and [x["name"] for x in d.get("profiles", [])] == ["Away", "Night"], "8. the dashboard's read lists the profiles — %r" % (d,))
    ok(set(d) <= {"ok", "profiles"} and "SECRET" not in repr(d), "8. the profiles and nothing else")
    co = Console("old-global"); U._get_client = lambda creds: co
    st, _ct, d = U.handle("GET", ["protect", "security"], {}, None, None)
    ok(st == 200 and d.get("ok") is False and d.get("profiles") == [], "8. an older console: not ok, no profiles — the dashboard then leaves its own tiles alone")
# 9. REGISTER 1705 — THE HOUSEHOLD DOOR (Dave, 6 Dec 07:24: "of course Home owner is the only really using the feature").
#    SOURCE: Core's server has POST protect/security/{id}/arm|disarm; it is NOT under an installer-only prefix (so any
#    signed-in member of the household may use it), it is NOT open without a sign-in, and it goes through the same
#    external_arm (listed-now only, read-back) as Pro's.
import re as _re
_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server.py"), encoding="utf-8").read()
_m = _re.search(r'if parts\[:2\] == \["protect", "security"\] and len\(parts\) == 4 and parts\[3\] in \("arm", "disarm"\):(.{0,700})', _src, _re.S)
ok(bool(_m), "9. Core has the household door: POST protect/security/{id}/arm|disarm")
ok(bool(_m) and "external_arm(" in _m.group(1), "9. it goes through the same road as Pro's (listed-now only, read-back)")
_inst = _re.search(r"_POST_INSTALLER = \((.*?)\n    \)", _src, _re.S); _open = _re.search(r"_POST_OPEN = \((.*?)\)", _src, _re.S)
_pre = _re.findall(r'"([^"]+)"', _inst.group(1)) if _inst else None
ok(_pre is not None and not any("protect/security/x/arm".startswith(x) for x in _pre), "9. not under an installer-only prefix")
ok(_open is not None and not any(x.startswith("protect") for x in _re.findall(r'"([^"]+)"', _open.group(1))), "9. and not open without a sign-in")
print("\n%d passed, %d failed" % (P, F)); sys.exit(1 if F else 0)
