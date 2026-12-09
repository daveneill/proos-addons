"""
navconfig `on_now` bench — run: python3 tests/navconfig_on_now_bench.py

Register 1795. Dave, 9 Dec 2026 13:47: "maybe have a section in Pro that can
enable disable device types to be including in On Now"; 13:53 "yeah go with
that order" (step 3); "yes" to the plan: one switch per device type, set in
Pro, kept by Core, read by every screen.

Core's part: navconfig._clean whitelists keys — without this the switches
would be silently STRIPPED on save. Pinned here:
  * on_now survives save() -> load()
  * only the six types that have a switch are kept, and only true/false
  * a config without it is untouched (no invented key): the defaults are the
    dashboard's, which are exactly what On Now showed before this build
  * the pages and `offered` are not disturbed by it
"""
import os
import sys
import tempfile

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
_TMP = tempfile.mkdtemp(prefix="proos_nav_on_")
os.environ["PROOS_DATA_DIR"] = _TMP

from proos import navconfig                                    # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + f"  wanted {want!r} got {got!r}")


out = navconfig.save({"home": ["media"], "areas": {}, "offered": ["media"],
                      "on_now": {"light": True, "fan": False}})
check("save keeps on_now", out.get("on_now"), {"light": True, "fan": False})
check("load round-trips it", navconfig.load().get("on_now"),
      {"light": True, "fan": False})
check("the pages are not disturbed", (out.get("home"), out.get("offered")),
      (["media"], ["media"]))

out = navconfig.save({"home": [], "on_now": {
    "light": True, "fan": False, "climate": True, "shade": False,
    "vacuum": True, "irrigation": False}})
check("all six types are kept", sorted(out.get("on_now", {})),
      ["climate", "fan", "irrigation", "light", "shade", "vacuum"])

out = navconfig.save({"home": [], "on_now": {
    "fan": False, "garage": False, "lock": False, "plug": True,
    "tv": False, "nonsense": True}})
check("a type with no switch is dropped (warnings always show; plugs are "
      "per plug)", out.get("on_now"), {"fan": False})

out = navconfig.save({"home": [], "on_now": {"fan": "off", "shade": 0,
                                             "climate": None, "light": True}})
check("only true/false is kept", out.get("on_now"), {"light": True})

out2 = navconfig.save({"home": ["media"], "areas": {}})
check("a config without it: no key invented", "on_now" in out2, False)
check("  and load agrees", "on_now" in navconfig.load(), False)
check("junk on_now is ignored, not crashed",
      "on_now" in navconfig.save({"home": [], "on_now": ["fan"]}), False)

print(f"\n{PASS} checks passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
