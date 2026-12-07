"""
ProOS Core — what a picture editor's Find shows. Register 1748.

Dave, 7 Dec 2026 17:23 (Edit Room › Find for "home": fifteen stock photos of houses): "we will get rid of the unsplash or
whatever it is the backgrounds are mostly shit … its supposed to be finding high quality shots".

RULED: the stock-photo search is gone from Find. It answers from ProOS alone, best first:
  1. a service's own logo art, when the words name one (proos/brandart.py, register 1747);
  2. the hand-picked pictures that match the words — a room's (proos/roomart.py: the room backgrounds ProOS had before the
     search came in, that kind of room only) and a scene's (proos/scenephotos.py CATALOG, by its keywords).
The picture made for the words (the editor's first tile) is the page's own and is not part of this answer.
Nothing here calls out: no photo key, no internet, nothing random. Each entry is marked own (ProOS's picture: no
photographer to credit, nothing to report) and carries the line the editor shows when it is picked.
"""
from __future__ import annotations

import re

_MOST = 12
SOURCE = {"name": "ProOS", "url": ""}


def _entry(url: str, alt: str) -> dict:
    thumb = url
    if url.startswith("https://images.unsplash.com/"):          # a hand-picked photo's own address, asked for small
        thumb = url.split("?", 1)[0] + "?w=400&q=70&fm=jpg&fit=max"
    return {"thumb": thumb, "url": url, "credit": "", "credit_url": "", "link": "", "alt": alt, "track": "",
            "own": True, "note": "Press Save to keep it."}


def _room_pictures(words: str) -> list:
    try:
        from . import roomart as _ra, scenephotos as _sp
        if not _sp.names_a_room(words):
            return []
        icon, photo = _ra.kind(words)
        if icon == _ra.DEFAULT_ICON:
            return []
        return [photo] + [v for v in _ra.KIND_VARIANTS.get(icon, []) if v != photo]
    except Exception:                                            # noqa: BLE001
        return []


def _scene_pictures(words: str) -> list:
    """Hand-picked scene pictures whose keywords are in the words, in the order the words name them."""
    try:
        from . import scenephotos as _sp
        low = (words or "").lower()
        hits = []
        for c in _sp.CATALOG:
            at = [m.start() for kw in c["keywords"] for m in [re.search(r"\b%s" % re.escape(kw), low)] if m]
            if at:
                hits.append((min(at), c["url"]))
        return [u for _, u in sorted(hits)]
    except Exception:                                            # noqa: BLE001
        return []


def find(words: str, www: str | None = None) -> dict:
    """{"photos": [...], "source": {...}} — or {"error": plain words} when nothing was typed."""
    q = (words or "").strip()
    if not q:
        return {"error": "Type what you are looking for first."}
    out, seen = [], set()

    def add(e):
        k = e["url"].split("?", 1)[0]
        if k not in seen and len(out) < _MOST:
            seen.add(k)
            out.append(e)
    try:
        from . import brandart as _ba
        b = _ba.offer(q, www=www)
        if b:
            b = dict(b, note="%s — its own logo. Press Save to keep it." % (b.get("credit") or "This"))
            add(b)
    except Exception:                                            # noqa: BLE001
        pass
    scene, room = _scene_pictures(q), _room_pictures(q)
    for u in scene:
        add(_entry(u, "a hand-picked picture"))
    for u in room:
        add(_entry(u, "a hand-picked room picture"))
    return {"photos": out, "source": dict(SOURCE)}
