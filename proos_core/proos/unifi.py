"""
proos/unifi.py — Certified UniFi Protect integration (ProCore proxy).

The dashboard talks to ProCore; ProCore holds the local UniFi API key and proxies
the UniFi console so (a) the browser never handles the key, (b) there's no CORS,
and (c) Home Assistant stays invisible. This is the foundation for the full Protect
app-in-dashboard, and the same shape is reused for Access / Network / Alarm.

ONE upstream surface: Ubiquiti's OFFICIAL Protect Integration API, local, one key
  → https://{host}/proxy/protect/integration/v1/...
      Cameras (+PTZ, talkback, snapshot, RTSPS), live views, sensors, lights,
      sirens, chimes, speakers, relays, viewers, fobs, bridges, alarm-hubs,
      arm-profiles, meta/info.
REGISTER 699 (Dave, 7 Oct 2026: "Everything needs to support Unifi API not reverse engineered"):
the private /proxy/protect/api surface — event search, event thumbnails, clip export,
reached with a UniFi OS login — is GONE. Events, thumbnails and clips are the platform's
own Protect media (692–696); ProOS never signs in to the console (691).

Auth: header  X-API-KEY: <local key>  (Protect → Settings → Control Plane →
Integrations → create API key). Console cert is self-signed → TLS unverified.

Credential storage (CredentialStore, service "unifi_protect"):
  token = the Integration API key — ProOS's own, minted inside Protect for
  the integration API. REGISTER 439: the console's host, port, verify_ssl and
  the local username/password are the UniFi Protect INTEGRATION's own facts,
  configured in the integration and read from its entry on every call; Core
  keeps no copy (the meta that used to hold them is stripped at boot). When
  the platform's entry carries an api_key of its own, that one is used.
"""
from __future__ import annotations
import json
import os
import ssl
import urllib.request
import urllib.parse
import urllib.error
import threading
import time

from . import reach as _reach
from . import platform_entries as _pe

_REACH = _reach.Backoff("UniFi Protect console")   # register 437
_DOMAIN = "unifiprotect"
PLATFORM_KEYS = ("host", "port", "username", "password", "verify_ssl")   # the integration's, never Core's

SERVICE = "unifi_protect"
INTEGRATION = "/proxy/protect/integration"

# Integration GET endpoints safe to expose read-only as generic passthroughs.
_GET_COLLECTIONS = {
    "cameras", "sensors", "lights", "sirens", "chimes", "speakers", "relays",
    "viewers", "fobs", "bridges", "alarm-hubs", "arm-profiles", "liveviews",
    "nvrs", "users", "ulp-users", "link-stations",
}

_ssl_unverified = ssl.create_default_context()
_ssl_unverified.check_hostname = False
_ssl_unverified.verify_mode = ssl.CERT_NONE


class ProtectError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class ProtectClient:
    """Thin authenticated proxy to a local UniFi Protect console."""

    def __init__(self, creds):
        self._creds = creds
        self._session = None  # 699: no login session exists any more; kept None for set_key's reset

    # ---- config ----
    def _conf(self):
        """(key, host, verify, None, None): host/verify from the platform's own
        unifiprotect entry, every call; the key from the entry when it has one,
        else ProOS's own store. Register 695: the integration's login is never
        read, so the last two are always None."""
        d = _pe.data(_DOMAIN)
        key = (d.get("api_key") or "").strip() or self._creds.get(SERVICE)
        host = str(d.get("host") or "").strip().rstrip("/").replace("https://", "").replace("http://", "")
        port = d.get("port")
        if host and port and int(port) not in (443, 0) and ":" not in host:
            host = "%s:%s" % (host, int(port))
        return (key, host or None, bool(d.get("verify_ssl")), None, None)

    def configured(self) -> bool:
        key, host, _, _, _ = self._conf()
        return bool(key and host)

    def status(self) -> dict:
        key, host, verify, user, pw = self._conf()
        e = _pe.entry(_DOMAIN) or {}
        out = {"configured": bool(key and host), "host": host, "verify_ssl": verify,
               "has_login": False,
               # register 439: the address is the integration's own (695: its login is never read)
               "entry_id": e.get("entry_id"), "entry": bool(e),
               "key_from_entry": bool((_pe.data(_DOMAIN).get("api_key") or "").strip()),
               "has_key": bool(key)}
        if key and host:
            try:
                info = self._req("GET", INTEGRATION, "/v1/meta/info")
                out["reachable"] = True
                out["application_version"] = (info or {}).get("applicationVersion")
            except ProtectError as e:
                out["reachable"] = False
                out["error"] = e.message
            # (the field keeps its old name, private_ok, for the pages that read it)
            # 691/692: ProOS no longer logs in. Event history, thumbnails and clips come from
            # the platform's own UniFi Protect media — ready whenever its integration is set up.
            _has_entry = bool(_pe.entry(_DOMAIN))   # (not `e`: the except above unbinds it)
            out["private_ok"] = _has_entry
            out["events_source"] = "platform"
            if not _has_entry:
                out["private_error"] = "set up the UniFi Protect integration"
        return out

    def set_key(self, api_key) -> dict:
        """Keep ProOS's own Integration API key — and nothing else. The
        console's address and login live in the platform's entry (register 439)."""
        api_key = (api_key or self._creds.get(SERVICE) or "").strip()
        if not api_key:
            raise ProtectError(400, "api_key is required")
        self._creds.put(SERVICE, api_key, name="UniFi Protect")
        self._session = None
        return self.status()

    def strip_platform_copies(self) -> bool:
        """Register 439, once at boot: the store used to hold host / username /
        password / verify_ssl beside the key. Those are the integration's;
        drop them, keep the key."""
        return bool(self._creds.strip(SERVICE, PLATFORM_KEYS))

    # ---- transport ----
    def _req(self, method: str, base: str, path: str, *, body=None,
             query: dict | None = None, raw: bool = False, timeout: int = _reach.TIMEOUT, _retry: bool = True):
        if base != INTEGRATION:
            raise ProtectError(400, "only Ubiquiti's official Protect Integration API is used (register 699)")
        key, host, verify, user, pw = self._conf()
        if not (key and host):
            raise ProtectError(409, "UniFi Protect is not configured")
        try:
            _REACH.check()
        except _reach.Unreachable as e:
            raise ProtectError(502, str(e))
        url = f"https://{host}{base}{path}"
        if query:
            q = urllib.parse.urlencode({k: v for k, v in query.items() if v not in (None, "")}, doseq=True)
            if q:
                url += "?" + q
        data = None
        headers = {"Accept": "application/json"}
        headers["X-API-KEY"] = key
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        ctx = None if verify else _ssl_unverified
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                _REACH.ok()
                payload = r.read()
                if raw:
                    return payload, r.headers.get("Content-Type", "application/octet-stream")
                if not payload:
                    return {}
                return json.loads(payload.decode())
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode()[:300]
            except Exception:
                pass
            raise ProtectError(e.code, f"upstream {e.code}: {detail or e.reason}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            _REACH.failed(f"cannot reach console at {host}: {getattr(e, 'reason', e)}")
            raise ProtectError(502, f"cannot reach console: {getattr(e, 'reason', e)}")
        except ssl.SSLError as e:
            raise ProtectError(502, f"TLS error: {e}")

    # ---- cameras ----
    def cameras(self):
        return self._req("GET", INTEGRATION, "/v1/cameras")

    def camera(self, cid):
        return self._req("GET", INTEGRATION, f"/v1/cameras/{cid}")

    def snapshot(self, cid, high=True):
        return self._req("GET", INTEGRATION, f"/v1/cameras/{cid}/snapshot",
                         query={"highQuality": "true" if high else "false"}, raw=True)

    def rtsps_get(self, cid):
        return self._req("GET", INTEGRATION, f"/v1/cameras/{cid}/rtsps-stream")

    def rtsps_create(self, cid, qualities=None):
        return self._req("POST", INTEGRATION, f"/v1/cameras/{cid}/rtsps-stream",
                         body={"qualities": qualities or ["high"]})

    def ptz_goto(self, cid, slot):
        return self._req("POST", INTEGRATION, f"/v1/cameras/{cid}/ptz/goto/{slot}")

    def ptz_patrol_start(self, cid, slot):
        return self._req("POST", INTEGRATION, f"/v1/cameras/{cid}/ptz/patrol/start/{slot}")

    def ptz_patrol_stop(self, cid):
        return self._req("POST", INTEGRATION, f"/v1/cameras/{cid}/ptz/patrol/stop")

    def talkback(self, cid):
        return self._req("POST", INTEGRATION, f"/v1/cameras/{cid}/talkback-session")

    # ---- alarm / arm profiles ----
    def arm_profiles(self):
        return self._req("GET", INTEGRATION, "/v1/arm-profiles")

    def arm_enable(self):
        return self._req("POST", INTEGRATION, "/v1/arm-profiles/enable")

    def arm_disable(self):
        return self._req("POST", INTEGRATION, "/v1/arm-profiles/disable")

    def set_arm_profile(self, profile_id):
        return self._req("PATCH", INTEGRATION, "/v1/arm-profiles/settings",
                         body={"armProfileId": profile_id})

    # ---- REGISTER 1702: the EXTERNAL arm profiles (Protect 7.4 / UniFi OS 6.1 — every console is Global from there, and
    # these are how another system arms it). No body on arm / disarm; the answer is the profile. 404 = an older console.
    def external_arm_profiles(self):
        return self._req("GET", INTEGRATION, "/v1/external/arm-profiles")

    def external_arm_profile(self, pid):
        return self._req("GET", INTEGRATION, "/v1/external/arm-profiles/%s" % urllib.parse.quote(str(pid), safe=""))

    def external_arm_action(self, pid, arm):
        return self._req("POST", INTEGRATION, "/v1/external/arm-profiles/%s/actions/%s"
                         % (urllib.parse.quote(str(pid), safe=""), "arm" if arm else "disarm"))

    # ---- REGISTER 1224: Alarm Manager custom webhook triggers (work in Global mode too — Cindev's 30 Sep 2026
    # driver: "now supports Global Alarm manager custom webhooks") ----
    def alarm_webhook(self, trigger_id):
        return self._req("POST", INTEGRATION, f"/v1/alarm-manager/webhook/{urllib.parse.quote(str(trigger_id), safe='')}")

    # ---- sirens ----  (REGISTER 1226: back INSIDE the class — 1224's module-level block was dropped between the
    # class's last methods and them, which made these four functions dead code and broke the camera list)
    def siren_play(self, sid):
        return self._req("POST", INTEGRATION, f"/v1/sirens/{sid}/play")

    def siren_stop(self, sid):
        return self._req("POST", INTEGRATION, f"/v1/sirens/{sid}/stop")

    # ---- generic read-only collection passthrough ----
    def collection(self, name):
        if name not in _GET_COLLECTIONS:
            raise ProtectError(404, f"unknown collection {name}")
        return self._req("GET", INTEGRATION, f"/v1/{name}")

    def meta_info(self):
        return self._req("GET", INTEGRATION, "/v1/meta/info")


# ── REGISTER 1224 — THE ALARM PAGE (Dave, 6 Nov: "Build both") ─────────────────────────────────────────────────────
# MEASURED on Dave's console: /v1/arm-profiles answers 400 "This operation is not available when global alarm manager is
# enabled". In Global mode Ubiquiti lets no other system arm (Chowmain arms through the same door; Cindev's newest driver
# says "Arm/disarm ... are not provided" and fires Alarm Manager webhooks instead). So: the page reads the console's MODE
# from that answer — profiles → Arm / Disarm through the arm profiles; global → arming stays in UniFi and the
# installer's Alarm Manager webhook triggers are fired from ProOS. The trigger list (a name and the trigger ID the
# installer created in UniFi) is ProOS's own per-site record; a factory reset clears it.
def _triggers_path():
    return os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "unifi_alarm_triggers.json")


def triggers_load() -> list:
    try:
        with open(_triggers_path()) as f:
            d = json.load(f)
        return [t for t in d if isinstance(t, dict) and t.get("id")] if isinstance(d, list) else []
    except Exception:                                            # noqa: BLE001
        return []


def triggers_save(items) -> list:
    import re as _re
    out = []
    for t in (items or [])[:40]:
        tid = str((t or {}).get("id") or "").strip()
        name = " ".join(str((t or {}).get("name") or "").split())[:60]
        if tid and _re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", tid) and not any(x["id"] == tid for x in out):
            out.append({"id": tid, "name": name or tid})
    tmp = _triggers_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f)
    os.replace(tmp, _triggers_path())
    return out


def triggers_clear() -> bool:
    try:
        os.remove(_triggers_path())
        return True
    except OSError:
        return False


EXT_STATES = ("disarmed", "arming", "armed", "breaching", "breached")


def _ext_list(raw):
    """The console's external arm profiles as NAMED FIELDS ONLY (id, name, state, and when an 'arming' turns armed) —
    whatever else a profile carries (PINs, webhook addresses) never leaves Core."""
    items = raw if isinstance(raw, list) else ((raw or {}).get("data") or (raw or {}).get("armProfiles") or
                                                (raw or {}).get("profiles") or []) if isinstance(raw, dict) else []
    out = []
    for x in items:
        if not isinstance(x, dict) or not x.get("id"):
            continue
        st = str(x.get("state") or x.get("status") or "").lower()
        o = {"id": str(x["id"]), "name": " ".join(str(x.get("title") or x.get("name") or x.get("displayName") or x["id"]).split())[:60],
             "state": st if st in EXT_STATES else (st[:24] or None)}
        due = x.get("statePromotionDueAt") or x.get("state_promotion_due_at")
        if isinstance(due, (int, float)):
            o["due"] = due
        # REGISTER 1704 (measured field names, 1703): the PIN flags, the exit delay, when the state was set
        o["has_pin"] = x.get("has_pin") is True
        o["arms_without_pin"] = x.get("arms_without_pin") is not False
        o["delay"] = x.get("activation_delay") if isinstance(x.get("activation_delay"), (int, float)) else None
        o["set_at"] = x.get("state_set_at") if isinstance(x.get("state_set_at"), (int, float, str)) else None
        out.append(o)
    return out


def _ext_one(raw):
    got = _ext_list([raw] if isinstance(raw, dict) and raw.get("id") else raw)
    return got[0] if got else None


def external_arm(client, pid, arm) -> dict:
    """Arm or disarm ONE external profile. Only a profile the console lists now is sent; 'confirmed' comes from the
    console's own read-back, never from the send having been accepted."""
    try:
        listed = _ext_list(client.external_arm_profiles())
    except ProtectError as e:
        return {"ok": False, "why": str(e.message or "")[:200]}
    me = next((x for x in listed if x["id"] == str(pid)), None)
    if me is None:
        return {"ok": False, "why": "that profile is not one the console lists"}
    try:
        client.external_arm_action(me["id"], arm)
    except ProtectError as e:
        why = str(e.message or "")[:200]
        print("  unifi · %s \"%s\" refused: %s" % ("arm" if arm else "disarm", me["name"], why), flush=True)
        return {"ok": False, "why": why, "name": me["name"]}
    state = None
    try:
        back = _ext_one(client.external_arm_profile(me["id"]))
        state = back and back.get("state")
    except ProtectError as e:
        print("  unifi · %s \"%s\" sent; the read-back failed: %s" % ("arm" if arm else "disarm", me["name"], str(e.message or "")[:120]), flush=True)
    want = ("arming", "armed") if arm else ("disarmed",)
    print("  unifi · %s \"%s\" sent — the console now says: %s" % ("arm" if arm else "disarm", me["name"], state or "nothing"), flush=True)
    return {"ok": True, "confirmed": state in want, "state": state, "name": me["name"]}


def alarm_view(client) -> dict:
    """The Alarm page in one read: the console's mode (from its own answer), its arm profiles when it has them, and
    every alarm hub, sensor, siren and relay as the official interface reports them."""
    out = {"mode": None, "profiles": None, "triggers": triggers_load()}
    ext_why = None
    try:                                         # REGISTER 1702: a 7.4 console answers here; an older one says 404
        raw = client.external_arm_profiles()
        out["mode"], out["profiles"] = "external", _ext_list(raw)
        first = (raw if isinstance(raw, list) else []) [:1]
        print("  unifi · external arm profiles: %d — %s · fields: %s" % (
            len(out["profiles"]), ", ".join("%s %s (pin %s · arms without pin %s · delay %r · set at %r)" % (
                x["name"], x["state"], "yes" if x["has_pin"] else "no", "yes" if x["arms_without_pin"] else "no",
                x["delay"], x["set_at"]) for x in out["profiles"]) or "none",
            ", ".join(sorted(first[0].keys())) if first and isinstance(first[0], dict) else type(raw).__name__ +
            (" " + ", ".join(sorted(raw.keys())) if isinstance(raw, dict) else "")), flush=True)
    except ProtectError as e:
        ext_why = str(e.message or "")[:160]
        if getattr(e, "status", None) != 404 and "404" not in ext_why:
            print("  unifi · external arm profiles could not be read: " + ext_why, flush=True)
    if out["mode"] is None:
        try:
            prof = client.arm_profiles()
            out["mode"], out["profiles"] = "profiles", prof
        except ProtectError as e:
            msg = str(e.message or "")
            if "global alarm manager" in msg.lower():
                out["mode"], out["why"] = "global", "the console runs UniFi's Global Alarm Manager; it lets no other system arm"
                if ext_why:
                    out["external_why"] = ext_why
            else:
                out["mode"], out["why"] = None, msg[:200]
    for coll, key in (("alarm-hubs", "hubs"), ("sensors", "sensors"), ("sirens", "sirens"), ("relays", "relays")):
        try:
            out[key] = client._req("GET", INTEGRATION, "/v1/%s" % coll) or []
        except ProtectError as e:
            out[key], out.setdefault("unread", {})[key] = None, e.message[:160]
    return out

# ---------------------------------------------------------------------------
# HTTP dispatch — called from server.py do_GET / do_POST when parts[0]=="unifi".
# Returns (status:int, content_type:str, payload: bytes|dict).
# `parts` is the path after "unifi" (e.g. ["protect","cameras"]); qs is a dict of
# already-parsed query params (lists); body is the parsed JSON dict (or None).
# ---------------------------------------------------------------------------
# One reused client (and thus one reused login session) across requests — creating a
# fresh client per request logs in every time and trips the console's 429 rate limit.
_CLIENT = None
_CLIENT_LOCK = threading.Lock()


def _get_client(creds):
    global _CLIENT
    if _CLIENT is None:
        with _CLIENT_LOCK:
            if _CLIENT is None:
                _CLIENT = ProtectClient(creds)
    return _CLIENT


def handle(method, parts, qs, body, creds, layer=None):
    if not parts or parts[0] != "protect":
        return 404, "application/json", {"errorMessage": "not found"}
    p = parts[1:]
    client = _get_client(creds)

    def q1(k, default=None):
        v = qs.get(k)
        return v[0] if isinstance(v, list) and v else (v if v not in (None, []) else default)

    try:
        # config / status
        if p == ["status"] and method == "GET":
            return 200, "application/json", client.status()
        if p == ["config"] and method == "POST":
            # REGISTER 439. Two shapes. With a platform entry present: only the
            # Integration API key may be given (the address and login are the
            # integration's — reconfigure it there). With no entry yet: this is
            # the front door — the host, local user and password go STRAIGHT
            # into the platform's own setup flow (the entry becomes the store)
            # and Core keeps the key only.
            b = body or {}
            key = (b.get("api_key") or b.get("apiKey") or "").strip()
            if key:
                client.set_key(key)
            host = str(b.get("host") or "").strip()
            out = client.status()
            if host and not out.get("entry"):
                if layer is None:
                    return 503, "application/json", {"errorMessage": "integration layer not started"}
                res = layer.ensure_integration(
                    api_key=(key or client._conf()[0] or ""),
                    username=str(b.get("username") or ""), password=str(b.get("password") or ""),
                    host=host, port=int(b.get("port") or 443))
                out = client.status()
                out["setup"] = res
            elif host and out.get("entry"):
                out["note"] = "the console address and login are set in the UniFi Protect integration; reconfigure it there"
            if not out.get("has_key"):
                return 400, "application/json", {"errorMessage": "api_key is required"}
            return 200, "application/json", out
        if p == ["disconnect"] and method == "POST":
            # Full unlink: forget the stored console credentials + curation. The
            # native config entry is removed separately (HA side) by the caller.
            try: creds.delete(SERVICE)
            except Exception: pass
            try:
                if os.path.exists(CURATION_STORE): os.remove(CURATION_STORE)
            except Exception: pass
            return 200, "application/json", {"ok": True, "disconnected": True}

        if not client.configured():
            return 409, "application/json", {"errorMessage": "UniFi Protect not configured"}

        # meta
        if p == ["info"] and method == "GET":
            return 200, "application/json", client.meta_info()

        # generic collections
        if len(p) == 1 and method == "GET" and p[0] in _GET_COLLECTIONS:
            return 200, "application/json", client.collection(p[0])

        # cameras
        if p and p[0] == "cameras":
            if len(p) == 1 and method == "GET":
                return 200, "application/json", client.cameras()
            if len(p) == 2 and method == "GET":
                return 200, "application/json", client.camera(p[1])
            if len(p) == 3 and p[2] == "snapshot" and method == "GET":
                data, ctype = client.snapshot(p[1], high=(q1("q", "high") != "low"))
                return 200, ctype, data
            if len(p) == 3 and p[2] == "rtsps" and method == "GET":
                return 200, "application/json", client.rtsps_get(p[1])
            if len(p) == 3 and p[2] == "rtsps" and method == "POST":
                return 200, "application/json", client.rtsps_create(p[1], (body or {}).get("qualities"))
            if len(p) == 3 and p[2] == "talkback" and method == "POST":
                return 200, "application/json", client.talkback(p[1])
            if len(p) >= 4 and p[2] == "ptz" and method == "POST":
                if p[3] == "goto" and len(p) == 5:
                    return 200, "application/json", client.ptz_goto(p[1], p[4])
                if p[3] == "patrol" and len(p) >= 5 and p[4] == "start" and len(p) == 6:
                    return 200, "application/json", client.ptz_patrol_start(p[1], p[5])
                if p[3] == "patrol" and len(p) == 5 and p[4] == "stop":
                    return 200, "application/json", client.ptz_patrol_stop(p[1])

        # REGISTER 1224 — the Alarm page
        if p == ["alarm"] and method == "GET":
            return 200, "application/json", alarm_view(client)
        if p == ["alarm-triggers"] and method == "GET":
            return 200, "application/json", {"triggers": triggers_load()}
        if p == ["alarm-triggers"] and method == "POST":
            return 200, "application/json", {"triggers": triggers_save((body or {}).get("triggers"))}
        if len(p) == 3 and p[:2] == ["alarm-manager", "webhook"] and method == "POST":
            # only a trigger the installer saved can be fired — never an ID typed into a request
            if not any(t["id"] == p[2] for t in triggers_load()):
                return 404, "application/json", {"errorMessage": "that trigger is not one of this site's saved triggers"}
            client.alarm_webhook(p[2])
            return 200, "application/json", {"ok": True, "fired": p[2]}

        # REGISTER 1704 — the DASHBOARD's read: the console's security profiles and nothing else (no hubs, no triggers)
        if p == ["security"] and method == "GET":
            try:
                return 200, "application/json", {"ok": True, "profiles": _ext_list(client.external_arm_profiles())}
            except ProtectError:
                return 200, "application/json", {"ok": False, "profiles": []}

        # REGISTER 1702 — arm / disarm one external profile (Global mode, Protect 7.4)
        if len(p) == 3 and p[0] == "external-arm" and p[2] in ("arm", "disarm") and method == "POST":
            return 200, "application/json", external_arm(client, p[1], p[2] == "arm")

        # arm profiles
        if p and p[0] == "arm-profiles":
            if len(p) == 1 and method == "GET":
                return 200, "application/json", client.arm_profiles()
            if p == ["arm-profiles", "enable"] and method == "POST":
                return 200, "application/json", client.arm_enable()
            if p == ["arm-profiles", "disable"] and method == "POST":
                return 200, "application/json", client.arm_disable()
            if p == ["arm-profiles", "settings"] and method in ("PATCH", "POST"):
                return 200, "application/json", client.set_arm_profile((body or {}).get("armProfileId"))

        # sirens
        if len(p) == 3 and p[0] == "sirens" and method == "POST":
            if p[2] == "play":
                return 200, "application/json", client.siren_play(p[1])
            if p[2] == "stop":
                return 200, "application/json", client.siren_stop(p[1])

        return 404, "application/json", {"errorMessage": f"unknown route: {method} /unifi/{'/'.join(parts)}"}
    except ProtectError as e:
        return e.status, "application/json", {"errorMessage": e.message}
    except Exception as e:  # noqa: BLE001 — never 500 the whole server
        return 500, "application/json", {"errorMessage": f"unifi proxy error: {e}"}


# ─────────────────────────────────────────────────────────────────────────────
# UnifiLayer — ProCore owns the *native* HA UniFi Protect integration
# ─────────────────────────────────────────────────────────────────────────────
# The native `unifiprotect` integration is what gives the dashboard its camera
# entities + go2rtc WebRTC. Its config entry is raised by HA **integration
# discovery** (HA finds the console on the LAN over SSDP), exactly like the Music
# Assistant add-on — so provisioning it mirrors proos.music.MusicLayer: detect the
# entry (REST), else find the discovery flow (WebSocket), and complete it (REST).
#
# The one difference from Music: MA's discovery flow carries its own token and is
# confirm-only; the UniFi discovery flow asks for the local API key. We read the
# flow's declared fields (get_flow) and submit only what it asks for, from the
# same key ProCore already holds for the private-API proxy — so the installer
# enters the console once, in ProCore, and both halves come up together.

UNIFI_DOMAIN = "unifiprotect"
CERTIFIED_TITLE = "UniFi Protect — ProOS Certified"

OK = "ok"
PENDING = "pending"
FAULT = "fault"
_CONFIRMABLE = ("discovery_confirm", "confirm", "hassio_confirm")


class UnifiLayer:
    """Provision + report on the native unifiprotect integration from ProCore."""

    def __init__(self, client):
        self.client = client  # RestHAClient (proos.live_ha)

    # ── Ownership ───────────────────────────────────────────────────────────
    def ensure_integration(self, api_key: str = "", username: str = "",
                           password: str = "", host: str = "", port: int = 443) -> dict:
        """Bring the native unifiprotect integration up, idempotently.

        Returns a small dict for logs + POST /unifi/setup:
          action: noop | created | waiting | need_input | abort | form | error
          loaded: bool
        """
        try:
            entries = self._entries()
        except Exception as e:  # noqa: BLE001
            return {"action": "error", "loaded": False, "error": f"entries: {e}"}
        if entries:
            state = entries[0].get("state")
            self._stamp_title(entries[0].get("entry_id"),
                              entries[0].get("title"))
            return {"action": "noop", "loaded": state == "loaded",
                    "state": state, "entry_id": entries[0].get("entry_id")}

        # Not configured yet → prefer a discovery flow HA raised for the console
        # (it pre-fills host/port). If there is none — e.g. after the integration
        # was removed and re-added, HA won't re-offer discovery — start our own
        # USER flow and supply host/port ourselves.
        try:
            flows = self.client.flow_progress()
        except Exception as e:  # noqa: BLE001
            return {"action": "error", "loaded": False, "error": f"flow progress: {e}"}
        flow = next((f for f in flows if f.get("handler") == UNIFI_DOMAIN), None)
        if not flow:
            try:
                flow = self.client.start_flow(UNIFI_DOMAIN)
            except Exception as e:  # noqa: BLE001
                return {"action": "error", "loaded": False, "error": f"start flow: {e}"}
            if not flow or not flow.get("flow_id"):
                return {"action": "waiting", "loaded": False,
                        "detail": "Could not start the UniFi Protect setup flow."}

        flow_id = flow["flow_id"]
        # Read the current step so we submit exactly the fields it declares.
        try:
            step = self.client.get_flow(flow_id) or flow
        except Exception:
            step = flow
        payload = self._payload_for(step, api_key, username, password, host, port)

        # A confirm-only step (no fields) is completed with {}.
        try:
            res = self.client.configure_flow(flow_id, payload)
        except Exception as e:  # noqa: BLE001
            return {"action": "error", "loaded": False, "error": f"configure: {e}"}
        return self._interpret(res)

    def _payload_for(self, step: dict, api_key: str, username: str,
                     password: str, host: str = "", port: int = 443) -> dict:
        """Map the creds ProCore holds onto whatever the flow step asks for.

        HA serialises a step's data_schema as a list of {name, type, required,...}.
        We only send keys the step declares — sending extras trips schema
        validation and bounces the form back.
        """
        names = set()
        for f in (step.get("data_schema") or []):
            n = f.get("name")
            if n:
                names.add(n)
        payload: dict = {}
        # host/port: a discovery step pre-fills these, but a USER flow (which we
        # start ourselves after a remove) declares them as required — supply them.
        if host and "host" in names:
            payload["host"] = host
        if "port" in names:
            payload["port"] = int(port or 443)
        if api_key and ("api_key" in names or "api-key" in names):
            payload["api_key"] = api_key
        if username and "username" in names:
            payload["username"] = username
        if password and "password" in names:
            payload["password"] = password
        # REGISTER 449: verify_ssl is NOT decided here. The integration's own
        # flow carries its default for that field (read from the step's
        # schema, so an integration that changes its default is followed),
        # and the installer changes it in the integration's Reconfigure door
        # like any other setting; Core's clients read whatever the entry
        # holds (register 439) — nothing is assumed off.
        for f in (step.get("data_schema") or []):
            if f.get("name") == "verify_ssl" and "default" in f:
                payload["verify_ssl"] = f.get("default")
        return payload

    def _interpret(self, res: dict) -> dict:
        rtype = res.get("type")
        if rtype == "create_entry":
            for e in self._entries_safe():
                if e.get("domain") == UNIFI_DOMAIN:
                    self._stamp_title(e.get("entry_id"), e.get("title"))
                    break
            return {"action": "created", "loaded": True, "title": res.get("title")}
        if rtype == "abort":
            reason = res.get("reason")
            # already_configured is success (someone/HA finished it first).
            return {"action": "abort", "reason": reason,
                    "loaded": bool(self._entries_safe()),
                    "created": reason == "already_configured"}
        if rtype == "form":
            return {"action": "form", "loaded": False, "step": res.get("step_id"),
                    "errors": res.get("errors"),
                    "detail": "Discovery flow needs input we didn't supply — check the "
                              "API key / local user."}
        return {"action": rtype or "unknown", "loaded": False}

    # ── Awareness ───────────────────────────────────────────────────────────
    def report(self) -> dict:
        """Native-side health: configured? loaded? how many cameras?"""
        try:
            entries = self._entries()
        except Exception as e:  # noqa: BLE001
            return {"status": FAULT, "summary": "Cannot reach the system",
                    "loaded": False, "cameras": 0, "configured": False, "error": str(e)}
        if not entries:
            return {"status": FAULT, "summary": "Protect integration not set up",
                    "loaded": False, "cameras": 0, "configured": False}
        state = entries[0].get("state")
        if state != "loaded":
            return {"status": PENDING, "summary": f"Protect integration {state}",
                    "loaded": False, "cameras": 0, "configured": True, "state": state}
        try:
            # Count physical cameras (one primary channel each), not every entity
            # variant — HA exposes high/medium/low/insecure/package per camera.
            cams = [e for e in self.client.integration_entities(UNIFI_DOMAIN)
                    if e.startswith("camera.") and e.endswith("_high_resolution_channel")]
        except Exception:
            cams = []
        return {"status": OK, "summary": f"{len(cams)} camera(s)",
                "loaded": True, "cameras": len(cams), "configured": True,
                "entry_id": entries[0].get("entry_id")}

    # ── internals ───────────────────────────────────────────────────────────
    def _stamp_title(self, entry_id, current_title=None):
        """Rename the native entry to the certified title, once (idempotent)."""
        if not entry_id or current_title == CERTIFIED_TITLE:
            return
        try:
            self.client.set_entry_title(entry_id, CERTIFIED_TITLE)
        except Exception:
            pass

    def _entries(self) -> list:
        return self.client.config_entries(UNIFI_DOMAIN)

    def _entries_safe(self) -> list:
        try:
            return self._entries()
        except Exception:
            return []


def unified_status(protect_client, unifi_layer) -> dict:
    """One certified-integration status merging the two halves.

    native  → UnifiLayer.report()   (cameras, integration loaded, go2rtc-backed)
    private → ProtectClient.status() (API key valid, event search / clip export)

    status is ok only when BOTH sides are healthy — the same all-green rule the
    Apple Home certified card uses.
    """
    try:
        native = unifi_layer.report()
    except Exception as e:  # noqa: BLE001
        native = {"status": FAULT, "error": str(e), "loaded": False, "cameras": 0}
    try:
        private = protect_client.status()
    except Exception as e:  # noqa: BLE001
        private = {"ok": False, "error": str(e)}

    native_ok = native.get("status") == OK
    # ProtectClient.status() reports its health as `private_ok` (reachable + key
    # valid), not `ok` — read the flag it actually emits.
    private_ok = bool(private.get("private_ok") or private.get("ok")
                      or private.get("reachable"))
    if native_ok and private_ok:
        status, summary = OK, f"{native.get('cameras', 0)} cameras · events + clips ready"
    elif native.get("configured") or private_ok:
        status, summary = PENDING, "UniFi Protect partially configured"
    else:
        status, summary = FAULT, "UniFi Protect not configured"
    return {
        "service": "unifi_protect",
        "brand": "UniFi Protect — ProOS Certified",
        "status": status,
        "summary": summary,
        "native": native,
        "private": private,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Curation — Apple-Home-style exposure layer for the certified integration
# ─────────────────────────────────────────────────────────────────────────────
# The console exposes every physical camera; the installer curates what the
# homeowner actually sees + how each camera behaves. Mirrors the Apple Home
# exposure model: an explicit include set (never "expose everything" by
# accident) plus per-camera roles. Persisted as a plain /data JSON like the
# other ProCore stores (consent, credentials).
#
#   exposed   : [camId, ...]   cameras surfaced to the homeowner
#   doorbell  : camId | None   the doorbell (drives the doorbell widget/PiP)
#   talkback  : [camId, ...]   cameras with two-way audio enabled
# Capability flags (canTalk / hasPackage / smart) are read live from the
# console so the UI can default sensibly and never offer talk on a camera
# with no speaker.

CURATION_STORE = os.path.join(
    os.environ.get("PROOS_DATA_DIR", "/data"), "unifi_curation.json")
_SMART = ("person", "vehicle", "animal", "package", "face", "licensePlate")


def curation_load() -> dict:
    try:
        with open(CURATION_STORE) as f:
            return json.load(f) or {}
    except Exception:
        return {}


def curation_save(data: dict) -> dict:
    clean = {
        "configured": True,
        "exposed": [str(x) for x in (data.get("exposed") or [])],
        "doorbell": (str(data["doorbell"]) if data.get("doorbell") else None),
        "talkback": [str(x) for x in (data.get("talkback") or [])],
    }
    try:
        os.makedirs(os.path.dirname(CURATION_STORE) or "/data", exist_ok=True)
        with open(CURATION_STORE, "w") as f:
            json.dump(clean, f, indent=2)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}
    return {"ok": True, "curation": clean}


def curation_view(client) -> dict:
    """Live camera list merged with saved curation, for the installer UI + dashboard.

    Until an installer saves once (configured=False), everything defaults to a
    sensible auto-config: all cameras exposed, talk on every speaker-equipped
    camera, the package-camera-bearing camera treated as the doorbell.
    """
    cur = curation_load()
    configured = bool(cur.get("configured"))
    exposed = set(cur.get("exposed") or [])
    talk = set(cur.get("talkback") or [])
    try:
        raw = client.cameras()
    except Exception as e:  # noqa: BLE001
        return {"cameras": [], "curation": cur, "configured": configured,
                "error": str(e)}
    if isinstance(raw, dict):
        raw = raw.get("result") or raw.get("cameras") or []
    if not isinstance(raw, list):
        raw = []

    cams = []
    auto_doorbell = None
    for c in raw:
        cid = str(c.get("id"))
        ff = c.get("featureFlags") or {}
        has_speaker = bool(ff.get("hasSpeaker"))
        has_package = bool(c.get("hasPackageCamera"))
        smart = [s for s in (ff.get("smartDetectTypes") or []) if s in _SMART]
        if has_package and auto_doorbell is None:
            auto_doorbell = cid
        cams.append({
            "id": cid,
            "name": c.get("name"),
            "canTalk": has_speaker,
            "hasPackage": has_package,
            "smart": smart,
            # curation state (auto-defaults until configured)
            # room-assignment is the universal gate (enforced dashboard-side);
            # curation only carries UniFi roles now.
            "exposed": True,
            "talkback": (cid in talk) if configured else has_speaker,
            "_has_package": has_package,
        })
    doorbell = cur.get("doorbell") if configured else auto_doorbell
    for c in cams:
        c["doorbell"] = (c["id"] == doorbell)
        c.pop("_has_package", None)
    return {"cameras": cams, "curation": cur, "configured": configured,
            "doorbell": doorbell}
