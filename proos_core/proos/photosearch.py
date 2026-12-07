"""
ProOS Core — real photo search for backgrounds (areas, the Home page, scenes). Registers 1281, 1282.

Dave, 10 Nov 2026 08:33: the picture "needs to be a search for anything not just a home … high quality images … if you
typed Aston Martin then it will give you high quality images of an aston martin"; 08:47 "all option added as long as the
UnSplash or Pexels there is no watermarks etc". 10:15 Pexels has paused new API keys; 10:24 Dave holds an Unsplash demo key
(50 requests an hour) — so the source is UNSPLASH (1282).

UNSPLASH'S RULES, KEPT HERE (help.unsplash.com/api-guidelines, unsplash.com/documentation):
  - the key stays on the box; the pages ask Core (a proxy with one shared key — users never need an Unsplash account);
  - photos are shown from the urls the API returns (hotlinked; raw + size parameters is allowed);
  - when a person PICKS a photo, the photo's download_location is called (track_use) — it only counts the use;
  - each photo is credited "Photo by <photographer> on Unsplash", linking the photographer and Unsplash with
    ?utm_source=<app>&utm_medium=referral.
Nothing is stored: a picked photo is used by its Unsplash address, like the curated set.
"""
from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.unsplash.com/search/photos"
_TRACK_PREFIX = "https://api.unsplash.com/photos/"       # the only address track_use will ever call
_UTM = "utm_source=ProOS&utm_medium=referral"
_TIMEOUT = 12
SOURCE = {"name": "Unsplash", "url": "https://unsplash.com/?" + _UTM}


def _utm(u: str) -> str:
    return (u + ("&" if "?" in u else "?") + _UTM) if u else ""


def _headers(key):
    return {"Authorization": "Client-ID " + key.strip(), "Accept-Version": "v1", "User-Agent": "ProOS"}


def _connect():
    """REGISTER 1348: photo search goes through ProOS Connect, which holds ProOS's one Unsplash key."""
    from . import connectkeys as _ck
    return _ck


def _request(url, key):
    """The request for one Unsplash address — to ProOS Connect when the key is Connect's marker."""
    ck = _connect()
    if key == ck.CONNECT:
        u = urllib.parse.urlparse(url)
        if u.path == "/search/photos":
            to = ck._url() + "/v1/photos/search?" + u.query
        else:                                                   # /photos/<id>/download?ixid=…
            pid = u.path.split("/")[2]
            to = ck._url() + "/v1/photos/download?" + urllib.parse.urlencode({"photo": pid}) + (
                "&" + u.query if u.query else "")
        return urllib.request.Request(to, headers=dict(ck._creds(), **{"User-Agent": "proos-core"}))
    return urllib.request.Request(url, headers=_headers(key))


def _fail(e):
    if isinstance(e, urllib.error.HTTPError):
        if e.code == 401:
            return {"error": "Unsplash refused ProOS's key — it is replaced on ProOS Connect.", "needs_key": True}
        if e.code in (403, 429):
            return {"error": "Unsplash's hourly limit is used up (50 an hour on a demo key) — try again later."}
        return {"error": "Unsplash didn't answer (%s)." % e.code}
    return {"error": "Couldn't reach Unsplash — check the box's internet."}


# REGISTER 1744 (Dave 7 Dec 2026: the backgrounds Find gets "are not great"). The typed words went to Unsplash as they were
# and the first 15 were shown in Unsplash's order. Now words that name a room are searched as that room in a home, Core
# asks for 30, drops ones too small for a background when enough remain, and shows the best 15 — Unsplash's order, lifted
# by how well liked a photo is. Anything that is not a room is searched exactly as typed (1281 stands).
_ASK = 30                 # plumbing: how many to choose from (Unsplash's most per call)
_SMALL = 2000             # plumbing: a background is drawn up to 2400 wide; under this it would be stretched
_OUTDOORS = re.compile(r"\b(?:pool|spa|patio|alfresco|deck|garden|balcony|terrace|courtyard)\b", re.I)
_SAID = re.compile(r"\b(?:interiors?|home|house|design)\b", re.I)


def steer(words: str) -> str:
    """The words to search for: a room is searched as that room in a home; anything else as typed."""
    q = (words or "").strip()
    try:
        from .scenephotos import names_a_room
    except Exception:                                            # noqa: BLE001
        return q
    if not q or not names_a_room(q) or _SAID.search(q):
        return q
    return q + (" luxury home" if _OUTDOORS.search(q) else " interior")


def _best(results, n):
    """The n to show: too-small ones dropped when enough remain, then Unsplash's order lifted by likes."""
    rows = list(enumerate(results))
    big = [(i, p) for i, p in rows if not (isinstance(p.get("width"), (int, float)) and p["width"] < _SMALL)]
    if len(big) >= 8:
        rows = big
    total = len(results)

    def score(row):
        i, p = row
        likes = p.get("likes") if isinstance(p.get("likes"), (int, float)) else 0
        return (total - i) + 4 * math.log10(1 + max(0, likes))
    rows.sort(key=score, reverse=True)                           # stable: equal scores keep Unsplash's order
    return [p for _, p in rows[:n]]


def search(query: str, key: str, per_page: int = 15, opener=None) -> dict:
    """{"photos": [{thumb, url, credit, credit_url, link, alt, track}], "source": {name, url}} or {"error": plain words}."""
    q = (query or "").strip()
    if not q:
        return {"error": "Type what you are looking for first."}
    if not (key or "").strip():
        return {"error": "Photo search isn't set up on ProOS Connect yet.", "needs_key": True}
    show = max(1, min(int(per_page or 15), 30))
    url = API + "?" + urllib.parse.urlencode({"query": steer(q), "per_page": _ASK,
                                             "orientation": "landscape", "content_filter": "high"})
    try:
        with (opener or urllib.request.urlopen)(_request(url, key), timeout=_TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8") or "{}")
    except Exception as e:
        return _fail(e)
    out = []
    for p in _best([x for x in (data.get("results") or []) if isinstance(x, dict)], show):
        urls, user, links = p.get("urls") or {}, p.get("user") or {}, p.get("links") or {}
        raw = urls.get("raw")
        big = (raw + ("&" if "?" in raw else "?") + "w=2400&q=80&fm=jpg&fit=max") if raw else (urls.get("full") or urls.get("regular"))
        if not big:
            continue
        out.append({"thumb": urls.get("small") or urls.get("regular") or big, "url": big,
                    "credit": user.get("name") or "", "credit_url": _utm((user.get("links") or {}).get("html") or ""),
                    "link": _utm(links.get("html") or ""), "alt": p.get("alt_description") or p.get("description") or "",
                    "track": links.get("download_location") or ""})
    return {"photos": out, "source": dict(SOURCE)}


def track_use(download_location: str, key: str, opener=None) -> dict:
    """Unsplash's rule: tell it a photo was picked. Only ever calls Unsplash's own photos address."""
    loc = (download_location or "").strip()
    if not loc.startswith(_TRACK_PREFIX):
        return {"error": "not an Unsplash photo"}
    if not (key or "").strip():
        return {"error": "no key"}
    try:
        with (opener or urllib.request.urlopen)(_request(loc, key), timeout=_TIMEOUT) as r:
            r.read()
        return {"ok": True}
    except Exception as e:
        return _fail(e)
