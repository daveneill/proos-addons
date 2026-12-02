"""THE BOX'S SIDE OF A LINKED GOOGLE NEST ACCOUNT — register 1627 (2 Dec 2026).

Dave, 2 Dec 2026: "build and integration for Nest Thermostats that connects like the Control4 integration does where it just has
account linking like when you add a spotify account through web adresses etc"; "yes go with 1."

ProOS's Google keys live on ProOS Connect (register 1626 there, 1347's rule). This box holds only what is the home's own: the
lasting sign-in Google gave for it, in Core's data (nest.json, owner-only). Linking, as the box sees it:
  start()   ask Connect to start a link → Google's sign-in address for Pro to open (the one-time word stays here)
  poll()    ask Connect whether the person has finished → on "linked", keep the sign-in, add the ProOS Nest driver to the
            platform, and hand it its first pass
  tick()    keep the driver's pass fresh: when the last has under ten minutes left, send the sign-in to Connect, which
            adds ProOS's secret and asks Google; the pass (an hour's) is written where only the platform reads it
  unlink()  forget the sign-in and remove the pass
The driver never sees the lasting sign-in and nothing here ever sees ProOS's Google secret. What a page is told (status)
carries no sign-in, pass or word.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

DATA_DIR = os.environ.get("PROOS_DATA_DIR", "/data")
STATE_PATH = os.path.join(DATA_DIR, "nest.json")
HA_CONFIG = "/homeassistant" if os.path.isdir("/homeassistant") else "/config"
TOKEN_FILE = os.path.join(HA_CONFIG, ".storage", "proos_nest.token")     # the driver reads this; an hour's pass, never the sign-in
FRESH_S = 600                # plumbing: a pass with less than this left is fetched again
NOW = time.time
ENSURE_DRIVER = None         # the server puts in: () -> {"ok": bool, "why"?} — adds the ProOS Nest driver to the platform

_lock = threading.RLock()
_pending = {"word": None}
_last = {"failed": None, "behind": None, "driver": None}


def _connect_post(path, body):
    """(status, answer) from ProOS Connect, with this box's own Connect credential. Raises when Connect cannot be reached."""
    from . import connectkeys
    req = urllib.request.Request(connectkeys._url() + path, method="POST", data=json.dumps(body or {}).encode(),
                                 headers=dict(connectkeys._creds(), **{"Content-Type": "application/json",
                                                                       "User-Agent": "proos-core"}))
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:                                        # noqa: BLE001
            return e.code, {}


POST = _connect_post         # a bench stands Connect in here


def _write_private(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except Exception:                                            # noqa: BLE001
        return None


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except Exception:                                            # noqa: BLE001
        pass


def status():
    """What a page may know: linked or not, and why not. Never the sign-in, the pass or the word."""
    with _lock:
        rec = _read(STATE_PATH)
        if _pending["word"]:
            return {"linked": False, "state": "waiting"}
        if rec and rec.get("relink"):
            return {"linked": False, "state": "relink",
                    "why": "Google no longer accepts this home's sign-in. Link the Google account again."}
        if rec and rec.get("refresh_token"):
            out = {"linked": True, "state": "linked", "since": int(rec.get("linked_at") or 0)}
            if _last["behind"]:
                out["why"] = _last["behind"]
            if _last["driver"]:
                out["driver"] = _last["driver"]
            return out
        if _last["failed"]:
            return {"linked": False, "state": "failed", "why": _last["failed"]}
        return {"linked": False, "state": "none"}


def start():
    """{ok, url} — Google's sign-in address for Pro to open; or {ok: False, why}."""
    try:
        code, d = POST("/v1/nest/start", {})
    except Exception:                                            # noqa: BLE001
        return {"ok": False, "why": "ProOS Connect could not be reached"}
    if code != 200 or not (d or {}).get("url") or not d.get("state"):
        return {"ok": False, "why": str((d or {}).get("error") or "ProOS Connect answered %s" % code)[:160]}
    with _lock:
        _pending["word"] = d["state"]
        _last["failed"] = None
    return {"ok": True, "url": d["url"]}


def _fetch_pass(rec):
    """Ask Connect for an hour's pass and hand it to the driver. Returns 'ok', 'behind' or 'relink'."""
    try:
        code, d = POST("/v1/nest/token", {"refresh_token": rec["refresh_token"]})
    except Exception:                                            # noqa: BLE001
        _last["behind"] = "ProOS could not reach ProOS Connect for a fresh pass"
        return "behind"
    if code == 200 and (d or {}).get("access_token"):
        _write_private(TOKEN_FILE, {"access_token": d["access_token"], "project_id": d.get("project_id") or rec.get("project_id"),
                                    "expires_at": int(NOW()) + int(d.get("expires_in") or 3600)})
        _last["behind"] = None
        return "ok"
    if code == 401:
        _write_private(STATE_PATH, dict(rec, relink=True))
        _remove(TOKEN_FILE)
        _last["behind"] = None
        return "relink"
    _last["behind"] = "ProOS Connect could not get a fresh pass from Google (%s)" % str((d or {}).get("error") or code)[:80]
    return "behind"


def poll():
    """Has the person finished at Google? Asks Connect while a link is waiting; otherwise just the status."""
    with _lock:
        word = _pending["word"]
        if not word:
            return status()
        try:
            code, d = POST("/v1/nest/claim", {"state": word})
        except Exception:                                        # noqa: BLE001
            return {"linked": False, "state": "waiting", "why": "ProOS Connect could not be reached"}
        st = (d or {}).get("status") if code == 200 else None
        if st == "waiting":
            return {"linked": False, "state": "waiting"}
        _pending["word"] = None
        if st == "linked" and d.get("refresh_token"):
            rec = {"refresh_token": d["refresh_token"], "project_id": d.get("project_id"), "linked_at": int(NOW())}
            _write_private(STATE_PATH, rec)
            _last["failed"] = None
            if ENSURE_DRIVER:
                try:
                    r = ENSURE_DRIVER() or {}
                    _last["driver"] = None if r.get("ok") else str(r.get("why") or "the ProOS Nest driver could not be added")[:200]
                except Exception as e:                           # noqa: BLE001
                    _last["driver"] = "the ProOS Nest driver could not be added: %s" % str(e)[:120]
            _fetch_pass(rec)
            return status()
        why = (str(d.get("why"))[:200] if st == "failed" and (d or {}).get("why")
               else "This link is no longer waiting. Start again.")
        _last["failed"] = why
        return {"linked": bool((_read(STATE_PATH) or {}).get("refresh_token")) and not (_read(STATE_PATH) or {}).get("relink"),
                "state": "failed", "why": why}


def tick():
    """Keep the driver's pass fresh. Called every minute; asks Connect only when the pass is nearly spent."""
    with _lock:
        if _pending["word"]:             # 1628: a link is waiting — collect it even if the page that started it has gone
            poll()
        rec = _read(STATE_PATH)
        if not rec or not rec.get("refresh_token") or rec.get("relink"):
            return None
        cur = _read(TOKEN_FILE)
        if cur and cur.get("access_token") and float(cur.get("expires_at") or 0) - NOW() >= FRESH_S:
            return "ok"
        return _fetch_pass(rec)


def unlink():
    with _lock:
        _pending["word"] = None
        _last.update(failed=None, behind=None, driver=None)
        _remove(STATE_PATH)
        _remove(TOKEN_FILE)
    return status()
