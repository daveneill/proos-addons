"""A DIAGNOSTIC: the Mac app's freeze, tried with one thing switched off at a time — register 1724. Run: python3 core/tests/the_freeze_trials_bench.py
Dave, 31 Oct: "I dont want likely cause I want the cause"; 6 Dec 13:58, to a diagnostic build with switches: "Sure".
Core holds ONE word list (the trial) in memory; Pro reads it and switches off frosted glass / the photo / motion / shadows /
filters / :has rules, and tags its freeze notes with the trial. Nothing changes on screen while no trial is set. Remove with 1116.
"""
import os, re, sys
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.join(HERE, ".."))
from proos import uistall as U          # noqa: E402
P = F = 0
def ok(c, m):
    global P, F
    if c: P += 1; print("  ok  " + m)
    else: F += 1; print("  FAIL " + m)
has = hasattr(U, "trial")
ok(has, "1. Core keeps a trial")
if has:
    ok(U.trial() == "", "2. no trial until one is set")
    ok(U.trial("noblur nophoto") == "noblur nophoto" and U.trial() == "noblur nophoto", "3. a trial is set and read back")
    ok(U.trial("noblur <script> rm -rf") == "noblur", "4. only the known switch words are kept")
    ok(U.trial("") == "", "5. and it is cleared")
srv = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
ok('parts == ["ui", "trial"]' in srv and '_p == "ui/trial"' in srv, "6. Core answers and takes /ui/trial")
pro = open(os.path.join(HERE, "..", "..", "deploy", "pro.html"), encoding="utf-8", errors="replace").read()
for i, w in enumerate(["noblur", "nophoto", "noanim", "noshadow", "nofilter"]):
    ok(re.search(r'html\[data-dx~="%s"\]' % w, pro) is not None, "%d. Pro has the %s switch" % (7 + i, w))
ok("/ui/trial" in pro and "data-dx" in pro and "nohas" in pro, "12. Pro reads the trial and applies it (and can drop its :has rules)")
ok(re.search(r"'DX='\s*\+", pro) is not None, "13. a freeze note says which trial was on")
ok(not re.search(r'html\[data-dx[^\]]*\][^{]*\{[^}]*\}', pro.replace('html[data-dx~=', 'X')) , "14. every switch needs its word — none applies with no trial")
print("\n%d passed, %d failed" % (P, F)); sys.exit(1 if F else 0)
