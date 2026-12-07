"""A radio advert reads as the station, in the room's own line — run: python3 tests/a_radio_advert_reads_as_the_station_bench.py

Register 1742. Dave, 7 Dec 2026: "Asset Spot" shows as a raw title in Pro's On Now while radio plays; asked what to show
in an ad break: "just the station name thanks".
During a station's advert the speaker reports the ad server's tag as the song ("Asset Spot 29.98 2026-11-22T06:21:23.788Z").
Register 1446 (22 Nov) taught the DASHBOARD's reading of each speaker to show the station then. But the ROOM's line — Core's
room reading (sensor.proos_activity_<room>), which Pro's Home prints and the dashboard's room tile prints — still carried
the speaker's raw title. Now Core applies the same rule where it writes that reading: an advert's title becomes the
station (the channel, else the source's name), the artist and album go; a song is untouched.

DRIVEN: musicstat.decide_music with the Office speaker as read on Dave's box (Triple M 80s). Fails before 1742: the room's
title is the ad tag.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from proos import musicstat as M          # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want):
    global PASS
    if got == want:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL.append(name)
        print("FAIL  %s\n        wanted %r\n        got    %r" % (name, want, got))


NOW = 1_800_000_000.0
SON = "media_player.office_office"
REC = {"committed": True, "kind": "music", "area_id": "office", "name": "Office", "speakers": [SON]}
AD = "Asset Spot 29.8689 2026-11-22T06:22:23.428Z"


def room(attrs):
    return M.decide_music(REC, {SON: {"state": "playing", "last_changed": NOW - 60, "attributes": attrs}}, now=NOW)


d = room({"media_title": "Dreams", "media_artist": "Van Halen", "media_channel": "Triple M 80s"})
check("a song on the radio is untouched (title)", d.get("media_title"), "Dreams")
check("a song on the radio is untouched (artist)", d.get("media_artist"), "Van Halen")

d = room({"media_title": AD, "media_artist": AD, "media_album_name": "x", "media_channel": "Triple M 80s"})
check("AN ADVERT: the room's title is the station", d.get("media_title"), "Triple M 80s")
check("  …no artist", d.get("media_artist"), None)
check("  …no album", d.get("media_album_name"), None)
check("  …and the room still reads playing", d.get("state"), "playing")

d = room({"media_title": "Asset Spot", "media_channel": "Triple M 80s"})
check("the bare words 'Asset Spot' are an advert too", d.get("media_title"), "Triple M 80s")

d = room({"media_title": "Dreams", "media_artist": AD, "media_channel": "Triple M 80s"})
check("the tag in the artist alone is an advert", (d.get("media_title"), d.get("media_artist")), ("Triple M 80s", None))

d = room({"media_title": AD, "source": "Radio"})
check("no channel named: the source's name stands in", d.get("media_title"), "Radio")

d = room({"media_title": AD})
check("no channel and no source: no title at all — never the tag", d.get("media_title"), None)

d = room({"media_title": "Asset Management Today", "media_artist": "Some Podcast"})
check("a real title that merely starts 'Asset' is not an advert", d.get("media_title"), "Asset Management Today")

check("the rule is one function others can use", M.ad_tag(AD) and not M.ad_tag("Dreams") and not M.ad_tag(None), True)

CB = open(os.path.join(HERE, "..", "proos", "ctlbridge.py"), encoding="utf-8").read()
check("WIRING: a TV room's title goes through the same rule (ctlbridge._media_enrich)",
      "_music.ad_tag(title)" in CB or "musicstat.ad_tag(title)" in CB, True)

print("\n%d checks passed, %d failed" % (PASS, len(FAIL)))
sys.exit(1 if FAIL else 0)
