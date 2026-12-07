"""A SHORTCUT PLAYS AFTER CORE HAS RESTARTED — register 1513 (Dave 27 Nov 17:52, his iPad's Office: a Spotify shortcut
answered "Couldn't play on Office — Spotify items of type 'unknown' cannot be played directly; browse into the item to
find a playable track or stream").
Run: python3 tests/a_shortcut_plays_after_a_restart_bench.py

CAUSE: a shortcut holds the item's id. What KIND of thing the id is (a playlist that opens, a track that plays) Core kept
only in memory, from the browse that showed it. After a restart (every update is one) the id arrives bare; play() took a
bare id for a single track and asked the library to play a playlist directly.
READ ON THE BOX FIRST (through Core, the Office Sonos, 27 Nov 17:5x, nothing played): three Spotify ids Core had never
been shown — a playlist, an album, an artist — asked bare: each OPENS (50 tracks · 10 tracks · the artist's shelves).
DRIVEN: the real play() with the session's memory EMPTY and the service stood in.
"""
import os
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("PROOS_DATA_DIR", tempfile.mkdtemp(prefix="proos_restart_"))

from proos import speakermusic as S  # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=True):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  " + name + "  wanted %r got %r" % (want, got))


class Item:
    def __init__(self, item_id, title, kind, item_type):
        self.item_id, self.title, self.kind, self.item_type = item_id, title, kind, item_type
        self.artist, self.album_art_uri, self.raw = "", "", {}

    @property
    def can_browse(self):
        return self.kind == "mediaCollection"


KIDS = {"spotify:playlist:P": [Item("spotify:track:%d" % n, "Song %d" % n, "mediaMetadata", "track") for n in range(3)],
        "spotify:playlist:EMPTY": []}
SINGLES = ("spotify:track:9", "station:1")
ASKED = []


class Br:
    def get_metadata(self, it, count=100):
        iid = it if isinstance(it, str) else it.item_id
        ASKED.append(iid)
        if iid not in KIDS:
            raise RuntimeError("the service does not know %s" % iid)
        return type("R", (), {"items": KIDS[iid]})()


def prepare(br, t):
    """As the library: a single thing prepares; a bare id that is a list is refused in the library's own words."""
    iid = t if isinstance(t, str) else t.item_id
    if isinstance(t, str) and iid not in SINGLES:
        raise RuntimeError("Spotify items of type 'unknown' cannot be played directly; browse into the item")
    if iid == "station:1":
        return ("x-sonosapi-stream:%s" % iid, "<m/>")
    return ("x-sonos-spotify:%s?sid=12" % iid, "<m/>")


SESSION = {"br": Br(), "items": {}, "lock": threading.Lock()}          # EMPTY: Core has just restarted
S._session = lambda sp, sid, acct=None, tz=None: SESSION
S.prepare = prepare
PLAYED, STREAMED = [], []
S._queue_play = lambda sp, s, tracks, prep, title, wait_s: (
    PLAYED.append([(t if isinstance(t, str) else t.item_id) for t in tracks]) or {"ok": True, "title": title, "first": prep(tracks[0])})
S._stream_play = lambda sp, first, title, wait_s: (STREAMED.append(first[0]) or {"ok": True})

r = S.play(object(), 12, "spotify:playlist:P")
check("1 · a playlist's bare id (memory empty) plays what is IN it — the fault Dave saw is gone",
      [r["ok"], PLAYED[-1]], [True, ["spotify:track:0", "spotify:track:1", "spotify:track:2"]])

r = S.play(object(), 12, "spotify:track:9")
check("2 · a single track's bare id still plays as itself, and is not opened first",
      [r["ok"], PLAYED[-1], r["first"][0], "spotify:track:9" in ASKED], [True, ["spotify:track:9"], "x-sonos-spotify:spotify:track:9?sid=12", False])

r = S.play(object(), 12, "station:1")
check("3 · a station's bare id still starts directly", [r["ok"], STREAMED], [True, ["x-sonosapi-stream:station:1"]])

for bad, why in (("spotify:playlist:EMPTY", "nothing in it"), ("spotify:playlist:GONE", "the service does not know it")):
    try:
        S.play(object(), 12, bad)
        got = None
    except S.SpeakerMusicError as e:
        got = str(e)
    check("4 · %s → said plainly, never the library's 'type unknown' words" % why,
          [bool(got), "unknown" in (got or "unknown"), "add it again" in (got or "")], [True, False, True])

SESSION["items"]["spotify:playlist:P"] = Item("spotify:playlist:P", "Mix", "mediaCollection", "playlist")
n = len(PLAYED)
r = S.play(object(), 12, "spotify:playlist:P")
check("5 · an item Core DOES remember plays as before", [r["ok"], r["title"], len(PLAYED) - n, PLAYED[-1][0]], [True, "Mix", 1, "spotify:track:0"])

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
