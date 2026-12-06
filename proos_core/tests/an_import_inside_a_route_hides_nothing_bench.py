# AN IMPORT INSIDE A ROUTE MUST NOT TAKE THE NAME OF ONE OF CORE'S OWN FUNCTIONS — register 1718.
# 1717 wrote `from proos import securityview as _sv` inside do_GET and do_POST. `_sv` is Core's own call to the box's
# supervisor; an import anywhere in a function makes that name local to the WHOLE function, so every other `_sv(...)` in
# those two (backups, network, triggers, assist, HomeKit) would fail the moment it ran. Run: python3 core/tests/<this>
import ast, os, sys
src = open(os.path.join(os.path.dirname(__file__), '..', 'server.py'), encoding='utf-8').read()
tree = ast.parse(src)
top = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
bad = []
for fn in ast.walk(tree):
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)): continue
    local = set()
    for m in ast.walk(fn):
        if isinstance(m, (ast.Import, ast.ImportFrom)):
            for a in m.names: local.add((a.asname or a.name).split('.')[0])
    hit = local & top
    for name in sorted(hit):
        calls = [m.lineno for m in ast.walk(fn) if isinstance(m, ast.Call) and isinstance(m.func, ast.Name) and m.func.id == name]
        if calls: bad.append('%s() line %d imports "%s" and also calls Core\'s own %s() at %s' % (fn.name, fn.lineno, name, name, calls[:6]))
p = f = 0
def ok(c, m):
    global p, f
    if c: p += 1; print('  ok  ' + m)
    else: f += 1; print('  FAIL ' + m)
ok(not bad, '1. no route imports a module under the name of a Core function it also calls' + (' — ' + ' | '.join(bad) if bad else ''))
# RE-PINNED 1721, with cause: Dave had the Security Areas section removed, so its routes are gone; the rule above stands for every route.
ok(len(top) > 50, '2. the bench read Core (%d functions)' % len(top))
print('\n%d passed, %d failed' % (p, f)); sys.exit(1 if f else 0)
