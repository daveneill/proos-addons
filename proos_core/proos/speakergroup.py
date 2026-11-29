"""A GROUP OF SPEAKERS' OWN VOLUME — register 1592 (stage 3 of 1588, 29 Nov 2026).

Dave, 15:47: "with the group volume isnt this handled by sonos not ProOS as we are mirroring what Sonos app does and using
their control". He is right. A Sonos group has its own volume control — the one the maker's app's Group slider moves — and
Core already speaks to the speaker (speakermusic.connect gives the group's leader). So the group's volume is READ from and
SET through that control. Core does not add the rooms up, and it does not move them one by one, for a make that has it.

A make with no group control of its own answers ok: False with the reason; the page then shows the rooms' own volumes and
moves them together itself (said on the page's side, 1592). Nothing here invents a number.

Every answer is the same shape:
  {"ok": True, "by": "speaker", "grouped": bool, "volume": 0-100, "muted": bool,
   "rooms": [{"name", "uid", "volume", "muted"} …]}          — the leader first, hidden members (subs, surrounds) left out
  {"ok": False, "reason": "…"}
"""

STEP_MAX = 5          # a press is a small step; anything larger is a slide and goes through set_volume


def _no(reason):
    return {"ok": False, "reason": str(reason)[:200]}


def _group(sp):
    g = getattr(sp, "group", None)
    if g is None or not hasattr(g, "set_relative_volume"):
        raise LookupError("this make of speaker has no group volume of its own")
    return g


def _rooms(g):
    lead = getattr(g, "coordinator", None)
    vis = [m for m in (getattr(g, "members", None) or []) if getattr(m, "is_visible", True)]
    vis.sort(key=lambda m: (0 if m is lead else 1, str(getattr(m, "player_name", ""))))
    return [{"name": str(getattr(m, "player_name", "") or ""), "uid": str(getattr(m, "uid", "") or ""),
             "volume": int(m.volume), "muted": bool(getattr(m, "mute", False))} for m in vis]


def read(sp):
    """The group's own volume and each room's, as the speaker says them."""
    try:
        g = _group(sp)
        rooms = _rooms(g)
        return {"ok": True, "by": "speaker", "grouped": len(rooms) > 1, "volume": int(g.volume),
                "muted": bool(g.mute), "rooms": rooms}
    except LookupError as e:
        return _no(e)
    except Exception as e:                                       # noqa: BLE001
        return _no("the speaker didn't answer (%s)" % (str(e) or type(e).__name__))


def step(sp, by):
    """One press of − or +: the speaker's own relative group volume, so every room moves together."""
    try:
        by = int(by)
    except (TypeError, ValueError):
        return _no("a step is a whole number")
    if by == 0 or abs(by) > STEP_MAX:
        return _no("a step is at most %d either way" % STEP_MAX)
    try:
        _group(sp).set_relative_volume(by)
    except LookupError as e:
        return _no(e)
    except Exception as e:                                       # noqa: BLE001
        return _no("the speaker didn't answer (%s)" % (str(e) or type(e).__name__))
    return read(sp)


def set_volume(sp, volume):
    """A slide: the group's volume set through the speaker's own group control."""
    try:
        v = int(volume)
    except (TypeError, ValueError):
        return _no("a volume is a number from 0 to 100")
    if v < 0 or v > 100:
        return _no("a volume is a number from 0 to 100")
    try:
        _group(sp).volume = v
    except LookupError as e:
        return _no(e)
    except Exception as e:                                       # noqa: BLE001
        return _no("the speaker didn't answer (%s)" % (str(e) or type(e).__name__))
    return read(sp)


def set_mute(sp, on):
    """The group's own mute."""
    try:
        _group(sp).mute = bool(on)
    except LookupError as e:
        return _no(e)
    except Exception as e:                                       # noqa: BLE001
        return _no("the speaker didn't answer (%s)" % (str(e) or type(e).__name__))
    return read(sp)
