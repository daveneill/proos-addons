"""The picture editor offers the pictures already used in this home — run: python3 tests/the_editor_offers_pictures_already_in_the_home_bench.py

Register 1745. Dave, 7 Dec 2026 15:57: "there seems to be pics already there when you first open to choose from can these
be backgrounds already being used". READ on his box: 12 rooms wear their own pictures (the platform's image store), Home
wears a photo, scenes wear photos and made pictures — and the row an editor opens with is nine stock photos, none of them
his. NOW: Core lists the pictures the home already uses (rooms' and scenes'), each with a small copy to draw as a tile, and
the editors show those first. Picking one for a scene keeps it as that picture (it used to be swapped for a stock one).

DRIVEN: scenephotos.in_use with his box's shapes; scenephotos.match. Wiring named as such.
"""
import os
import sys

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import scenephotos as SP   # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


ID1, ID2 = "c8b059fd59a550d2cf61152f05ada833", "887e6c406ac6e10c9bbab71668e26e41"
AREAS = [{"area_id": "bedroom", "name": "Bedroom", "picture": "/api/image/serve/%s/original" % ID1},
         {"area_id": "study", "name": "Study", "picture": "/api/image/serve/%s/512x512" % ID2},
         {"area_id": "home", "name": "Home", "picture": "https://images.unsplash.com/photo-1617814086906-d847a8bc6fca?ixid=M3&w=2400&q=80"},
         {"area_id": "hall", "name": "Hall", "picture": None},
         {"area_id": "twin", "name": "Twin", "picture": "/api/image/serve/%s/original" % ID1}]
STORE = {"scene.work": {"photo": "https://images.unsplash.com/photo-1?w=1400&q=80", "name": "Work"},
         "scene.movie": {"photo": "/local/proos_scenes/movie.png"},
         "scene.same": {"photo": "/api/image/serve/%s/original" % ID1},
         "scene.none": {"name": "No picture"}}

r = SP.in_use(AREAS, STORE, first="areas")
urls = [x["url"] for x in r]
check("rooms first, then scenes; each picture once; rooms without one skipped", urls,
      ["/api/image/serve/%s/original" % ID1, "/api/image/serve/%s/512x512" % ID2,
       "https://images.unsplash.com/photo-1617814086906-d847a8bc6fca?ixid=M3&w=2400&q=80",
       "https://images.unsplash.com/photo-1?w=1400&q=80", "/local/proos_scenes/movie.png"])
check("a room's picture gets a SMALL copy for its tile (Core's own resizer), never the 2.7 MB original", r[0]["thumb"], "/photo/%s?w=320" % ID1)
check("a photo from Unsplash gets a small copy too", (r[2]["thumb"].startswith("https://images.unsplash.com/photo-1617814086906-d847a8bc6fca?"), "w=400" in r[2]["thumb"], "w=2400" in r[2]["thumb"]), (True, True, False))
check("a made picture kept on the box is offered as it is", r[4]["thumb"], "/local/proos_scenes/movie.png")
s = SP.in_use(AREAS, STORE, first="scenes")
check("for a scene's editor the scenes' pictures come first", [x["url"] for x in s][:2], ["https://images.unsplash.com/photo-1?w=1400&q=80", "/local/proos_scenes/movie.png"])
many = [{"picture": "/api/image/serve/%032x/original" % i} for i in range(40)]
check("never more than 12", len(SP.in_use(many, {}, first="areas")), 12)
check("nothing in use, or nothing readable: an empty list, never an error", (SP.in_use([], {}), SP.in_use(None, None), SP.in_use([{"picture": 5}], {"x": "y"})), ([], [], []))

check("picking a room's picture for a scene keeps THAT picture (it was swapped for a stock photo)",
      SP.match("/api/image/serve/%s/original" % ID1), "/api/image/serve/%s/original" % ID1)
check("…a stock word is still matched to its stock photo", SP.match("relax") == SP.default_url() or SP.match("relax").startswith("http"), True)

SRV = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
check("WIRING: both editors' opening lists carry the in-use pictures", SRV.count('"in_use": _pictures_in_use('), 2)
check("WIRING: saving a scene's photo lets a room's picture through as it is", 'startswith(("http", "/local/", "/api/image/serve/"))' in SRV, True)

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
