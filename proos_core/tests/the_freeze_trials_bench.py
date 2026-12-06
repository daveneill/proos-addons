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
# 1725 — the drawing switches did not stop it (read on Dave's Mac, 6 Dec 18:02–18:06: 5.8 s, 5.0 s, 8.1 s with every switch
# off). A freeze note now also says what the page was WAITING ON and DOING: requests in flight, messages from the box and how
# long their handling took, whether the screen's own frame clock stopped too, and which of Pro's steps were still unfinished.
ok("' F:'" in pro and "' WS:'" in pro and "' RAF:'" in pro and "' A:'" in pro and "' FOC:'" in pro, "15. a freeze note carries requests, box messages, the frame clock, unfinished steps and focus")
ok(re.search(r"Object\.keys\(window\)", pro) is not None and "(open|render|load|paint|uni|_uni|refresh|rerender)" in pro, "16. every opening / drawing / loading step of Pro is timed, not a hand-picked 22")
import json, subprocess
JS = r"""
const fs=require('fs'); const src=fs.readFileSync(process.argv[1],'utf8');
const a=src.indexOf('// 1116 — A DIAGNOSTIC'); const b=src.indexOf('})();',a)+5; const code=src.slice(a,b);
let now=1000, timers=[], posted=[], later=[], raf=[];
const win={ fetch:(u,o)=>{ if(String(u).indexOf('/ui/')>=0){ if(o&&o.body) posted.push(JSON.parse(o.body)); return Promise.resolve({ok:true,json:()=>({trial:''})}); } return new Promise(()=>{}); } };
win.loadSite=function(){ return new Promise(()=>{}); };
const ctx={performance:{now:()=>now}, document:{visibilityState:'visible', hasFocus:()=>true, addEventListener:()=>{}, querySelector:()=>({textContent:'Devices'}), createElement:()=>({}), head:{appendChild(){}}, documentElement:{setAttribute(){},removeAttribute(){}}, styleSheets:[]},
  setInterval:(f,ms)=>timers.push([f,ms]), setTimeout:(f)=>later.push(f), requestAnimationFrame:(f)=>raf.push(f), window:win, Date, JSON, String, Math, Object, Promise,
  PROOS_BUILD:'x', proCoreUrl:()=>'', navigator:{userAgent:'x'}};
ctx.fetch=(...a)=>ctx.window.fetch(...a);
require('vm').runInNewContext(code, ctx);
later.forEach(f=>f());
const tick=timers.find(t=>t[1]===100)[0], flush=timers.find(t=>t[1]===15000)[0];
now=1100; tick(); ctx.window.fetch('http://box:8770/unifi/console?quick=1'); ctx.window.loadSite(); now=1200; tick(); now=7200; tick(); now=7300; tick(); flush();
console.log(JSON.stringify(posted));
"""
out = subprocess.run(["node", "-e", JS, os.path.join(HERE, "..", "..", "deploy", "pro.html")], capture_output=True, text=True)
try: st = json.loads(out.stdout.strip() or "[]")[0]["stalls"]
except Exception: st = []
w = st[0]["work"] if st else ""
ok(bool(st) and st[0]["ms"] == 5900, "17. DRIVEN: a 6-second freeze is noted (got %r %s)" % (st[0]["ms"] if st else None, out.stderr[-200:]))
ok("/unifi/console open" in w, "18. …naming the request still in flight, without its query (got %r)" % w[:200])
ok("loadSite" in w and "open" in w.split(" A:")[-1], "19. …and the step of Pro's that had not finished")
ok(len(open(os.path.join(HERE, "..", "proos", "uistall.py"), encoding="utf-8").read().split('"work": _clean(s.get("work"), ')[1].split(")")[0]) >= 3 and '"work": _clean(s.get("work"), 300)' not in open(os.path.join(HERE, "..", "proos", "uistall.py"), encoding="utf-8").read(), "20. Core keeps the longer note")
print("\n%d passed, %d failed" % (P, F)); sys.exit(1 if F else 0)
