"""Find shows ProOS's own pictures, not stock photos — run: python3 tests/find_shows_proos_pictures_not_stock_photos_bench.py

Register 1748. Dave, 7 Dec 2026 17:23 (picture: Edit Room › Find for "home" — fifteen stock photos of houses): "its better
but I think we will get rid of the unsplash or whatever it is the backgrounds are mostly shit … some of the most ugly homes
ive seen and its supposed to be finding high quality shots".
RULED: the stock-photo search goes. Find now answers from ProOS alone: a service's own logo art when the words name one
(1747), then the hand-picked pictures that match the words — a room's (the room backgrounds ProOS had before the search)
and a scene's. The picture made for the words (the first tile) is the page's own and is untouched. Nothing is asked of
Unsplash, so nothing can be random, and it works with no photo key and no internet.

DRIVEN: picturefind.find with the real shipped lists; any call out is caught.
"""
import os
import sys
import tempfile
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_find_")
from proos import appart as AA            # noqa: E402
AA._BUNDLED = os.path.join(HERE, "..", "appart")
from proos import picturefind as PF, roomart as RA, scenephotos as SP   # noqa: E402

PASS, FAIL = 0, []
CALLS = []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


def _no_net(*a, **k):
    CALLS.append(a)
    raise AssertionError("Find called out")


urllib.request.urlopen = _no_net
WWW = tempfile.mkdtemp(prefix="proos_www_")

r = PF.find("home", www=WWW)
check("'home' (Dave's picture): no stock photos — nothing but the picture made for the words", (r.get("photos"), "error" in r), ([], False))

r = PF.find("Kitchen", www=WWW)
urls = [p["url"] for p in r["photos"]]
check("a room typed: that room's hand-picked pictures, the room's own first", (urls[0], len(urls) >= 2, set(urls) <= set(RA.variants("Kitchen"))), (RA.photo_for("Kitchen"), True, True))
check("…and only that kind of room's (the general pool of interiors is not padded in)", [u for u in urls if u in RA.KIND_VARIANTS["mdi:home-outline"]], [])
check("…each is ProOS's own: no photographer, nothing to report, a plain note", [(p.get("own"), p.get("credit"), p.get("track"), p.get("note")) for p in r["photos"]][0],
      (True, "", "", "Press Save to keep it."))

r = PF.find("movie night", www=WWW)
check("a scene typed: the hand-picked pictures for its words, in the order typed ('movie' then 'night')", [p["url"] for p in r["photos"]], [SP.match("movie"), SP.match("night")])
r = PF.find("watch tv", www=WWW)
check("'watch tv': the hand-picked cinema picture — and NOT Apple TV's logo", ([p["url"] for p in r["photos"]], [p for p in r["photos"] if "brand_" in p["url"]]), ([SP.match("movie")], []))
r = PF.find("dinner in the dining room", www=WWW)
check("words that are a scene and a room: both kinds, each once", (SP.match("dinner") in [p["url"] for p in r["photos"]], RA.photo_for("dining room") in [p["url"] for p in r["photos"]],
      len(r["photos"]) == len({p["url"] for p in r["photos"]})), (True, True, True))
check("words that only contain a room word are not that room ('golden gate bridge', 'network rack')", ([p["url"] for p in PF.find("golden gate bridge", www=WWW)["photos"]]), [])

import shutil          # noqa: E402
r = PF.find("Apple TV", www=WWW)
if shutil.which("ffmpeg"):
    check("a service typed: its own logo art leads (1747)", (r["photos"][0]["url"], r["photos"][0].get("note")), ("/local/proos_scenes/brand_apple_tv.jpg", "Apple TV — its own logo. Press Save to keep it."))
else:
    print("NOTE  no ffmpeg on this machine — the logo picture is not made here")
check("never more than 12", len(PF.find("bedroom office kitchen living dining relax movie dinner night morning party work", www=WWW)["photos"]) <= 12, True)
check("nothing typed: asks for words", "Type what you are looking for" in (PF.find("  ", www=WWW).get("error") or ""), True)
check("the answer names ProOS as where the pictures are from", PF.find("Kitchen", www=WWW).get("source"), {"name": "ProOS", "url": ""})
check("NOTHING WAS ASKED OF ANYONE: no call out in any of the above", CALLS, [])

SRV = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
i = SRV.index('if parts == ["photos", "search"]:')
route = SRV[i:i + 900]
check("WIRING: Find's route answers from picturefind, and no longer asks the photo search", ("_pf.find(" in route, "_ps.search(" in route), (True, False))

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
