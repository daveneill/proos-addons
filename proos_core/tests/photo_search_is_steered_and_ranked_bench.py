"""Photo search is steered and ranked — run: python3 tests/photo_search_is_steered_and_ranked_bench.py

Register 1744. Dave, 7 Dec 2026: the backgrounds Find gets "are not great". READ: the search sent the typed words to
Unsplash as they were and showed the first 15 in Unsplash's order — "Kitchen" is as likely to return a plate of food or a
tap as a room, and a small or little-liked photo ranks beside a great one.
NOW: words that name a room are searched as that room in a home (indoors: "… interior"; outdoors: "… luxury home");
anything else is searched exactly as typed (1281 stands). Core asks for 30, drops ones too small for a background when
enough remain, and shows the best 15 — Unsplash's own order, lifted by how well liked a photo is.

DRIVEN: the real photosearch.search with Unsplash stood in.
"""
import io
import json
import os
import sys
import urllib.parse

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import photosearch as PS   # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


SEEN = {}


def photo(i, likes=None, width=None):
    p = {"alt_description": "p%d" % i, "urls": {"raw": "https://images.unsplash.com/photo-%d?ixid=x" % i, "small": "s%d" % i},
         "user": {"name": "U%d" % i, "links": {"html": "https://unsplash.com/@u%d" % i}},
         "links": {"html": "https://unsplash.com/photos/%d" % i, "download_location": "https://api.unsplash.com/photos/%d/download" % i}}
    if likes is not None:
        p["likes"] = likes
    if width is not None:
        p["width"], p["height"] = width, int(width * 2 / 3)
    return p


def opener_for(results):
    def o(req, timeout=0):
        SEEN["q"] = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)
        return Resp(json.dumps({"results": results}).encode())
    return o


def asked(words):
    PS.search(words, "K", opener=opener_for([photo(1)]))
    return SEEN["q"]["query"][0]


check("a room indoors is searched as that room's interior", asked("Kitchen"), "Kitchen interior")
check("…a described room too", asked("dark moody bedroom"), "dark moody bedroom interior")
check("…not said twice when the words already say it", asked("kitchen interior design"), "kitchen interior design")
check("a part of the house outdoors is searched at a luxury home", asked("pool"), "pool luxury home")
check("anything else is searched exactly as typed (1281)", (asked("Aston Martin"), asked("a misty forest at dawn"), asked("golden gate bridge")),
      ("Aston Martin", "a misty forest at dawn", "golden gate bridge"))
check("Core asks for 30 to choose from", SEEN["q"]["per_page"][0], "30")

# 30 back: Unsplash's order, but a much-liked photo is lifted, and the 15 shown are the best 15
res = [photo(i, likes=5, width=4000) for i in range(30)]
res[20]["likes"] = 9000            # far down Unsplash's list, loved
res[2]["likes"] = 0
r = PS.search("Kitchen", "K", opener=opener_for(res))
alts = [p["alt"] for p in r["photos"]]
check("15 are shown", len(alts), 15)
check("the first in Unsplash's order still leads", alts[0], "p0")
check("a much-liked photo from far down the list is lifted into the 15", "p20" in alts, True)
check("…but does not jump the whole queue on likes alone", alts.index("p20") >= 1, True)

small = [photo(i, likes=5, width=4000) for i in range(30)]
for i in (0, 1, 2):
    small[i]["width"], small[i]["height"] = 1200, 800
r = PS.search("Kitchen", "K", opener=opener_for(small))
check("photos too small for a background are dropped when enough remain", [a for a in [p["alt"] for p in r["photos"]] if a in ("p0", "p1", "p2")], [])

few = [photo(i, likes=1, width=1200) for i in range(4)]
r = PS.search("Kitchen", "K", opener=opener_for(few))
check("…but never down to nothing: with only small ones, they are shown", len(r["photos"]), 4)

bare = [photo(i) for i in range(20)]               # a proxy that passes no likes or sizes
r = PS.search("Aston Martin", "K", opener=opener_for(bare))
check("no likes or sizes given: Unsplash's own order, the first 15", [p["alt"] for p in r["photos"]], ["p%d" % i for i in range(15)])
check("a photo still carries its picture, photographer, link and pick address", sorted(r["photos"][0].keys()),
      ["alt", "credit", "credit_url", "link", "thumb", "track", "url"])

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
