"""A room device's conversation starts fresh after a quiet spell — run: python3 tests/a_room_devices_conversation_starts_fresh_bench.py

Register 1755. Dave, 8 Dec 2026 17:59: asked the Office microphone his favourite movie; it answered, then "wanted to
correct the weather it told me ealier when I had not asked for the weather".
READ ON HIS BOX: the microphone's conversation never ended — ONE conversation since 10 Nov. Today's question went to
Assist with the 2 Dec weather exchange still in front of it as if just said; it saw a forecast for 2–7 Dec on the 8th and
"corrected" it. The house's forecast was current. A ProOS fault, not the AI's.
NOW: a room device's conversation (a wall panel, a microphone) that has been quiet for ten minutes starts fresh. What was
said before is still in the record, to be looked up — it is never put in front of Assist as "just now". A person's own
conversation in the app is untouched.

DRIVEN: Assist's real conversation window (_sess_window / _sess_put) and its real save and load.
"""
import os
import sys
import tempfile

os.environ["PROOS_DATA_DIR"] = tempfile.mkdtemp(prefix="proos_fresh_")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import assist as A                                    # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "\n        wanted %r\n        got    %r" % (want, got))


OLD = [{"role": "user", "content": "How's the weather"}, {"role": "assistant", "content": "Today 31, tomorrow 31, Friday 24."}]
MIC, APP = ("mic_login", "panel-a0af0082"), ("dave", "mxe7m4g9juke")
NOW = 1_800_000_000.0

A._sess_put(MIC, list(OLD), now=NOW - 6 * 86400)
check("the microphone, six days quiet (his box): the old exchange is NOT put in front of Assist", A._sess_window(MIC, now=NOW), [])
A._sess_put(MIC, list(OLD), now=NOW - 11 * 60)
check("eleven minutes quiet: fresh", A._sess_window(MIC, now=NOW), [])
A._sess_put(MIC, list(OLD), now=NOW - 4 * 60)
check("four minutes on: the same conversation carries on", A._sess_window(MIC, now=NOW), OLD)
A._SESSIONS[MIC] = list(OLD); A._SESS_AT.pop(MIC, None)
check("a conversation kept from before this build (no time on it): fresh — never guessed to be recent", A._sess_window(MIC, now=NOW), [])
A._sess_put(APP, list(OLD), now=NOW - 6 * 86400)
check("a person's own conversation in the app is untouched, however old", A._sess_window(APP, now=NOW), OLD)
check("the quiet spell is ten minutes", A.ROOM_DEVICE_QUIET_S, 600)

A._sess_put(MIC, list(OLD), now=NOW - 60)
with A._LOCK:
    A._sess_save()
back = A._sess_load()
check("the times are kept across a restart, with the conversations", (back.get(MIC), abs(A._SESS_AT_LOADED.get(MIC, 0) - (NOW - 60)) < 1), (OLD, True))

src = open(os.path.join(HERE, "..", "proos", "assist.py"), encoding="utf-8").read()
check("every place a conversation is read for a turn goes through the one window (none reads the store directly)",
      (src.count("_SESSIONS.get(_k)") + src.count("_SESSIONS.get(key)"), src.count("_sess_window(_k)") + src.count("_sess_window(key)")), (0, 4))
check("every place a turn is kept stamps the time", (src.count("_SESSIONS[_k] = ") + src.count("_SESSIONS[key] = "), src.count("_sess_put(_k, ") + src.count("_sess_put(key, ")), (0, 3))
A._hist_append({"id": "mic_login"}, "panel-a0af0082", "How's the weather", "Today 31, tomorrow 31, Friday 24.")
check("what was said before is still in the record, to be looked up", "Friday 24" in str(A._hist_search("mic_login", "weather")), True)

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
