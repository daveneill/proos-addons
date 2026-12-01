"""A CAMERA'S STILL, MADE TO FIT A TILE — register 1625 (1 Dec 2026).

Dave, 1 Dec 2026, signed in to Pro through ProOS Connect: "quite laggy main with loading say areas backgrounds and camera streams".

Read on his box that day: one camera's still from the platform is 939 KB (2688 x 1512), and the platform sends the same 939 KB
whatever width it is asked for; the moving picture Pro put in every camera tile ran at about 2 MB a second, each. A tile is a few
hundred points wide. Core fetches the platform's own still with its own platform connection and shrinks it with the tool the
detection pictures already use (register 696). Nothing is kept: a still is asked for again every few seconds.

Only a camera can be asked for, by its id; the id goes into the platform's address as it is, so it is held to an id's letters.
"""
import re

_CAMERA = re.compile(r"^camera\.[a-z0-9_]+$")
DEFAULT_W, MIN_W, MAX_W = 640, 320, 1920


def width(v):
    """The width to make the still, from what was asked: 320–1920, and 640 for nothing or nonsense."""
    try:
        return min(MAX_W, max(MIN_W, int(v)))
    except Exception:                                            # noqa: BLE001
        return DEFAULT_W


def still(get_bytes, shrink, entity, w):
    """(content type, bytes) — the camera's still, its long side brought down to about w.
    get_bytes(path) reads one of the platform's own views; shrink(jpeg, keep=, above=) makes a JPEG smaller (or is None).
    Raises ValueError when what was asked for is not a camera — before the platform is touched."""
    if not isinstance(entity, str) or not _CAMERA.match(entity):
        raise ValueError("not a camera")
    ctype, raw = get_bytes("/api/camera_proxy/" + entity)
    if shrink and raw and raw[:2] == b"\xff\xd8":
        try:
            small = shrink(raw, keep=w, above=w + 200)
            if small:
                return "image/jpeg", small
        except Exception:                                        # noqa: BLE001
            pass
    return ctype, raw
