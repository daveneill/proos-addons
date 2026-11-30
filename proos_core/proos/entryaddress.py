"""WHERE AN INTEGRATION WAS TOLD TO FIND ITS DEVICE — register 1618 (30 Nov 2026).

Dave, 30 Nov 2026: "in all the integrations a lot even get setup with an IP address but if you go into the device settings
there is no where you can check it and update if required".

The platform keeps what each integration was set up with, and does not hand it out. Core reads the platform's own store.
That store also holds logins, tokens and keys, so this module gives back ONE thing per integration — its address — and
nothing else of it: from a URL only the host and port (never a login written into it, never its path or query, where
tokens live); a value that is not plainly an address is not given at all.
"""
import re
from urllib.parse import urlsplit

# the names integrations keep an address under, most telling first
KEYS = ("host", "ip_address", "ip", "hostname", "url", "base_url", "api_url", "server", "address", "endpoint")
_IP = re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")
_NAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9\-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9\-]*[A-Za-z0-9])?)+$")   # a name WITH a dot


def _host_ok(h):
    return bool(h) and len(h) <= 253 and bool(_IP.match(h) or _NAME.match(h))


def clean(v):
    """The address in a stored value, or None. Only an IP or a dotted name, with a port if it carries one."""
    if not isinstance(v, str):
        return None
    v = v.strip()
    if not v or len(v) > 300 or " " in v:
        return None
    if "://" in v:
        try:
            u = urlsplit(v)
            host, port = u.hostname, u.port
        except Exception:                                        # noqa: BLE001
            return None
        if not _host_ok(host or ""):
            return None
        return host + (":%d" % port if port else "")
    host, sep, port = v.partition(":")
    if sep and not (port.isdigit() and 0 < int(port) < 65536):
        return None                                              # a MAC, an IPv6, anything else with colons
    if not _host_ok(host):
        return None
    return host + (":" + port if sep else "")


def of_entry(entry):
    data = (entry or {}).get("data")
    if not isinstance(data, dict):
        return None
    for k in KEYS:
        a = clean(data.get(k))
        if a:
            return a
    return None


def report(store):
    """{entry_id: {"address": …, "domain": …}} for every integration that has an address. Nothing else is read out."""
    out = {}
    try:
        entries = ((store or {}).get("data") or {}).get("entries") or []
    except Exception:                                            # noqa: BLE001
        return out
    if not isinstance(entries, list):
        return out
    for e in entries:
        if not isinstance(e, dict) or not e.get("entry_id"):
            continue
        a = of_entry(e)
        if a:
            out[str(e["entry_id"])] = {"address": a, "domain": str(e.get("domain") or "")}
    return out
