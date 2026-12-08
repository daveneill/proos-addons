"""THE SCREEN'S LOGIN IS NOT A PERSON — register 950.
Run: python3 tests/the_screen_login_is_not_a_person_bench.py

Dave, 18 Oct 2026, Pro › Manage Users on the flashed G-Flip: "dont think we need to see ProOS Panel Screen as a user".
DRIVEN: the real users.list_users against a stand-in platform holding the people and the panel's own login.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
os.environ.setdefault("PROOS_DATA_DIR", tempfile.mkdtemp(prefix="proos_users_"))
from proos import users as U                                       # noqa: E402
from proos import panelsetup as P                                  # noqa: E402

PASS, FAIL = 0, []


def check(name, cond):
    global PASS
    if cond:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name)


RAW = [{"id": "d", "name": "ProOS Developer", "username": "developer", "group_ids": ["system-admin"], "is_owner": True},
       {"id": "i", "name": "Installer", "username": "installer", "group_ids": ["system-admin"]},
       {"id": "p", "name": "ProOS Panel Screen", "username": "proos-panel", "group_ids": ["system-users"], "local_only": True},
       {"id": "h", "name": "Home", "username": "home", "group_ids": ["system-users"]}]
got = U.list_users(lambda t, **f: list(RAW))
names = [u.get("name") for u in got]
check("Manage Users lists the people — not the wall panel's own login — got %r" % names,
      "ProOS Panel Screen" not in names and {"ProOS Developer", "Installer", "Home"} <= set(names))
check("  …the name left out is the one Core makes for the screen (one name, two places agree)",
      U.SCREEN_LOGINS == (P.PANEL_USERNAME,))
check("  …a person who happens to share the display name is still listed (it is the login that is left out)",
      len(U.list_users(lambda t, **f: [{"id": "x", "name": "ProOS Panel Screen", "username": "dave", "group_ids": ["system-users"]}])) == 1)

# ── REGISTER 1765 — Dave, 9 Dec 2026 06:21 (photo of Pro › Manage Users: "ProOS Remote 0326 · HOMEOWNER"): "Why is this ProOS
# Remote 0326 here this is a user section to manage users and this is not a user". It is the handheld remote's own login —
# Core makes one for each remote an installer accepts (proos/remotes.py, "proos-remote-<serial>"), exactly as it makes the
# wall panel's. A device's login is not a person: it is left out of the list, like the panel's (950).
from proos import remotes as RM                                    # noqa: E402
RAW2 = RAW + [{"id": "r", "name": "ProOS Remote 0326", "username": "proos-remote-0127a260301t0326", "group_ids": ["system-users"], "local_only": True}]
got2 = U.list_users(lambda t, **f: list(RAW2))
check("HIS PHOTO: the handheld remote's own login is not listed as a person — got %r" % [u.get("name") for u in got2],
      "ProOS Remote 0326" not in [u.get("name") for u in got2] and len(got2) == 3)
check("  …the name left out is the one Core makes for a remote (one rule, two places agree)",
      U.DEVICE_LOGIN_PREFIXES == ("proos-remote-",) and '"proos-remote-" + serial.lower()' in open(RM.__file__.replace(".pyc", ".py"), encoding="utf-8").read())
check("  …a person whose username merely contains the word is still listed",
      len(U.list_users(lambda t, **f: [{"id": "x", "name": "Remi", "username": "my-proos-remote-fan", "group_ids": ["system-users"]}])) == 1)

print("\n%d checks passed, %d failed%s" % (PASS, len(FAIL), ("  " + repr(FAIL)) if FAIL else ""))
sys.exit(1 if FAIL else 0)
