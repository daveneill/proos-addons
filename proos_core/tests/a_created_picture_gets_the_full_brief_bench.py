"""A created picture gets the full brief — run: python3 tests/a_created_picture_gets_the_full_brief_bench.py

Register 1743. Dave, 7 Dec 2026 15:52: "the background generator … the backgrounds it gets are not great .. before we
changed it to search for everything and it just found room backgrounds it was great quality but needs to fixed or go back".
READ: since 1281 (10 Nov) words typed in a picture editor go to the image engine almost bare — "Kitchen" is sent as
"Kitchen. High-quality, sharp, well-lit image, wide landscape composition." The magazine brief that made the old room
backgrounds (premium architectural interior photograph, modern luxury home, professionally lit…) is only used when NO words
are typed, and the editor's one box needs words. So the good brief had become unreachable.
NOW: typed words still lead and are sent as written (1281 stands — "Aston Martin" stays an Aston Martin), followed by a
full photography brief; and when the words name a room or part of a house, the luxury-interior styling is added.

DRIVEN: the real build_prompt of areas and of scenes.
"""
import os
import sys

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import scenephotos as SP, roomart as RA   # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


def has(p, *words):
    return [w for w in words if w.lower() not in p.lower()]


k = RA.build_prompt("Kitchen", "Kitchen")
check("an area, 'Kitchen' typed: the words lead", k.startswith("Kitchen."), True)
check("  …with the full photography brief (missing words listed)", has(k, "professional photograph", "sharp focus", "well exposed", "wide landscape", "photorealistic", "magazine"), [])
check("  …and the luxury-home interior styling, because it names a room", has(k, "architectural interior photography", "modern luxury home", "uncluttered"), [])
check("  …nothing printed on it", has(k, "no added text", "watermarks"), [])
check("  …it is a much fuller brief than the 14 words it was", len(k.split()) >= 45, True)

m = RA.build_prompt("Bedroom", "dark moody bedroom with timber walls")
check("a described room keeps its own mood: nothing in the brief demands bright daylight", ("daylight" in m.lower(), m.startswith("dark moody bedroom with timber walls.")), (False, True))
check("  …and is styled as a luxury interior", has(m, "modern luxury home"), [])

f = RA.build_prompt("Bedroom", "a misty forest at dawn")
check("NOT a room ('a misty forest at dawn'): the words lead, the full brief follows", (f.startswith("a misty forest at dawn."), has(f, "professional photograph", "magazine")), (True, []))
check("  …and it is not turned into a room", ("interior" in f.lower(), "luxury home" in f.lower()), (False, False))

a = SP.build_prompt("Work", "Aston Martin DB12 on a coast road")
check("a scene, a car: the words lead, full brief, not a room", (a.startswith("Aston Martin DB12 on a coast road."), has(a, "professional photograph"), "luxury home" in a.lower()), (True, [], False))
s = SP.build_prompt("Movie Night", "cosy living room with the lights low")
check("a scene that names a room gets the interior styling too", has(s, "modern luxury home", "professional photograph"), [])

check("words that only CONTAIN a room word are not rooms ('golden gate bridge', 'fireworks', 'masterpiece')",
      [w for w in ("golden gate bridge at sunset", "fireworks over the harbour", "a masterpiece painting") if "luxury home" in RA.build_prompt("X", w).lower()], [])
check("house words that are rooms: each gets the styling",
      [w for w in ("pool at dusk", "alfresco", "home cinema", "the garden", "wine cellar", "ensuite", "Living Rooms") if "luxury home" not in RA.build_prompt("X", w).lower()], [])

n = RA.build_prompt("Bedroom", "")
check("NO words: the room's own interior photograph, unchanged", n.startswith("A premium architectural interior photograph of a calm bedroom in a modern luxury home."), True)
check("NO words, a scene: unchanged", SP.build_prompt("Relax", None).startswith("A premium, atmospheric interior photograph for a smart-home scene called 'Relax'"), True)

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
