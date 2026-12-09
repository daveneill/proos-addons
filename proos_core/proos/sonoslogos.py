"""SONOS GIVES EVERY SERVICE ITS LOGO — register 1827 (9 Dec 2026).

Dave: "Sonos has art for all services" · "And any service added to Sonos" · "Sonos API will provide the artwork look again".
He was right. Sonos publishes one list of every music service's logo (read in his Chrome, register 1826):

    https://update-services.sonos.com/services/mslogo.xml
    <images><sized><service id="77575"><image placement="square:x-large">https://integration-image-assets.ws.sonos.com/…png</image>…

The id is the service's own number × 256 + 7 (Sonos Radio is 303 → 77575). So a logo is found by the NUMBER the speaker already
gives for a service — no names, no domains, and any service added to the speakers is covered.

The list and each picture are kept ON THE BOX: a wall screen must never wait on the internet for a tile. The list is read
again once a day; a day Sonos cannot be reached never empties what is kept. Only Sonos's own https addresses are read.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.parse

LIST_URL = "https://update-services.sonos.com/services/mslogo.xml"
DIR = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "sonos_logos")
KEEP_S = 24 * 3600
_SIZES = ("square:x-large", "square:large", "square", "square:medium", "square:small", "square:x-small")   # largest first
_MEM = {}                 # {"at": when read, "logos": {service number: address}}
_lock = threading.Lock()
_busy = [False]


def _sonos_https(url):
    try:
        u = urllib.parse.urlparse(url or "")
        return u.scheme == "https" and (u.hostname or "").endswith(".sonos.com")
    except Exception:                                            # noqa: BLE001
        return False


def parse(xml_text):
    """{service number: the address of its largest logo} from Sonos's list."""
    import xml.etree.ElementTree as ET
    out = {}
    try:
        root = ET.fromstring(xml_text or "")
    except (ET.ParseError, TypeError):
        return out
    for sized in root.iter("sized"):
        for s in sized.findall("service"):
            try:
                n = int(s.get("id"))
            except (TypeError, ValueError):
                continue
            if n < 7 or (n - 7) % 256:
                continue
            best = None
            for im in s.findall("image"):
                p, u = im.get("placement"), (im.text or "").strip()
                if p in _SIZES and _sonos_https(u) and (best is None or _SIZES.index(p) < _SIZES.index(best[0])):
                    best = (p, u)
            if best:
                out[(n - 7) // 256] = best[1]
    return out


def _get_text(url):
    import urllib.request
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "ProOS"}), timeout=8) as r:
        return r.read(6_000_000).decode("utf-8", "replace")


def _get_bytes(url):
    import urllib.request
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "ProOS"}), timeout=8) as r:
        return r.read(1_500_000)


def _kept():
    if _MEM.get("logos") is not None:
        return _MEM
    try:
        with open(os.path.join(DIR, "list.json"), encoding="utf-8") as fh:
            d = json.load(fh)
        _MEM.update(at=float(d.get("at") or 0), logos={int(k): v for k, v in (d.get("logos") or {}).items() if _sonos_https(v)})
    except Exception:                                            # noqa: BLE001
        pass
    return _MEM


def _refresh(now, fetch):
    try:
        m = parse((fetch or _get_text)(LIST_URL))
    except Exception:                                            # noqa: BLE001
        m = {}
    with _lock:
        if m:                                                    # a bad day never empties what is kept
            _MEM.update(at=now, logos=m)
            try:
                os.makedirs(DIR, exist_ok=True)
                tmp = os.path.join(DIR, "list.json.tmp")
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"at": now, "logos": {str(k): v for k, v in m.items()}}, fh)
                os.replace(tmp, os.path.join(DIR, "list.json"))
            except Exception:                                    # noqa: BLE001
                pass
        elif _MEM.get("logos") is not None:
            _MEM["at"] = now - KEEP_S + 3600                     # try again in an hour, not on every call
    return dict(_MEM.get("logos") or {})


def logos(now=None, fetch=None):
    """{service number: address}. Kept a day. The first reading waits for Sonos; later ones never hold a page up."""
    now = time.time() if now is None else now
    k = _kept()
    have = k.get("logos")
    if have is not None and now - k.get("at", 0) < KEEP_S:
        return dict(have)
    if have is None or fetch is not None:
        return _refresh(now, fetch)

    def bg():
        try:
            _refresh(time.time(), None)
        finally:
            _busy[0] = False
    if not _busy[0]:
        _busy[0] = True
        threading.Thread(target=bg, name="sonos-logos", daemon=True).start()
    return dict(have)


def _mark(url):
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]


def url_for(service_id, now=None, fetch=None):
    """Core's own address for the service's logo ('' when Sonos lists none). The mark changes when Sonos changes the picture."""
    try:
        sid = int(service_id)
    except (TypeError, ValueError):
        return ""
    u = logos(now, fetch).get(sid)
    return "/speakers/music/logo/%d.png?v=%s" % (sid, _mark(u)) if u else ""


def _is_picture(data):
    return bool(data) and (data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff")


def picture(service_id, now=None, fetch=None, fetch_bytes=None):
    """The logo's bytes, from the box's own copy; fetched from Sonos once. None when there is none."""
    try:
        sid = int(service_id)
    except (TypeError, ValueError):
        return None
    u = logos(now, fetch).get(sid)
    if not u:
        return None
    path = os.path.join(DIR, "%d-%s.img" % (sid, _mark(u)))
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        if _is_picture(data):
            return data
    except OSError:
        pass
    try:
        data = (fetch_bytes or _get_bytes)(u)
    except Exception:                                            # noqa: BLE001
        return None
    if not _is_picture(data):
        return None
    try:
        os.makedirs(DIR, exist_ok=True)
        for f in os.listdir(DIR):                                # an older picture of this service goes
            if f.startswith("%d-" % sid) and f.endswith(".img"):
                os.remove(os.path.join(DIR, f))
        with open(path, "wb") as fh:
            fh.write(data)
    except Exception:                                            # noqa: BLE001
        pass
    return data
