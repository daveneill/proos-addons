"""A brand typed in a picture editor offers that brand's own logo art — run: python3 tests/a_brand_typed_offers_its_own_logo_art_bench.py

Register 1747. Dave, 7 Dec 2026 16:18: "if I search watch tv or Apple TV i need high quality art not just generic images";
16:31 "I want brand logos stop excluding them"; 16:47 "just do it please".
READ on his box: "Apple TV" in Find returned stock photos — a remote control, "graphical user interface", other companies'
logos. ProOS already carries each service's REAL logo tile (the app artwork pack, 600×360). NOW: when the words name a
service ProOS has a tile for, the first photo offered is that logo, set large on its own colour at background size
(1536×1024), made on the box with the tool it already has (ffmpeg) and kept beside the other made pictures — so it is an
ordinary picture to every page. No drawing of logos, no image engine: the real tile, enlarged.

DRIVEN: brandart with the real shipped pack. The picture itself is made only where ffmpeg exists (the box, the build
machine); where it does not, that is said, and "no picture, no offer" is what is checked.
"""
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_brand_")
from proos import appart as AA            # noqa: E402
AA._BUNDLED = os.path.join(HERE, "..", "appart")
from proos import brandart as BA          # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


check("'Apple TV' is Apple TV", BA.brand_for("Apple TV"), "apple_tv")
check("…however it is written ('apple tv+', 'APPLE  TV')", (BA.brand_for("apple tv+"), BA.brand_for("APPLE  TV")), ("apple_tv", "apple_tv"))
check("a brand inside a phrase is found ('Watch Netflix', 'kayo sports in the lounge')", (BA.brand_for("Watch Netflix"), BA.brand_for("kayo sports in the lounge")), ("netflix", "kayo"))
check("the longest name wins ('abc iview' is not 'abc kids')", BA.brand_for("ABC iview tonight"), "abc_iview")
check("ordinary words are NOT brands, even where the pack has a short alias for them ('watch tv', 'max volume', 'music', '10 minutes')",
      [w for w in ("watch tv", "max volume", "play music", "10 minutes", "movie night", "Kitchen", "calm", "") if BA.brand_for(w)], [])
check("a name ProOS has no tile for is not offered", BA.brand_for("Zorblax Plus"), None)

cmd = BA.command("/x/apple_tv.png", "/y/out.jpg")
check("the picture is the real tile, enlarged on its own colour: 1536×1024, tile in, one JPEG out",
      (cmd[0].endswith("ffmpeg"), "/x/apple_tv.png" in cmd, cmd[-1], any("1536" in c and "1024" in c for c in cmd)), (True, True, "/y/out.jpg", True))

www = tempfile.mkdtemp(prefix="proos_www_")
have = bool(shutil.which("ffmpeg"))
o = BA.offer("Apple TV", www=www)
if have:
    p = os.path.join(www, "brand_apple_tv.jpg")
    check("ON A MACHINE WITH ffmpeg: the picture is made and kept beside the other made pictures", os.path.isfile(p) and os.path.getsize(p) > 5000, True)
    check("…and offered as an ordinary picture address, first, marked as ProOS's own (no photographer, nothing to report to Unsplash)",
          (o.get("url"), o.get("thumb"), o.get("own"), o.get("track"), o.get("credit")), ("/local/proos_scenes/brand_apple_tv.jpg", "/local/proos_scenes/brand_apple_tv.jpg", True, "", "Apple TV"))
    t0 = os.path.getmtime(p)
    BA.offer("Apple TV", www=www)
    check("…made once: a second ask reuses it", os.path.getmtime(p), t0)
else:
    print("NOTE  no ffmpeg on this machine — the picture itself is not made here (it is on the box and the build machine)")
    check("NO ffmpeg: no picture, so no offer — never an error, never a broken tile", o, None)
check("words that are not a brand: nothing offered", BA.offer("watch tv", www=www), None)

SRV = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
# RE-PINNED, register 1748, with cause (Dave 17:23: "we will get rid of the unsplash"): Find no longer has a photo-search
# answer for the brand picture to lead — its route answers from picturefind, which puts the brand picture first itself.
PFSRC = open(os.path.join(HERE, "..", "proos", "picturefind.py"), encoding="utf-8").read()
check("WIRING: Find's route answers from picturefind, which offers the brand's picture first",
      ("_pf.find(" in SRV, PFSRC.index("_ba.offer(") < PFSRC.index("_scene_pictures(q)")), (True, True))
lead = BA.lead({"error": "Unsplash's hourly limit is used up"}, {"url": "/local/proos_scenes/brand_x.jpg", "own": True})
check("the brand's picture is offered even when the photo search itself failed", (len(lead.get("photos") or []), "error" in lead), (1, False))
lead = BA.lead({"photos": [{"url": "u1"}], "source": {"name": "Unsplash"}}, {"url": "b", "own": True})
check("…and leads the photos when it worked", [p["url"] for p in lead["photos"]], ["b", "u1"])
check("no brand: the answer is untouched", BA.lead({"photos": [{"url": "u1"}]}, None), {"photos": [{"url": "u1"}]})

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
