"""A diagnostic: the pages note when they stop answering, Core keeps the notes — run: python3 tests/the_pages_note_when_they_freeze_bench.py

Register 1116. Dave, 31 Oct 13:48: in the ProOS app on his Mac clicks go dead "for maybe 10 seconds" with no hand
pointer, "mainly pro". Measured in Chrome the same day: Pro answered every click. The pages now record whether THEY
froze inside the Mac app (proos/uistall.py + a watcher in each page). DRIVEN: uistall.record/recent on a temp file —
kept, junk refused, the 500-line cap; then the page watcher itself (both pages' real code, run in node with a stopped
clock) — a 10-second freeze is noted with what was clicked and posted to /ui/stall. A diagnostic: remove with it.
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import uistall as U          # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  %s\n        wanted %r\n        got    %r" % (name, want, got))


d = tempfile.mkdtemp()
P = os.path.join(d, "ui_stalls.jsonl")
n = U.record({"app": "pro", "build": "2026102630",
              "stalls": [{"at": "2026-10-31T02:50:00Z", "ms": 9800, "page": "Devices", "last": "Areas", "since_click": 40}]},
             "Mozilla/5.0 (Macintosh)", path=P)
check("a freeze note is kept", n, 1)
r = U.recent(10, path=P)
check("  ...and read back with what was clicked, the page and how long", (r[0]["app"], r[0]["ms"], r[0]["page"], r[0]["last"], r[0]["since_click"]),
      ("pro", 9800, "Devices", "Areas", 40))
check("junk is refused (no list)", U.record({"stalls": "x"}, path=P), 0)
check("junk is refused (no length)", U.record({"stalls": [{"ms": 0}, {"ms": "a"}, 5]}, path=P), 0)
import contextlib, io                  # noqa: E401,E402
with contextlib.redirect_stdout(io.StringIO()):   # 600 log lines are the module working, not the bench's report
    for i in range(30):
        U.record({"app": "dashboard", "stalls": [{"ms": 700 + j} for j in range(20)]}, path=P)
check("only the last 500 notes are kept on disk", len(open(P).read().splitlines()), 500)
check("nothing to read gives an empty list, never an error", U.recent(5, path=os.path.join(d, "none.jsonl")), [])

# the page watcher, both pages' real code, run with a clock that stops for 10 s
JS = r"""
const fs=require('fs'); const src=fs.readFileSync(process.argv[1],'utf8');
const a=src.indexOf('// 1116 — A DIAGNOSTIC'); const b=src.indexOf('})();',a)+5; const code=src.slice(a,b);
let now=1000, timers=[], posted=[], listeners={};
let later=[]; const win={ipTap:function(){ now+=3000; return 1; }};
const ctx={performance:{now:()=>now}, document:{visibilityState:'visible', addEventListener:(t,f)=>{listeners[t]=f;}},
  setInterval:(f,ms)=>timers.push([f,ms]), setTimeout:(f)=>later.push(f), window:win, Date, JSON, String, Math,
  fetch:(u,o)=>{posted.push([u,JSON.parse(o.body)]); return Promise.resolve({ok:true});},
  PROOS_BUILD:'x', proosCoreBase:()=>'', proCoreUrl:()=>'', curPage:'home', curRoom:-1, CONFIG:{rooms:[]}};
ctx.document.querySelector=()=>({textContent:'Devices'});
require('vm').runInNewContext(code, ctx);
const tick=timers.find(t=>t[1]===100)[0], flush=timers.find(t=>t[1]===15000)[0];
const btn={closest:()=>btn, getAttribute:()=>null, textContent:'Areas', tagName:'SPAN'};
later.forEach(f=>f());
now=1100; tick(); listeners.pointerdown({target:btn}); now=1200; tick(); now=11200; tick(); now=11300; tick();
win.ipTap(); tick(); now+=100; tick();
flush();
console.log(JSON.stringify(posted));
"""
# RE-PINNED, register 1740 (7 Dec 2026): Pro's freeze diagnostic was taken out once the Mac freeze was cured (1728) —
# Pro no longer notes freezes, so only the dashboard is asked here. (The Pro check had also been red since 1725, whose
# request watcher this harness never learned; that harness fault goes with it.)
for page in ("dashboard.html",):
    out = subprocess.run(["node", "-e", JS, os.path.join(HERE, "..", "..", "deploy", page)], capture_output=True, text=True)
    try:
        posted = json.loads(out.stdout.strip() or "[]")
    except Exception:                                            # noqa: BLE001
        posted = []
    st = posted[0][1]["stalls"] if posted else []
    ok = bool(posted) and posted[0][0].endswith("/ui/stall") and len(st) >= 1 and st[0]["ms"] == 9900 \
        and st[0]["last"] == "Areas"
    check(page + ": a 10-second freeze is noted with what was clicked and posted to Core", ok, True)
    if page == "pro.html":
        # 1118: Pro also names its own step that ran during a freeze
        check("pro.html: a 3-second step during a freeze is named in its note (ipTap 3000)",
              len(st) == 2 and "ipTap 3000" in (st[1].get("work") or ""), True)
    if not ok:
        print("        " + (out.stderr or out.stdout)[:300])

SRV = open(os.path.join(HERE, "..", "server.py"), encoding="utf-8").read()
check("WIRING: Core takes the notes (POST ui/stall) and gives them back (GET ui/stall)",
      'if _p == "ui/stall":' in SRV and 'if parts == ["ui", "stall"]:' in SRV, True)
print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
