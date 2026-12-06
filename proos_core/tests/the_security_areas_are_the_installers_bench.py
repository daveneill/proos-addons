# THE SECURITY AREAS ARE THE INSTALLER'S TO SHOW, HIDE AND ORDER — register 1717. Dave, 6 Dec 2026 08:11: "All areas need a
# show or hide but areas 4-8 or no zones are hidden by default … need the ability to rearrange integration"; 08:15: "I would
# prefer the rearranging to be done by the installer only so in Pro".   Run: python3 core/tests/the_security_areas_are_the_installers_bench.py
import os, sys, re, tempfile, json
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp()
P = F = 0
def ok(c, m):
    global P, F
    if c: P += 1; print("  ok  " + m)
    else: F += 1; print("  FAIL " + m)
try:
    from proos import securityview as V
except Exception as e:                                          # noqa: BLE001
    V = None
ok(V is not None, "Core keeps the home's security view (proos/securityview.py)")
if V is not None:
    ok(V.load() == {"order": [], "show": [], "hide": []}, "1. a home nobody has set: no order, nothing forced — the dashboard's own rule decides")
    r = V.save({"order": ["alarm_control_panel.b", "alarm_control_panel.a", "light.x", 7, "alarm_control_panel.b"],
                "show": ["alarm_control_panel.area4", "switch.y"], "hide": ["alarm_control_panel.a", "alarm_control_panel.area4"]})
    ok(r["order"] == ["alarm_control_panel.b", "alarm_control_panel.a"], "2. the order is kept as given — alarm areas only, each once (got %r)" % r["order"])
    ok(r["hide"] == ["alarm_control_panel.a", "alarm_control_panel.area4"] and r["show"] == [], "2. an area marked both ways is hidden — Hide wins; nothing but alarm areas is kept")
    ok(V.load() == r, "3. what was saved is what is read back")
    with open(V.STORE, "w") as f: f.write("{not json")
    ok(V.load() == {"order": [], "show": [], "hide": []}, "4. a damaged file reads as unset — never an error")
    r = V.save({"show": ["alarm_control_panel.area4"]})
    ok(r == {"order": [], "show": ["alarm_control_panel.area4"], "hide": []}, "5. Show alone can be set (an area with no zones, shown on purpose)")
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server.py"), encoding="utf-8").read()
g = re.search(r'if parts == \["security", "view"\]:(.{0,400})', src, re.S)
ok(src.count('if parts == ["security", "view"]:') == 2, "6. Core has the read and the save: GET and POST security/view")
inst = re.search(r"_POST_INSTALLER = \((.*?)\n    \)", src, re.S)
pre = re.findall(r'"([^"]+)"', inst.group(1)) if inst else []
ok(any("security/view".startswith(x) for x in pre), "7. the SAVE is installer-only (his ruling: 'by the installer only')")
ok(not any("protect/security/x/arm".startswith(x) for x in pre), "7. … and arming from the dashboard is still the household's (1705 untouched)")
print("\n%d passed, %d failed" % (P, F)); sys.exit(1 if F else 0)
