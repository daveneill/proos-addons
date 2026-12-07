"""
ProOS Core — a brand's own logo as a background picture. Register 1747.

Dave, 7 Dec 2026 16:18: "if I search watch tv or Apple TV i need high quality art not just generic images"; 16:31 "I want
brand logos stop excluding them". Read on his box: typing "Apple TV" in a picture editor's Find returned stock photos — a
remote control, "graphical user interface", other companies' logos.

ProOS already carries each service's REAL logo tile (proos/appart.py — the app artwork pack and the tiles a box has
fetched or been given; 600×360, the logo on its own colour). When the words typed name one of those services, this makes
that tile into a background-size picture (1536×1024: the tile's own colour filling the frame, the logo large in the
middle, a soft darkening toward the edges) with ffmpeg — the tool the box already has (register 700) — and keeps it
beside the other made pictures (www/proos_scenes), so it is an ordinary "/local/…" picture to every page and every save.

Nothing is drawn or invented here and no image engine is asked: it is the real tile, enlarged. No ffmpeg, no tile, or a
failed run: nothing is offered — never an error, never a broken tile.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess

from . import appart as _aa

_W, _H = 1536, 1024          # the size every made background is (scenephotos: 1536x1024)
_LOGO_W = 1150               # plumbing: how wide the tile is drawn inside it
_TIMEOUT = 25
# Ordinary words the pack happens to hold a tile or a short alias for ("tv" → Apple TV, "max" → HBO Max, "calm"): typed
# alone they are words, not brands. A name of two or more words ("apple tv", "prime video") is never filtered.
_ORDINARY = {"tv", "max", "music", "movies", "movie", "sport", "sports", "games", "game", "kids", "news", "radio",
             "calm", "channels", "store", "play", "live", "video", "videos", "photos", "podcasts", "settings",
             "search", "home", "arcade", "fitness", "computers", "facetime", "now", "plus", "go", "watch", "listen"}
_CAPS = {"tv": "TV", "abc": "ABC", "hbo": "HBO", "nba": "NBA", "nfl": "NFL", "espn": "ESPN", "f1": "F1", "sbs": "SBS",
         "dazn": "DAZN", "iview": "iview", "bbc": "BBC", "ufc": "UFC", "afl": "AFL"}


def _known() -> set:
    try:
        al = {k for k in _aa._aliases().keys() if not k.startswith("_")}
    except Exception:                                            # noqa: BLE001
        al = set()
    return _aa._ls(_aa._BUNDLED) | _aa._ls(_aa._UPLOADED) | al


def brand_for(words: str):
    """The tile slug of a service named in these words, or None. Longest name first; one ordinary word is never a brand."""
    toks = re.findall(r"[a-z0-9]+", (words or "").lower())
    if not toks:
        return None
    known = _known()
    try:
        al = _aa._aliases()
    except Exception:                                            # noqa: BLE001
        al = {}
    for n in range(min(len(toks), 5), 0, -1):
        for i in range(0, len(toks) - n + 1):
            cand = "_".join(toks[i:i + n])
            if cand not in known:
                continue
            if n == 1 and (len(cand) < 4 or cand in _ORDINARY):
                continue
            s = al.get(cand, cand)
            if _aa.tile_path(s):
                return s
    return None


def name_of(slug_: str) -> str:
    return " ".join(_CAPS.get(w, w.capitalize()) for w in (slug_ or "").split("_") if w)


def command(tile: str, out: str) -> list:
    """The one ffmpeg run: the tile's own corner colour fills 1536×1024, the tile sits large in the middle, edges darkened."""
    graph = ("color=c=0x0b0d12:s=%dx%d[base];[0]split[a][b];"
             "[a]crop=6:6:10:10,scale=%d:%d:flags=neighbor,gblur=sigma=2[bg];[base][bg]overlay=0:0[bb];"
             "[b]scale=%d:-2:flags=lanczos[lg];[bb][lg]overlay=(W-w)/2:(H-h)/2,vignette=PI/5,format=yuvj420p"
             % (_W, _H, _W, _H, _LOGO_W))
    return [shutil.which("ffmpeg") or "ffmpeg", "-v", "error", "-y", "-i", tile, "-filter_complex", graph,
            "-frames:v", "1", "-q:v", "3", out]


def offer(words: str, www: str | None = None):
    """A photo-list entry for the brand these words name — made on first ask, reused after — or None."""
    try:
        s = brand_for(words)
        if not s or not shutil.which("ffmpeg"):
            return None
        tile = _aa.tile_path(s)
        if not tile:
            return None
        if www is None:
            from . import scenephotos as _sp
            www = _sp._www_dir()
        out = os.path.join(www, "brand_%s.jpg" % s)
        if not (os.path.isfile(out) and os.path.getmtime(out) >= os.path.getmtime(tile)):
            tmp = out + ".tmp.jpg"
            r = subprocess.run(command(tile, tmp), capture_output=True, timeout=_TIMEOUT)
            if r.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 2000:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                return None
            os.replace(tmp, out)
        url = "/local/proos_scenes/brand_%s.jpg" % s
        nm = name_of(s)
        return {"thumb": url, "url": url, "credit": nm, "credit_url": "", "link": "", "alt": nm + " — its own logo",
                "track": "", "own": True}
    except Exception:                                            # noqa: BLE001
        return None


def lead(res: dict, entry):
    """Put the brand's picture first in a photo-search answer; with one to show, a failed search is not an error."""
    if not entry:
        return res
    out = dict(res or {})
    out.pop("error", None)
    out.pop("needs_key", None)
    out["photos"] = [entry] + list(out.get("photos") or [])
    out.setdefault("source", {"name": "ProOS", "url": ""})
    return out
