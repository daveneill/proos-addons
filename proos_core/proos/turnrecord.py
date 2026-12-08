"""THE RECORD OF EVERY ASSIST TURN — so a wrong answer can be traced.

Register 1760 (8 Dec 2026) — stage 6 of the memory plan (1753).
Dave: "I need to build ProOS to know that ... everthing it can do and it being leliable and trustworthy to be able to
prove me wrong on anything is actual not a development bug".

When Assist is wrong the fault is in one of three places:
  1. ProOS handed it something false or stale (register 1755: a six-day-old exchange shown as "just now");
  2. a NOTE it was given is wrong;
  3. it had the truth in front of it and judged badly.
Telling them apart needs the turn whole: what was said, what Assist was GIVEN that turn, every tool it used with what it
asked and what came back, what it said, the road, the model, how long. That is what is kept here, one line a turn.

It is a record for the installer and for development — it holds everyone's words, as the conversation record always has.
A person's private notes are in it by subject and count only (register 1759); the caller sees to that.
Append-only; a file over MAX_BYTES drops its oldest half (the journal's own rule). Never read by the engine.
"""
from __future__ import annotations

import json
import os
import threading
import time

PATH = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "assist_turns.jsonl")
MAX_BYTES = 8 * 1024 * 1024
MAX_RESULT = 2000        # characters of one tool's answer
MAX_ASKED = 800          # characters of what was asked of one tool
MAX_GIVEN = 9000         # characters of what Assist was given
MAX_CALLS = 40
_LOCK = threading.Lock()
_CUT = "…[cut]"


def _cut(s, n) -> str:
    s = str(s if s is not None else "")
    return s if len(s) <= n else s[:n] + _CUT


def keep(who, session, said, reply, where="", how=None, turn=None, now=None) -> None:
    """One turn. Never raises — the record must never break the reply."""
    try:
        how, turn = how or {}, turn or {}
        row = {"ts": round(time.time() if now is None else now, 3), "who": str(who or "anon"),
               "session": str(session or "default"), "said": _cut(said, 4000), "reply": _cut(reply, 6000),
               "road": how.get("road") or "not recorded"}
        if where:
            row["where"] = str(where)
        for k in ("matched", "tools", "failed", "after_s", "provider"):
            if how.get(k) not in (None, "", []):
                row[k] = how[k]
        if turn.get("model") or how.get("model"):
            row["model"] = turn.get("model") or how.get("model")
        if turn.get("ms") is not None:
            row["ms"] = turn["ms"]
        if turn.get("given"):
            row["given"] = _cut(turn["given"], MAX_GIVEN)
        calls = []
        for c in (turn.get("calls") or [])[:MAX_CALLS]:
            if not isinstance(c, dict):
                continue
            asked = c.get("asked")
            if len(json.dumps(asked, default=str)) > MAX_ASKED:
                asked = _cut(json.dumps(asked, default=str), MAX_ASKED)
            calls.append({"tool": str(c.get("tool") or "tool"), "asked": asked, "result": _cut(c.get("result"), MAX_RESULT)})
        if calls:
            row["calls"] = calls
        with _LOCK:
            os.makedirs(os.path.dirname(PATH), exist_ok=True)
            with open(PATH, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, default=str) + "\n")
            if os.path.getsize(PATH) > MAX_BYTES:
                with open(PATH, encoding="utf-8") as fh:
                    lines = fh.readlines()
                tmp = PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.writelines(lines[len(lines) // 2:])
                os.replace(tmp, PATH)
    except Exception:
        pass


def view(limit=20, before=None, user="", q="") -> dict:
    """Newest first. `before` = the ts of the last one already read; `q` = a word anywhere in the turn."""
    rows = []
    try:
        with _LOCK:
            with open(PATH, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        continue
    except Exception:
        rows = []
    if user:
        rows = [r for r in rows if str(r.get("who")) == str(user)]
    if q:
        ql = str(q).lower()
        rows = [r for r in rows if ql in json.dumps(r, default=str).lower()]
    if before:
        try:
            rows = [r for r in rows if float(r.get("ts") or 0) < float(before)]
        except Exception:
            pass
    total = len(rows)
    lim = max(1, min(int(limit or 20), 100))
    page = rows[-lim:][::-1]
    return {"turns": page, "total": total, "more": total > len(page), "next_before": page[-1]["ts"] if page else None}


def forget_all() -> None:
    with _LOCK:
        try:
            os.remove(PATH)
        except Exception:
            pass
