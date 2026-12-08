"""A widget can be added to every screen — run: python3 tests/a_widget_can_be_added_to_every_screen_bench.py

Register 1766. Dave, 9 Dec 2026 09:47: "whan adding a widget it only adds on the device that you are on at the time it
needs to be like the App shortcuts and ask if it wants just this device or all devices same popup as the app shortcuts".
The box keeps, for each page (Home, or a room), the widgets that were added for ALL dashboards. Every screen brings
them onto that page; taking one off anywhere takes it off everywhere — the App Shortcuts' own behaviour.
DRIVEN: the real store (proos/sharedwidgets.py).
"""
import os
import sys
import tempfile

os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_sw_")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import sharedwidgets as W                             # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


check("nothing shared yet", W.listed("home"), [])
a = W.add("home", {"uid": "w1", "id": "weather", "size": 2, "sync": 1})
check("added for all dashboards: kept with an id of its own; this screen's own id and marks are not kept",
      (bool(a.get("share")), sorted(k for k in a["widget"] if k != "share")), (True, ["id", "size"]))
b = W.add("room_office", {"uid": "w2", "id": "device", "entity": "light.office_main_lights"})
c = W.add("room_office", {"uid": "w3", "id": "device", "entity": "cover.office_office_blinds"})
check("a page keeps its own list — and two of the same kind are two widgets", ([w["id"] for w in W.listed("home")], [w.get("entity") for w in W.listed("room_office")]),
      (["weather"], ["light.office_main_lights", "cover.office_office_blinds"]))
check("what it is pointed at travels with it", W.listed("room_office")[0], {"share": b["share"], "id": "device", "entity": "light.office_main_lights"})
check("taken off anywhere: off the box's list", (W.remove("room_office", b["share"]), [w["share"] for w in W.listed("room_office")]), (True, [c["share"]]))
check("taking off one that is not there changes nothing", (W.remove("home", "nope"), len(W.listed("home"))), (False, 1))
check("a page name that is not a page is refused", (W.add("../etc", {"id": "weather"}).get("error") is not None, W.add("home", {"nope": 1}).get("error") is not None), (True, True))
check("an App Shortcut keeps its own road (the room's shortcuts list) — it is not taken here", W.add("room_office", {"id": "apps", "app": "Netflix"}).get("error") is not None, True)
for i in range(60):
    W.add("room_kitchen", {"id": "device", "entity": "light.k%d" % i})
check("a page's list is bounded", len(W.listed("room_kitchen")), W.MAX)
W.clear()
check("factory reset empties it", (W.listed("home"), W.listed("room_office")), ([], []))
src = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
check("the doors are there, and a change is told to every open dashboard at once",
      (src.count('parts == ["widgets", "shared"]'), src.count('_dash_ping("widgets", '), "_sharedwidgets.clear()" in src), (2, 2, True))
print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
