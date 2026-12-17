"""
ProOS Pro Assist GATEWAY (phase 1: text, read/control tools).

Natural-language home assistant per ProOS_ProAssist_Gateway_Spec.md. The brain
is a SUPPLIER — `provider` is a config key (claude | openai), one adapter each,
identical tool schema — never a marriage. Everything the model can do goes
through the TOOL REGISTRY below, which operates on IMMUTABLE ids (area_id,
entity_id) per the Identity Architecture Standard, with committed membership as
the world model: the model is told what each room ACTUALLY contains, not the
raw registry.

Hard rules enforced in code (not just prompt):
  * AV power NEVER via raw device calls — media_player turn_on/off/toggle is
    rejected with a pointer to room_activity, so the generated scripts keep
    owning the ordering that makes rooms work (sleep sources first, AVR last).
  * Service + domain whitelists on every control path.
  * Every chat turn runs as the AUTHENTICATED caller; config is tech/owner.

Config lives in /data/assist.json: {"provider","model","api_key"} — written by
Pro's Assist AI card, never echoed back out (status reports everything BUT the
key). Sessions are in-memory per (user, session) with a trimmed rolling window;
pinned long-term memory is phase 2.
"""
from __future__ import annotations
from .live_ha import all_states as _all_states  # register 173: one seam
import json
import datetime
import os
import re
import threading
import time
import urllib.request
import urllib.error
from . import direct as _direct
from .membership import area_of

_CFG_PATH = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "assist.json")
_LOCK = threading.Lock()
_TRACE_LOCK = threading.Lock()          # register 490: reads run side by side
_SESSIONS: dict = {}          # (user_id, session) -> [ {role, content}, ... ]
_MAX_TURNS = 24               # rolling window (user+assistant messages kept)

# ── A CONVERSATION SURVIVES A RESTART (12 Sep 2026, register 426) ──────────
# _SESSIONS lived only in memory, so every Core restart dropped every
# thread — and every ProOS build Dave uploads restarts Core. A homeowner
# mid-conversation lost it without a word. Dave, from the Assist review:
# "Persist conversations… Yes." The window is written to /data on every
# turn and read back once at import, keyed the same way. The rolling
# 24-message trim is unchanged; nothing here makes a session longer, it
# only stops it vanishing. Factory reset removes the file with the rest.
_SESS_PATH = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "assist_sessions.json")


def _sess_key_str(key) -> str:
    return "%s\x1f%s" % (key[0], key[1])


# ── A ROOM DEVICE'S CONVERSATION STARTS FRESH AFTER A QUIET SPELL (register 1755, 8 Dec 2026) ──
# Dave, 17:59: the Office microphone "wanted to correct the weather it told me ealier when I had not asked for the
# weather". Read on his box: that microphone had ONE conversation, running since 10 Nov — a wall panel or a microphone
# never starts a new one the way a person does in the app. So a 2 Dec weather exchange was put in front of the AI on the
# 8th as if just said, and it "corrected" a forecast that was right. The fault was ours: we handed it stale words as now.
# So every conversation carries the time it was last used, and a ROOM DEVICE's ("panel-<device>") that has been quiet
# for ten minutes is not put in front of the AI. Nothing is thrown away: every turn is in the record (register 427)
# and history_search reads it. A conversation with no time on it (kept from before this build) is treated as quiet —
# never guessed to be recent. A person's own conversation in the app is untouched.
ROOM_DEVICE_QUIET_S = 600
_SESS_AT: dict = {}           # (user_id, session) -> when it was last used
_SESS_AT_LOADED: dict = {}    # what the last read of the file held
_SESS_AT_KEY = "__last_used__"   # no key separator in it, so a build before this one reads past it


def _sess_window(skey, now=None) -> list:
    """The conversation to put in front of the AI for this turn. Called under _LOCK or not — it only reads."""
    hist = list(_SESSIONS.get(skey) or [])
    if hist and str(skey[1]).startswith("panel-"):
        at = _SESS_AT.get(skey)
        if not at or ((now if now is not None else time.time()) - at) > ROOM_DEVICE_QUIET_S:
            return []
    return hist


def _sess_put(skey, hist, now=None) -> None:
    """Keep the conversation and the time it was used."""
    _SESSIONS[skey] = hist
    _SESS_AT[skey] = now if now is not None else time.time()


def _sess_load() -> dict:
    try:
        with open(_SESS_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        if not isinstance(d, dict):
            return {}
        out = {}
        _SESS_AT_LOADED.clear()
        for k, v in (d.get(_SESS_AT_KEY) or {}).items() if isinstance(d.get(_SESS_AT_KEY), dict) else []:
            if "\x1f" in k and isinstance(v, (int, float)):
                _SESS_AT_LOADED[tuple(k.split("\x1f", 1))] = float(v)
        for k, v in d.items():
            if "\x1f" in k and isinstance(v, list):
                uid, sess = k.split("\x1f", 1)
                out[(uid, sess)] = v
        return out
    except Exception:
        return {}


def _sess_save() -> None:
    """Write every session, atomically. Called under _LOCK. Never raises —
    a failed save must never break the reply that just happened."""
    try:
        os.makedirs(os.path.dirname(_SESS_PATH), exist_ok=True)
        tmp = _SESS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            _d = {_sess_key_str(k): v for k, v in _SESSIONS.items()}
            _d[_SESS_AT_KEY] = {_sess_key_str(k): v for k, v in _SESS_AT.items() if k in _SESSIONS}
            json.dump(_d, fh)
        os.replace(tmp, _SESS_PATH)
    except Exception:
        pass


_SESSIONS.update(_sess_load())
_SESS_AT.update(_SESS_AT_LOADED)

# ── EVERY CONVERSATION IS KEPT, AND ASSIST CAN READ ITS OWN PAST ───────────
# (12 Sep 2026, register 427 — stage M1 of the memory plan.) Dave: "I use
# ChatGPT all the time for personal stuff and it can remember all things we
# have discussed before — Pro Assist needs to work the same." Until now the
# only bridge between one conversation and the next was memory_set — forty
# lines, saved only when the model thought to. The working window is 24
# messages and always was.
# So every turn — the person's words and the reply, dated, per login — is
# appended to /data/assist_history/<user>.jsonl, and history_search lets
# the model read it: "you asked about the pool lights on Tuesday and we set
# them to 40%." Tool blocks are NOT kept here: they live in the working
# window, and the journal already records which tools ran (assist_turn).
# Append-only like the journal; per login; never read by the engine; wiped
# by factory reset with the rest. The reply stored is the one the person
# read — after the white-label scrub — so the record can never say a word
# the glass did not.
# THE CAP: a file over 4 MB drops its oldest half, the journal's own rule.
# The plan said measure before capping; an unbounded file on a customer's
# box is the wrong thing to measure, so the cap is the journal's and the
# number is written here to be revisited once a month of a busy house has
# been read.
_HIST_DIR = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "assist_history")
_HIST_MAX_BYTES = 4_000_000


def _hist_path(user_id) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(user_id or "anon"))[:80]
    return os.path.join(_HIST_DIR, safe + ".jsonl")


def _turn_calls(full, text) -> list:
    """Every tool used THIS turn: [{tool, asked, result}] — what was asked of it and what came back, read from the turn's
    own messages, either supplier's shape. For the record of the turn (register 1760) and the quiet writer (1756)."""
    msgs = list(full or [])
    start = 0
    for i in range(len(msgs) - 1, -1, -1):
        m = msgs[i]
        if isinstance(m, dict) and m.get("role") == "user" and m.get("content") == text:
            start = i
            break
    names, asked, out = {}, {}, []
    for m in msgs[start:]:
        if not isinstance(m, dict):
            continue
        for tc in (m.get("tool_calls") or []):
            if isinstance(tc, dict):
                fn = tc.get("function") or {}
                names[tc.get("id")] = fn.get("name") or ""
                try:
                    asked[tc.get("id")] = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    asked[tc.get("id")] = fn.get("arguments")
        if m.get("role") == "tool":
            out.append({"tool": names.get(m.get("tool_call_id")) or "tool", "asked": asked.get(m.get("tool_call_id")),
                        "result": str(m.get("content") or "")})
        c = m.get("content")
        if isinstance(c, list):
            for blk in c:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "tool_use":
                    names[blk.get("id")] = blk.get("name") or ""
                    asked[blk.get("id")] = blk.get("input")
                elif blk.get("type") == "tool_result":
                    r = blk.get("content")
                    if isinstance(r, list):
                        r = "".join(x.get("text", "") for x in r if isinstance(x, dict))
                    out.append({"tool": names.get(blk.get("tool_use_id")) or "tool", "asked": asked.get(blk.get("tool_use_id")),
                                "result": str(r or "")})
    return out


def _turn_readings(full, text) -> list:
    """What the tools returned THIS turn: [{tool, result}] — for the quiet writer (register 1756), so a note marked
    "read on the box" has the reading behind it."""
    return [{"tool": c["tool"], "result": c["result"]} for c in _turn_calls(full, text)]


def _hist_append(user: dict, session: str, text: str, reply: str,
                 where: dict | None = None, how: dict | None = None, readings: list | None = None,
                 turn: dict | None = None) -> None:
    """One line per turn. Never raises — the record must never break the reply.

    HOW IT WAS UNDERSTOOD (stage 5 of the planned build, 16 Oct 2026 — Pro's
    Diagnostics › Heard, Josh's tuning loop). `how` is what the engine itself
    did with the words, recorded at the moment it did it: the road
    (instant / plan / ai), what it matched, and the tools that ran. Nothing is
    inferred afterwards from the reply text."""
    try:
        os.makedirs(_HIST_DIR, exist_ok=True)
        path = _hist_path((user or {}).get("id"))
        row = {"ts": round(time.time(), 3), "session": session or "default",
               "user": text, "assistant": reply}
        if where and where.get("area_name"):
            row["where"] = where.get("area_name")
        if how:
            row["how"] = how
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        # REGISTER 1760: and the turn WHOLE — what Assist was given, every tool with what was asked and what came back —
        # in the record a wrong answer is traced from. This one door, so no road is missing from it.
        try:
            from . import turnrecord as _tr
            _tr.keep((user or {}).get("id") or "anon", session, text, reply,
                     where=(where or {}).get("area_name") or "", how=how, turn=turn)
        except Exception:                                        # noqa: BLE001 — never breaks the reply
            pass
        # REGISTER 1756: every turn kept in the record is heard by the quiet writer — this one door, so no road can be
        # forgotten. A turn the AI service failed is not a conversation to keep anything from.
        if not (how or {}).get("failed"):
            try:
                from . import quietwriter as _qw
                _qw.heard(((user or {}).get("id") or "anon", session or "default"), text, reply,
                          where=(where or {}).get("area_name") or "", road=(how or {}).get("road") or "ai",
                          readings=readings)
            except Exception:                                    # noqa: BLE001 — never breaks the reply
                pass
        try:
            if os.path.getsize(path) > _HIST_MAX_BYTES:
                with open(path, encoding="utf-8") as fh:
                    lines = fh.readlines()
                keep = lines[len(lines) // 2:]
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.writelines(keep)
                os.replace(tmp, path)
        except Exception:
            pass
    except Exception:
        pass


def _hist_read(user_id) -> list:
    """Every kept turn for one login, oldest first. A bad line is skipped."""
    out = []
    try:
        with open(_hist_path(user_id), encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                    if isinstance(row, dict) and "user" in row:
                        out.append(row)
                except Exception:
                    continue
    except Exception:
        pass
    return out


# ── WHAT PRO ASSIST REMEMBERS, ON A PAGE (12 Sep 2026, register 428) ────────
# Stage M2 of the memory plan. Nobody should have to ASK the assistant what
# it knows about them. These two read and edit the same stores the tools
# use — the pinned facts (told / learned / declined) and the conversation
# record — so the page and the model can never disagree about what is
# remembered. A forget here is the same forget memory_set(forget=true)
# does, plus the record: a turn can be struck from the history by its time.
def memory_view(user_id, recent: int = 10) -> dict:
    rec = _mem_load().get(user_id or "anon") or {}
    rows = _hist_read(user_id)
    out_recent = []
    for row in rows[-max(0, int(recent or 10)):][::-1]:
        try:
            when = datetime.datetime.fromtimestamp(float(row["ts"])).strftime("%a %-d %b, %-I:%M %p")
        except Exception:
            when = "?"
        out_recent.append({"ts": row.get("ts"), "when": when,
                           "you": (row.get("user") or "")[:200],
                           "assistant": (row.get("assistant") or "")[:300],
                           **({"where": row["where"]} if row.get("where") else {})})
    return {"facts": list(rec.get("facts") or []),
            "learned": [l.get("text") for l in (rec.get("learned") or []) if l.get("text")],
            "declines": [d.get("text") for d in (rec.get("declines") or []) if d.get("text")],
            "recent": out_recent,
            "house_rules": [r.get("text") for r in house_rules() if r.get("text")],
            "turns": len(rows)}


def history_view(user_id, limit: int = 60, before=None, query: str = "") -> dict:
    """THE CONVERSATION ITSELF (register 464). memory_view serves a TASTE —
    ten turns, clipped to 200/300 characters — because it answers "what does
    it remember about me". This answers "what did we actually say", so the
    turns arrive whole and paged.

    Dave, 15 Sep 2026, after a Dashboard conversation gave far too much
    detail: there was no way to read it back. The file was always written
    (one line per turn, per login); nothing served it. Same door as
    memory_view, decided in register 428: your own always, somebody else's
    for the installer who is asked "why does it keep doing X".
    """
    rows = _hist_read(user_id)
    q = (query or "").strip().lower()
    if q:
        rows = [r for r in rows
                if q in (r.get("user") or "").lower()
                or q in (r.get("assistant") or "").lower()]
    if before:
        try:
            rows = [r for r in rows if float(r.get("ts") or 0) < float(before)]
        except Exception:
            pass
    total = len(rows)
    lim = max(1, min(int(limit or 60), 200))
    page = rows[-lim:][::-1]                      # newest first
    out = []
    for row in page:
        try:
            ts = float(row.get("ts") or 0)
            when = datetime.datetime.fromtimestamp(ts).strftime("%a %-d %b, %-I:%M %p")
            day = datetime.datetime.fromtimestamp(ts).strftime("%a %-d %b %Y")
        except Exception:
            ts, when, day = 0.0, "?", "?"
        out.append({"ts": ts, "when": when, "day": day,
                    "session": row.get("session") or "default",
                    "you": row.get("user") or "",
                    "assistant": row.get("assistant") or "",
                    **({"where": row["where"]} if row.get("where") else {}),
                    # 1266: a turn the AI service failed says what the service said, when it is read back
                    **({"failed": (row.get("how") or {}).get("failed"),
                        "failed_after_s": (row.get("how") or {}).get("after_s")}
                       if (row.get("how") or {}).get("failed") else {})})
    return {"turns": out, "total": total,
            "more": bool(out) and total > len(out),
            "next_before": (out[-1]["ts"] if out else None)}


def _how_of(runner, road: str, matched: str = "") -> dict:
    """The engine's own account of a turn: the road it took, what it matched,
    and the tools that actually ran (their names only — never arguments)."""
    tools = []
    try:
        for a in (getattr(runner, "actions", None) or []):
            t = (a or {}).get("tool") if isinstance(a, dict) else None
            if t and t not in tools:
                tools.append(t)
    except Exception:
        pass
    out = {"road": road}
    if matched:
        out["matched"] = str(matched)[:80]
    if tools:
        out["tools"] = tools[:8]
    return out


def heard_view(since: float = 0.0, limit: int = 200, names: dict | None = None) -> dict:
    """HEARD — every sentence said to Assist since `since`, from every login,
    newest first, each with how it was understood (stage 5, 16 Oct 2026).
    Josh's installers tune by reading what was heard; this is that list. A
    turn kept before `how` was recorded says so ("not recorded") rather than
    a road being guessed for it."""
    rows = []
    for lg in history_logins():
        uid = lg.get("id")
        for r in _hist_read(uid):
            try:
                ts = float(r.get("ts") or 0)
            except Exception:
                continue
            if ts < float(since or 0):
                continue
            rows.append({"ts": ts, "who": (names or {}).get(uid) or uid,
                         "said": r.get("user") or "", "reply": r.get("assistant") or "",
                         "where": r.get("where") or "", "how": r.get("how") or {"road": "not recorded"}})
    rows.sort(key=lambda x: x["ts"], reverse=True)
    lim = max(1, min(int(limit or 200), 500))
    for x in rows[:lim]:
        try:
            x["when"] = datetime.datetime.fromtimestamp(x["ts"]).strftime("%-I:%M %p")
        except Exception:
            x["when"] = "?"
    return {"heard": rows[:lim], "total": len(rows)}


def history_logins() -> list:
    """Which logins have a conversation kept on this box — id, how many turns,
    and when the last one was. The file name IS the login id (sanitised at
    write); a file that will not read is skipped rather than guessed at."""
    out = []
    try:
        names = sorted(os.listdir(_HIST_DIR))
    except Exception:
        return out
    for nm in names:
        if not nm.endswith(".jsonl"):
            continue
        uid = nm[:-6]
        rows = _hist_read(uid)
        if not rows:
            continue
        try:
            last = float(rows[-1].get("ts") or 0)
            when = datetime.datetime.fromtimestamp(last).strftime("%a %-d %b, %-I:%M %p")
        except Exception:
            last, when = 0.0, "?"
        out.append({"id": uid, "turns": len(rows), "last_ts": last, "last": when})
    out.sort(key=lambda r: r.get("last_ts") or 0, reverse=True)
    return out


def memory_decline(user_id, text: str) -> dict:
    """Record a suggestion this person waved off — the same store and shape
    memory_set(decline=true) writes, so the model's "a no sticks" rule and
    the card's Never (register 431) are one fact, not two."""
    uid = user_id or "anon"
    text = (text or "").strip()
    if not text:
        return {"error": "text required"}
    store = _mem_load()
    rec = store.setdefault(uid, {"facts": [], "learned": [], "declines": []})
    declines = rec.setdefault("declines", [])
    if all(text != d.get("text") for d in declines):
        declines.append({"text": text, "ts": round(time.time(), 1)})
        rec["declines"] = declines[-_MEM_MAX:]
        _mem_save(store)
    return {"ok": True, "declines": [d.get("text") for d in rec["declines"]]}


def memory_forget(user_id, fact: str = "", ts=None) -> dict:
    """Strike a pinned line (by its words, from every stream) or a recorded
    turn (by its time). Returns what the page should show next."""
    uid = user_id or "anon"
    if fact:
        low = fact.strip().lower()
        store = _mem_load()
        rec = store.setdefault(uid, {"facts": [], "learned": [], "declines": []})
        rec["facts"] = [f for f in (rec.get("facts") or []) if f.lower() != low]
        rec["learned"] = [l for l in (rec.get("learned") or []) if (l.get("text") or "").lower() != low]
        rec["declines"] = [d for d in (rec.get("declines") or []) if (d.get("text") or "").lower() != low]
        _mem_save(store)
        # a forgotten Never lets the offer come back on the card too (reg 431)
        try:
            from . import suggestions as _sg
            _sg.forget_text(fact)
        except Exception:
            pass
    if ts is not None:
        try:
            want = round(float(ts), 3)
            rows = [r for r in _hist_read(uid) if round(float(r.get("ts") or 0), 3) != want]
            path = _hist_path(uid)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps(r) + "\n")
            os.replace(tmp, path)
        except Exception:
            pass
    return memory_view(uid)


def _hist_search(user_id, query: str, days: int = 90, limit: int = 10) -> list:
    """Turns whose words match the query, newest first. Plain term matching,
    the knowledge store's own rule — the count is the ranking and the
    snippet is the conversation's own words, so the reader judges."""
    terms = [t for t in re.split(r"[^a-z0-9]+", (query or "").lower()) if len(t) > 2]
    since = time.time() - max(1, int(days or 90)) * 86400
    hits = []
    for row in _hist_read(user_id):
        try:
            if float(row.get("ts") or 0) < since:
                continue
        except Exception:
            continue
        blob = ("%s %s" % (row.get("user") or "", row.get("assistant") or "")).lower()
        score = sum(blob.count(t) for t in terms) if terms else 1
        if not score:
            continue
        hits.append((score, row))
    hits.sort(key=lambda h: (h[0], h[1].get("ts") or 0), reverse=True)
    out = []
    for score, row in hits[:max(1, int(limit or 10))]:
        try:
            when = datetime.datetime.fromtimestamp(float(row["ts"])).strftime("%a %-d %b %Y, %-I:%M %p")
        except Exception:
            when = "?"
        out.append({"when": when, "you": (row.get("user") or "")[:400],
                    "assistant": (row.get("assistant") or "")[:600],
                    **({"where": row["where"]} if row.get("where") else {})})
    return out


def _hist_search_home(query: str, days: int = 90, limit: int = 10) -> list:
    """Register 1763: the whole home's past conversations — every login's — each hit saying who said it."""
    scored = []
    terms = [t for t in re.split(r"[^a-z0-9]+", (query or "").lower()) if len(t) > 2]
    for lg in history_logins():
        uid = lg.get("id")
        who = _person_name(uid)
        for h in _hist_search(uid, query, days=days, limit=limit):
            blob = ("%s %s" % (h.get("you") or "", h.get("assistant") or "")).lower()
            scored.append((sum(blob.count(t) for t in terms) if terms else 1, dict(h, who=who)))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [h for _, h in scored[:max(1, int(limit or 10))]]


def _no_empty_thinking(m):
    """A stored message with an EMPTY thinking block in it, healed.

    Register 492. Register 487's streaming reader dropped thinking_delta, so
    every thinking block was stored with nothing in it — and the API refuses an
    empty one the moment that message is sent back ("each thinking block must
    contain thinking"). The reader is fixed at its source, but the sessions
    already written to disk still carry the empty blocks, and a session is kept
    across restarts (register 426). Without this, the fix would heal new
    conversations and leave every existing one refusing EVERY message until its
    window happened to roll past the damage — which is exactly the bricked
    session register 467 was written about, in a new costume.

    The empty block is dropped, not repaired: a thinking block's content and its
    signature are the model's, and Core does not invent either. Everything else
    in the message — the text, the tool call — is untouched, and a message is
    never emptied by this, because a turn always ends in text or a tool call.
    """
    c = m.get("content")
    if not isinstance(c, list):
        return m
    kept = [b for b in c
            if not (isinstance(b, dict) and b.get("type") == "thinking"
                    and not str(b.get("thinking") or "").strip())]
    if len(kept) == len(c):
        return m
    if not kept:
        return m                   # never empty a message; leave it as it was
    return dict(m, content=kept)


def _safe_trim(msgs, limit):
    """Trim a session's rolling window WITHOUT orphaning tool messages.

    A naive tail-slice can cut between an assistant's tool call and its tool
    responses. Both providers hard-reject that: OpenAI with "messages with role
    'tool' must be a response to a preceding message with 'tool_calls'", Claude
    with the tool_use/tool_result equivalent — and the session is then bricked,
    erroring on EVERY message until it happens to trim past the orphan. After
    slicing, drop leading messages until the head is a clean user turn.

    BOTH ENDS, AND THE MIDDLE (register 467). This guarded only the HEAD, on
    the reading that a tail-slice can only orphan the front. That was true of
    slicing and not true of the store: a turn could END on an assistant tool
    call whose results were never written (a round that ran into max_tokens
    part-way through one — fixed at its source in the same build), and the next
    question then went in straight after it. Dave's whole session was refused
    from that point on. So the rule is no longer "make the head clean", it is
    the rule itself: A CALL AND ITS RESULTS TRAVEL TOGETHER OR NEITHER STAYS.
    One pass, so an orphan cannot hide at whichever end this did not look at.
    """
    out = [_no_empty_thinking(m) for m in list(msgs)[-limit:] if isinstance(m, dict)]

    def _calls(m):
        """Does this message CALL tools — either provider's shape?"""
        if m.get("role") != "assistant":
            return False
        if m.get("tool_calls"):                           # OpenAI
            return True
        c = m.get("content")
        return isinstance(c, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_use" for b in c)

    def _answers(m):
        """Is this message the RESULTS of a call — either provider's shape?"""
        if m.get("role") == "tool":                       # OpenAI
            return True
        if m.get("role") == "user":
            c = m.get("content")
            return isinstance(c, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in c)
        return False

    # EVERY call, not just the first. A message can ask for three tools at once,
    # and a window that kept the message with two of the three answers behind it
    # is refused exactly like one with none — the provider names the id it is
    # missing. So the pairing is checked BY ID, not by "is something behind it".
    def _call_ids(m):
        ids = [c.get("id") for c in (m.get("tool_calls") or []) if c.get("id")]
        c = m.get("content")
        if isinstance(c, list):
            ids += [b.get("id") for b in c
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")]
        return ids

    def _result_ids(m):
        if m.get("role") == "tool":
            return [m["tool_call_id"]] if m.get("tool_call_id") else []
        c = m.get("content")
        if isinstance(c, list):
            return [b.get("tool_use_id") for b in c
                    if isinstance(b, dict) and b.get("type") == "tool_result"
                    and b.get("tool_use_id")]
        return []

    # Keep only exchanges that are WHOLE. A call is kept with the run of result
    # messages behind it — a RUN, because Claude answers a whole round in one
    # message while OpenAI writes one per call, and a rule that assumed either
    # shape would quietly throw away the other's. Everything else — a plain
    # question, a plain answer — is untouched.
    keep, i, n = [], 0, len(out)
    while i < n:
        m = out[i]
        if _calls(m):
            j = i + 1
            got = []
            while j < n and _answers(out[j]):
                got += _result_ids(out[j])
                j += 1
            want = _call_ids(m)
            if want and set(want) <= set(got):
                keep.extend(out[i:j])                     # call + ALL its results
            i = j                                         # else: both dropped
            continue
        if _answers(m):
            i += 1                                        # results, call lost
            continue
        keep.append(m)
        i += 1
    return keep


# A CONVERSATION BEGUN UNDER THE OTHER AI (register 1294, 11 Nov 2026). Read on Dave's box: all 12 overnight
# Health hand-offs at 3:16 am failed under Claude with "provider HTTP 400: messages: Unexpected role 'tool'" — the
# sessions held tool exchanges saved while Assist ran on ChatGPT, and _chat_claude passed them straight through.
# Claude's own exchanges (content blocks) pass untouched; the OTHER provider's tool exchanges become plain words —
# what was asked of which tool and what came back — so the conversation keeps its sense and Claude accepts it.
_FOREIGN_RESULT_MAX = 1500

# ROOM FOR A WHOLE ROUND (register 1300, 12 Nov 2026). Read on Dave's box (/assist/heard): two of the nine overnight
# Health hand-offs (3:55, 3:57 am) ended "I ran out of room part-way through that one" — a round writing a long fault
# report and then a tool call ran past 2,048 tokens, so the half-written call was rightly dropped (467) and the job
# stopped. The reply streams (487), so a higher cap costs no waiting; only the words actually written are paid for.
_CLAUDE_ROUND_TOKENS = 8192


def _as_claude_history(history):
    out = []

    def _add(role, text):
        if out and out[-1]["role"] == role and isinstance(out[-1]["content"], str):
            out[-1] = {"role": role, "content": out[-1]["content"] + "\n" + text}
        else:
            out.append({"role": role, "content": text})

    for m in history or []:
        if not isinstance(m, dict):
            continue
        role, content = m.get("role"), m.get("content")
        if role == "tool":
            text = content if isinstance(content, str) else json.dumps(content)
            _add("user", "[Earlier tool result: " + (text or "")[:_FOREIGN_RESULT_MAX] + "]")
        elif role == "assistant" and m.get("tool_calls"):
            said = content if isinstance(content, str) else ""
            used = ", ".join(((c.get("function") or {}).get("name") or "a tool") + "("
                             + ((c.get("function") or {}).get("arguments") or "") + ")"
                             for c in m.get("tool_calls") or [])
            _add("assistant", ((said + "\n") if said else "") + "[Earlier I used: " + used + "]")
        elif role in ("user", "assistant"):
            if isinstance(content, list):
                if out and out[-1]["role"] == role:          # two in a row: join, Claude wants turns to alternate
                    prev = out[-1]["content"]
                    prev = [{"type": "text", "text": prev}] if isinstance(prev, str) else list(prev)
                    out[-1] = {"role": role, "content": prev + content}
                else:
                    out.append({"role": role, "content": content})
            elif content:
                _add(role, str(content))
    return out


# ROOM TO FINISH A REAL JOB (19 Aug 2026, register 228). Eight was
# measured against the job Dave watched a Developer session do by hand:
# read the speaker · write the script · run it · read the devices back ·
# fix it · run it again · verify · attach it to a scene · confirm — NINE
# steps, and that is ONE room with everything going right. Eight could
# not finish it, so it stopped mid-repair and said only that it had hit
# a limit. Reads are the cheap half of that count and are exactly what
# this product asks for more of.
_MAX_TOOL_ROUNDS = 24
# A SPINE, NOT AN EDITORIAL CUT (register 491). Twenty-four rounds at up to 75
# seconds each is a theoretical half hour, and nothing stood between a turn and
# that. This is the outer wall: past it, no NEW round is started and the turn
# says where it got to, using the same honest run-record report the round limit
# uses.
#
# THREE MINUTES, AND THE NUMBER MATTERS. Register 466 is the reason: a real
# nine-step room job was being killed by a NINETY-SECOND client timeout, and
# Dave was told "it may still have completed" about work that had in fact
# finished. A budget tight enough to cut that job would repeat exactly that
# mistake from the other side. This is twice that, so it never touches a
# legitimate job -- it only stops a runaway.
#
# IT NEVER ABORTS WORK IN FLIGHT. A round that has started runs to its end; a
# tool that is acting on a house is not something to hang up on.
_TURN_BUDGET = 180
# A closing line no longer than this, after the home has already confirmed the
# act aloud, is the same news twice and is not spoken again (register 488).
_SAY_AGAIN = 120
_HTTP_TIMEOUT = 75

# THE DEFAULTS ARE CURRENT (12 Sep 2026, register 425). These were a year
# old — sonnet-4-5 and gpt-4o — and the 19 Aug design had already measured
# that the gap between Dave's own Developer session and Assist was the
# model line, not the tools. Read off each provider's own model page on
# 12 Sep 2026: the recommended default for agentic tool-use work is
# claude-opus-5 and gpt-6-astra. A blank Model field in Pro means THESE.
DEFAULT_MODELS = {"claude": "claude-opus-5", "openai": "gpt-6-astra"}
# REGISTER 1531: the small model for the one-line "is this a name or a description?" music reading (Dave 28 Nov "B").
# Only a supplier whose small model is known is listed; any other keeps the main model for it.
WORDS_MODELS = {"claude": "claude-haiku-5-5"}


# ── config ───────────────────────────────────────────────────────────────────

_PROVIDERS = ("claude", "openai")


def _with_active_key(cfg: dict) -> dict:
    """ONE KEY PER PROVIDER (13 Sep 2026, register 434). The file used to hold
    a single api_key beside the provider, so switching the Provider dropdown
    from ChatGPT to Claude sent the OpenAI key to Anthropic — Dave's Test came
    back "HTTP 401 authentication_error: API key is invalid" with a valid
    model. Keys now live under "keys": {provider: key}; api_key is DERIVED —
    the active provider's key, or empty — so every reader stays as it was
    and a switch can never reuse the other provider's key. A flat api_key
    left by an older build is read as the key of the provider it was saved
    beside, once, and written under "keys" on the next save."""
    if not isinstance(cfg, dict):
        return {}
    keys = cfg.get("keys")
    if not isinstance(keys, dict):
        keys = {}
    flat = (cfg.pop("api_key", "") or "").strip()
    prov = cfg.get("provider") or ""
    if flat and prov in _PROVIDERS and not keys.get(prov):
        keys[prov] = flat                      # migration: the old single key
    cfg["keys"] = {k: v for k, v in keys.items() if k in _PROVIDERS and v}
    cfg["api_key"] = cfg["keys"].get(prov, "") if prov in _PROVIDERS else ""
    return cfg


def _box_config() -> dict:
    """assist.json as the box holds it — what save_config writes back (never Connect's choice of AI)."""
    try:
        with open(_CFG_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        return _with_active_key(d) if isinstance(d, dict) else {}
    except Exception:
        return {}


def _via_connect(cfg: dict) -> dict:
    """REGISTER 1347 — PROOS'S KEYS LIVE ON PROOS CONNECT. When Connect holds the key for the AI the fleet runs on, that
    AI and model are this box's, and the active key is Connect's marker (connectkeys.wire sends the call to Connect with
    the box's credential). REGISTER 1348 (Dave 14 Nov 15:04: "no need to keep if everthing will be linked
    automatically"): there is no Developer switch any more and Pro has no key field; a key still on a box from before is
    used only until Connect holds that key, and is then removed from the box (retire_box_keys).
    cfg["via"] says which: "connect", "box" or ""."""
    try:
        from . import connectkeys as _ck
        pol = _ck.policy()
        prov, model = _ck.ai_choice(pol)
        supplier = {"claude": "anthropic", "openai": "openai"}.get(prov or "")
        if supplier and _ck.holds(supplier, pol):
            cfg.update(provider=prov, model=model or DEFAULT_MODELS[prov], api_key=_ck.CONNECT,
                       fast_model=(pol.get("fast_model") or "").strip(), via="connect")
            return cfg
    except Exception as e:                                       # noqa: BLE001
        print("  [assist] ProOS Connect's AI setting unreadable (%s) — the box's own key, if any" % e, flush=True)
    cfg["via"] = "box" if cfg.get("api_key") else ""
    return cfg


def retire_box_keys(ready: dict) -> list:
    """REGISTER 1348: once ProOS Connect says it holds a key, this box's own copy of it is removed — the box keeps none.
    ready = Connect's {"anthropic", "openai", "photos", …}: True for each key Connect holds. Returns what was removed (names,
    never a key). Nothing is removed for a key Connect does not hold yet."""
    try:
        with open(_CFG_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:                                            # noqa: BLE001
        return []
    if not isinstance(raw, dict):
        return []
    gone = []
    keys = raw.get("keys")
    if not isinstance(keys, dict):
        keys = {}
    for prov, supplier in (("claude", "anthropic"), ("openai", "openai")):
        if ready.get(supplier) and keys.get(prov):
            keys.pop(prov, None)
            gone.append(prov + " key")
    flat_prov = raw.get("provider") or ""
    if raw.get("api_key") and ready.get({"claude": "anthropic", "openai": "openai"}.get(flat_prov, "")):
        raw.pop("api_key", None)
        gone.append(flat_prov + " key")
    if ready.get("openai") and (raw.get("image_key") or "").strip():
        raw.pop("image_key", None)
        gone.append("picture key")
    if ready.get("photos") and (raw.get("photo_key") or "").strip():
        raw.pop("photo_key", None)
        gone.append("photo search key")
    raw.pop("ai_source", None)
    if not gone:
        return []
    raw["keys"] = keys
    # register 1349: two callers at once (the start-up check and a stale-policy refresh) both wrote "<path>.tmp" and one
    # rename found it gone (box log 15 Nov). Its own temporary name per write, so neither can take the other's.
    tmp = "%s.%d.%d.tmp" % (_CFG_PATH, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(raw, fh)
    os.replace(tmp, _CFG_PATH)
    return gone


def load_config() -> dict:
    return _via_connect(_box_config())


def save_config(body: dict) -> dict:
    cfg = _box_config()
    # fast_model (A5, optional): a cheaper model for short single-clause commands.
    # Blank = off, everything runs on the main model — the safe default.
    for k in ("provider", "model", "fast_model"):
        if k in body:
            cfg[k] = (body.get(k) or "").strip()
    # api_key: absent = keep existing; empty string = clear — for the provider
    # being saved (register 434). The other provider's key is untouched.
    if "api_key" in body and cfg.get("provider") in _PROVIDERS:
        keys = cfg.setdefault("keys", {})
        k = (body.get("api_key") or "").strip()
        if k:
            keys[cfg["provider"]] = k
        else:
            keys.pop(cfg["provider"], None)
    cfg.pop("api_key", None)                   # derived, never stored flat
    # image_key: optional OpenAI key for AI-generated scene photos. Absent =
    # keep; empty = clear. Lets Claude drive chat while OpenAI makes the images.
    if "image_key" in body:
        cfg["image_key"] = (body.get("image_key") or "").strip()
    # REGISTER 1281: the Pexels key for real photo search (areas, Home, scenes). Absent = keep; empty = clear.
    if "photo_key" in body:
        cfg["photo_key"] = (body.get("photo_key") or "").strip()
    # REGISTER 1153: Talk Live for the home — on unless the installer turns it off; a person can be left out.
    if "realtime_enabled" in body:
        cfg["realtime_enabled"] = bool(body.get("realtime_enabled"))
    if "health_auto" in body:                                     # register 1335
        cfg["health_auto"] = bool(body.get("health_auto"))
    if "realtime_off_for" in body:
        cfg["realtime_off_for"] = sorted({str(x) for x in (body.get("realtime_off_for") or []) if x})
    if cfg.get("provider") not in ("claude", "openai"):
        cfg["provider"] = cfg.get("provider") or ""
    os.makedirs(os.path.dirname(_CFG_PATH), exist_ok=True)
    tmp = _CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    os.replace(tmp, _CFG_PATH)
    return status(full=True)


def status(full: bool = False) -> dict:
    """What a caller may know about the assistant. Everyone may know whether
    it is ON. Which provider and model it runs on is the Developer's and the
    Tech's business — Dave, 12 Sep 2026 (register 425): an installer does
    not need to see the model or what Assist is using at all. So the
    provider, the model and the keys are returned only when the server
    says the caller holds the settings door (tech / owner)."""
    cfg = load_config()
    out = {"enabled": bool(cfg.get("provider") and cfg.get("api_key"))}
    if full:
        out.update({
            "provider": cfg.get("provider") or "",
            "model": cfg.get("model") or DEFAULT_MODELS.get(cfg.get("provider") or "", ""),
            "has_key": bool(cfg.get("api_key")),
            # register 1347: where the AI's key is — "connect" (ProOS Connect holds it), "box" (this box's own), "" none
            "via": cfg.get("via") or "",
            "box_keys": bool(cfg.get("keys")) or bool((cfg.get("image_key") or "").strip()),
            # which providers hold a key, so the form can say "no key saved
            # for Claude yet" before anyone presses Test (register 434)
            "keys_saved": {p: bool((cfg.get("keys") or {}).get(p)) for p in _PROVIDERS},
            "has_image_key": bool(_image_key(cfg)),
            "has_photo_key": bool((cfg.get("photo_key") or "").strip()),   # 1281
            "realtime_enabled": cfg.get("realtime_enabled", True) is not False,
            "realtime_off_for": list(cfg.get("realtime_off_for") or []),
            "health_auto": health_auto(cfg)})                            # register 1335
    return out


def health_auto(cfg: dict = None) -> bool:
    """REGISTER 1335 (Dave 13 Nov 18:1x, "Pause it while we gauge"): whether Health hands problems to Assist BY ITSELF.
    On unless switched off in Pro. Off stops only the automatic hand-overs (the watcher's, Health's problems, repeating
    platform warnings); every problem stays on Health with its Fix button, and Fix still hands it over."""
    return (cfg if isinstance(cfg, dict) else load_config()).get("health_auto", True) is not False


def _photo_key(cfg: dict = None) -> str:
    """REGISTER 1281: the box's Pexels key for photo search. Never sent to a page."""
    try:                                              # register 1348: Connect's one Unsplash key, when it holds it
        from . import connectkeys as _ck
        if _ck.holds("photos"):
            return _ck.CONNECT
    except Exception:                                            # noqa: BLE001
        pass
    return ((cfg or load_config()).get("photo_key") or "").strip()


def _image_key(cfg: dict) -> str:
    """OpenAI key for AI scene images: the dedicated image_key, else the
    SAVED OpenAI key — whichever provider is chatting (register 435). Before
    this the fallback only fired while the chat provider was OpenAI, so a
    site that switched chat to Claude without ever filling the image field
    lost its scene photos while a good OpenAI key sat saved on the box — the
    same shape of trap as register 434. An OpenAI key entered anywhere
    serves images."""
    cfg = cfg or load_config()
    try:                                              # register 1347: Connect first, when it holds the OpenAI key
        from . import connectkeys as _ck
        if _ck.holds("openai"):
            return _ck.CONNECT
    except Exception:                                            # noqa: BLE001
        pass
    ik = (cfg.get("image_key") or "").strip()
    if ik:
        return ik
    return ((cfg.get("keys") or {}).get("openai") or "").strip()


def resolve_scene_photo(name: str, mood: str, slug: str):
    """Decide a scene's photo: AI-generate a bespoke image when an OpenAI image
    key is set (saved to /www, persistent), else a curated matched image. Logs
    exactly which path ran so a fallback is never a silent mystery. Returns
    (url_or_path, source) where source is generated|curated|curated_no_key."""
    from . import scenephotos
    ik = _image_key(None)
    if ik:
        png, err = scenephotos.generate(scenephotos.build_prompt(name, mood), ik)
        if png:
            p = scenephotos.save_generated(slug, png)
            if p:
                print("  [assist] scene photo generated for '%s'" % name, flush=True)
                return p, "generated"
        print("  [assist] scene image generation failed (%s) — using curated" % err, flush=True)
        return scenephotos.match(mood or name), "curated_gen_failed"
    print("  [assist] no scene image key — using curated photo", flush=True)
    return scenephotos.match(mood or name), "curated_no_key"


def clear_data() -> None:
    """Factory-reset hook: forget provider config, pinned memory, and sessions."""
    for p in (_CFG_PATH, _MEM_PATH, _SESS_PATH):
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
    with _LOCK:
        _SESSIONS.clear()
        _SESS_AT.clear()
    try:
        from . import quietwriter as _qw
        _qw.forget_all()                                         # register 1756: the notes go with the rest
        from . import turnrecord as _tr
        _tr.forget_all()                                         # register 1760: and the record of the turns
    except Exception:                                            # noqa: BLE001
        pass
    try:
        import shutil
        shutil.rmtree(_HIST_DIR, ignore_errors=True)
    except Exception:
        pass


# ── tool registry ────────────────────────────────────────────────────────────
# One schema, served to BOTH providers. Small, well-described, immutable ids.

_MEDIA_POWER = {"turn_on", "turn_off", "toggle"}
_DEVICE_ACTIONS = {
    "turn_on", "turn_off", "toggle",
    "media_play", "media_pause", "media_stop",
    "media_next_track", "media_previous_track",
    "volume_set", "volume_up", "volume_down", "volume_mute",
    "select_source",
    "open_cover", "close_cover", "stop_cover", "set_cover_position",
    "set_temperature", "set_hvac_mode", "set_fan_mode",
    "set_percentage",
}


def _rb_all(reads):
    """The one word for a set of read-backs: True only when every target
    confirmed; False when any was read and did not; None when nothing could
    be read (unverified)."""
    if not reads:
        return None
    vals = [r.get("confirmed") for r in reads]
    if all(v is True for v in vals):
        return True
    if any(v is False for v in vals):
        return False
    return None


def _device_want(action, payload, before):
    """What to read back for a device_control action (register 446)."""
    from . import readback as _rb
    battr = (before or {}).get("attributes") or {}
    if action == "turn_on":
        return _rb.state_is("on", "playing", "paused", "idle", "open", "heat", "cool", "auto", "heat_cool", "fan_only", "dry")
    if action == "turn_off":
        return _rb.state_is("off", "standby", "closed")
    if action == "toggle":
        was = str((before or {}).get("state") or "").lower()
        return (_rb.state_is("off", "standby") if was in ("on", "playing", "paused", "idle")
                else _rb.state_is("on", "playing", "paused", "idle") if was in ("off", "standby")
                else (lambda row: None))
    if action == "media_play":
        return _rb.state_is("playing")
    if action == "media_pause":
        return _rb.state_is("paused")
    if action == "media_stop":
        return _rb.state_is("idle", "off", "standby")
    if action in ("media_next_track", "media_previous_track"):
        return _rb.attr_changed("media_content_id", battr.get("media_content_id"))
    if action == "volume_set" and "volume_level" in payload:
        return _rb.attr_near("volume_level", payload["volume_level"])
    if action == "volume_up":
        return _rb.attr_moved("volume_level", battr.get("volume_level"), +1)
    if action == "volume_down":
        return _rb.attr_moved("volume_level", battr.get("volume_level"), -1)
    if action == "volume_mute" and "is_volume_muted" in payload:
        return _rb.attr_is("is_volume_muted", bool(payload["is_volume_muted"]))
    if action == "select_source" and "source" in payload:
        return _rb.attr_text_is("source", payload["source"])
    if action == "open_cover":
        return _rb.state_is("open")
    if action == "close_cover":
        return _rb.state_is("closed")
    if action == "set_cover_position" and "position" in payload:
        return _rb.attr_near("current_position", payload["position"], tol=2)
    if action == "set_temperature" and "temperature" in payload:
        return _rb.attr_near("temperature", payload["temperature"], tol=0.05)
    if action == "set_hvac_mode" and "hvac_mode" in payload:
        return _rb.state_is(str(payload["hvac_mode"]))
    if action == "set_fan_mode" and "fan_mode" in payload:
        return _rb.attr_text_is("fan_mode", payload["fan_mode"])
    if action == "set_percentage" and "percentage" in payload:
        return _rb.attr_near("percentage", payload["percentage"], tol=1)
    return lambda row: None
_AREA_DOMAINS = {
    "light": {"turn_on", "turn_off", "toggle"},
    "switch": {"turn_on", "turn_off"},
    "fan": {"turn_on", "turn_off"},
    "cover": {"open_cover", "close_cover", "stop_cover"},
    "media_player": {"media_pause", "media_stop"},   # transport only; power is per-room choreography
}

TOOLS = [
    {"name": "rooms_overview",
     "description": "The home's rooms as commissioned: committed members with their roles and "
                    "live states, plus each room's available one-touch activities. Use this FIRST "
                    "to ground yourself — it is the source of truth for what exists and its ids.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "room_activity",
     "description": "Run a room's one-touch activity by its script entity_id (from rooms_overview), "
                    "e.g. watch a source, TV off. This is the ONLY correct way to power AV — the "
                    "scripts own the device ordering that makes it reliable. Judge success by the "
                    "room's verdict sensor (rooms_overview: verdict_sensor), NEVER by raw device "
                    "state: a room whose off_state is 'art' rests its display on artwork — Art "
                    "Mode showing after TV off IS off, not a failure. Report it simply as off "
                    "('Family Room is off'); the rest state is configured, so don't mention it.",
     "input_schema": {"type": "object", "properties": {
         "script_entity_id": {"type": "string", "description": "script.proos_* entity id"}},
         "required": ["script_entity_id"]}},
    {"name": "room_off",
     "description": "Turn a WHOLE room off, deterministically: runs the room's TV-off activity "
                    "(honouring its off_state — an 'art' room rests on artwork and that IS off), "
                    "stops its speakers, and switches off the room's lights, switches and fans — "
                    "skipping every device on the installer's power-protect list (those stay "
                    "powered, e.g. equipment plugs, but remain individually controllable). Use "
                    "for 'turn the bedroom off'. For just the TV, use room_activity.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"}}, "required": ["area_id"]}},
    # REGISTER 1338 (Dave 14 Nov 07:02 "Yes"): Assist fits each room's activities to the room and proves them.
    {"name": "room_activities",
     "description": "A room's ProOS activities with who built each (the generator or Assist) and whether its present "
                    "steps are TESTED (an activity edited after its test reads untested). Read this, then each "
                    "activity's steps (the platform's script tool) and the room's real devices — the TV's own features "
                    "(e.g. a Frame's Art Mode switch), the receiver or speaker, the inputs each source is on — before "
                    "changing anything.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"}}, "required": ["area_id"]}},
    {"name": "activity_rewrite",
     "description": "Fit an EXISTING room activity to the room: replaces its steps, keeping the same script, name and "
                    "ProOS markers so Pro, the dashboard and voice keep using it; marks it built by Assist (the "
                    "generator then never writes over it). NEVER make a new script or automation for an activity — "
                    "rewrite the room's own. Steps are plain platform script steps, written from what you READ on the "
                    "devices (never a guessed input). why: one line the installer will read, e.g. 'the Frame rests in "
                    "Art Mode — Display On now takes it out of Art Mode first'. Then test it with activity_test.",
     "input_schema": {"type": "object", "properties": {
         "script_entity_id": {"type": "string", "description": "script.proos_* — the activity to rewrite"},
         "sequence": {"type": "array", "items": {"type": "object"}, "description": "the full new list of steps"},
         "why": {"type": "string"}},
         "required": ["script_entity_id", "sequence", "why"]}},
    {"name": "activity_test",
     "description": "Prove a Watch activity or TV Off on the real room: rests the room with its own TV Off, runs the "
                    "activity, and reads back what it should have done (TV out of Art Mode and on, the input, the sound "
                    "route, the source awake). Marks it TESTED only when every reading is seen; a failed test says which "
                    "reading was wrong — fix the steps with activity_rewrite and test again. This TURNS THE ROOM'S TV "
                    "AND SOUND ON AND OFF: ask first, naming the room and the activity, and call with consented=true "
                    "only after a clear yes.",
     "input_schema": {"type": "object", "properties": {
         "script_entity_id": {"type": "string"},
         "consented": {"type": "boolean", "description": "the person said yes to testing exactly this, now"}},
         "required": ["script_entity_id", "consented"]}},
    {"name": "room_on",
     "description": "Turn a room's lights, switches and fans ON, skipping the installer's "
                    "power-protect list. AV is NOT started — starting a room means choosing an "
                    "activity, so use room_activity for that.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"}}, "required": ["area_id"]}},
    {"name": "device_control",
     "description": "Control ONE device by entity_id with a whitelisted action. Media player POWER "
                    "is rejected here by design — use room_activity. data carries service fields "
                    "(brightness_pct, volume_level 0-1, temperature, source, position...). Lights "
                    "RAMP natively: 'slowly' / 'over N seconds' = ONE turn_on with data "
                    "{brightness_pct, transition: N} — never step brightness manually and never "
                    "claim ramping is unsupported.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string"},
         "action": {"type": "string", "description": "one of: " + ", ".join(sorted(_DEVICE_ACTIONS))},
         "data": {"type": "object", "description": "optional service data"}},
         "required": ["entity_id", "action"]}},
    {"name": "area_control",
     "description": "Control a whole room at once, live-resolved from the registry: lights / "
                    "switches / fans on-off, covers open-close, pause media. Use for 'turn off the "
                    "office lights' style requests. data passes through — e.g. lights ramp with "
                    "{brightness_pct: 100, transition: 10} (one call, never manual steps). "
                    "Domains: " + ", ".join(sorted(_AREA_DOMAINS)),
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "domain": {"type": "string"},
         "action": {"type": "string"},
         "data": {"type": "object"}},
         "required": ["area_id", "domain", "action"]}},
    {"name": "health_incidents",
     "description": "The OPEN incidents on the Health page, exactly as the "
                    "installer sees them — title, cause, fix wording, room, "
                    "severity. Read this FIRST whenever anyone mentions a "
                    "problem, warning, alarm, or asks 'any issues?' / 'what "
                    "needs attention?': the system has usually already named "
                    "the issue AND its fix, so relay that plainly instead of "
                    "re-diagnosing from scratch. Empty list = nothing open.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "device_powerlog",
     "description": "Every time a TV/media player turned ON or OFF recently, "
                    "each with the cause the platform RECORDED for it: by = "
                    "'person' (who = their name, through the app/Pro/dashboard), "
                    "'app' (an app on the box — the Supervisor account, which "
                    "ProOS Core and other apps share; never say which), "
                    "'automation'/'script' (who = its name), 'integration' "
                    "(HomeKit, Google …), 'device' (no cause: the device "
                    "changed by itself — its own remote, a timer, its app, CEC "
                    "— all legitimate), or 'unknown' (no record). how = the "
                    "action (script.turn_on = an activity or script). THE "
                    "tool for 'is this TV turning itself on?': read the "
                    "pattern; state it plainly; judge nothing; advise "
                    "disabling nothing.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string"},
         "hours": {"type": "number",
                   "description": "look-back window, default 48, max 240"}},
         "required": ["entity_id"]}},
    {"name": "get_states",
     "description": "Read the live state + key attributes of up to 40 entities by id.",
     "input_schema": {"type": "object", "properties": {
         "entity_ids": {"type": "array", "items": {"type": "string"}}},
         "required": ["entity_ids"]}},
    {"name": "room_status",
     "description": "The room's live AV situation RIGHT NOW — read this BEFORE you "
                    "answer any question about what's playing or how loud it is, and "
                    "before any volume/mute command, so you CONFIRM instead of assume. "
                    "Returns the room's activity verdict, whether the context is video "
                    "(watching) or audio (music playing), the ACTIVE volume endpoint — "
                    "the speaker actually playing, or the TV-audio owner when watching — "
                    "and each endpoint's REAL volume (a percent, like '40%') and muted flag. This is "
                    "how you know, not guess: never tell anyone a room is 'already muted', "
                    "or say you 'turned it up', without having read this first. Empty "
                    "endpoints = the room has no volume endpoint committed; say so plainly. "
                    "Accepts an area_id or a room name.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"}}, "required": ["area_id"]}},
    {"name": "room_volume",
     "description": "Change the volume of a ROOM — you name the room, the endpoint model "
                    "picks the target: the speaker actually playing (music), or the TV-audio "
                    "owner when watching. This is the RIGHT tool for 'turn it up', 'louder in "
                    "the office', 'mute', 'set the volume to 40%' — it follows what's playing, "
                    "so it never moves the wrong device. action: up | down | mute | unmute | "
                    "set. For set, give level as a percent, 0-100 (40 means 40%). mute/unmute SET "
                    "the state deterministically — read room_status first if you need to REPORT "
                    "the mute state, but to mute you just mute. If the room has no volume "
                    "endpoint you get a message saying so — relay it, don't spray devices.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "action": {"type": "string", "description": "up | down | mute | unmute | set"},
         "level": {"type": "number", "description": "for set: a percent, 0-100 (40 means 40%)"}},
         "required": ["area_id", "action"]}},
    {"name": "room_media",
     "description": "Transport control for the ROOM's active player — pause / play / next / "
                    "previous the speaker (or TV-audio owner) that's currently playing, resolved "
                    "from the room's verdict. Use for 'pause the music in here', 'skip this "
                    "track', 'resume'. Best for music; for AV power and sources use room_activity.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "action": {"type": "string", "description": "play | pause | next | previous | stop"}},
         "required": ["area_id", "action"]}},
    {"name": "room_group",
     "description": "GROUP ROOMS SO THEY PLAY AS ONE, or release them — the same music, in step, "
                    "across several rooms. Use this for 'play it everywhere', 'put the kitchen "
                    "with the office', 'group them', 'ungroup the bedroom', and whenever someone "
                    "asks for music in more than one room: starting the same thing separately in "
                    "each room is NOT the same answer, it drifts out of time. "
                    "host is the room whose player leads (the one already playing, if any); rooms "
                    "are the rooms joining it or leaving it. action: join | unjoin | status. "
                    "status answers 'is it grouped' for a room and needs only host. Works for the "
                    "home's native speakers and for the music engine's players alike, because it "
                    "is the platform's own grouping — the same one the homeowner app's group "
                    "sheet uses.",
     "input_schema": {"type": "object", "properties": {
         "host": {"type": "string", "description": "area_id or room name — the room that leads"},
         "rooms": {"type": "array", "items": {"type": "string"},
                   "description": "area_ids or room names joining or leaving"},
         "action": {"type": "string", "description": "join | unjoin | status (default join)"}},
         "required": ["host"]}},
    {"name": "usage_history",
     "description": "The room's learned USAGE patterns — what it's typically used for, at what "
                    "time of day, on weekdays vs weekends, and how often it's started externally "
                    "(a native remote) — derived from the home's OWN recorded history. This is "
                    "SOFT evidence: use it to reason ('they usually watch Apple TV on weekday "
                    "evenings'), to personalise a suggestion, and to make a CONFIRM question "
                    "smarter — e.g. a TV just came on externally and it's their usual Apple TV "
                    "hour, so ask 'looks like your Apple TV — want the room set up?'. It is NEVER "
                    "proof of what the room is doing right now (call room_status for that) and "
                    "NEVER a reason to act on its own — a habit is a hint, the person's yes is the "
                    "gate. Accepts an area_id or a room name.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"}}, "required": ["area_id"]}},
    {"name": "room_read",
     "description": "STACK the evidence about a room that changed on its own — call this when a "
                    "room comes on and no ProOS activity fired (a native remote, a CEC wake), or "
                    "when someone asks 'what's going on in here'. It gathers three things for you "
                    "to reason over: the LIVE state (and whether it was started externally), any "
                    "recent external-start events, and what the room is USUALLY doing at THIS time "
                    "(its habit). When the external change lines up with the habit — the TV just "
                    "came on and it's their usual Apple TV hour — you may say what it looks like "
                    "and offer the setup as a CONFIRM question ('looks like your usual Apple TV — "
                    "want the room set the way you like it?'). The habit is what makes the guess "
                    "good, never what makes it certain: never state it as fact, never act without "
                    "the yes, and if the evidence is thin just report the plain device fact. "
                    "Read-only. Accepts an area_id or room name.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"}}, "required": ["area_id"]}},
    {"name": "app_launch",
     "description": "Open a streaming app (Netflix, Disney+, YouTube…) in a room. Call with area_id + app — it does the "
                    "whole job: the room's App Shortcut if there is one, otherwise it opens the app anyway on the device "
                    "the room is watching or the only one that has it (register 1339) — the room's Watch activity first "
                    "(TV on, out of Art Mode, input, sound), then the app. If several devices have it you get {ask: true, "
                    "say, devices} — say `say` and call again with the device they name. Say what it returns in `say`. "
                    "NEVER offer to save it unprompted; only if the person asks, call app_shortcut_create. Judge the "
                    "outcome by `taken`/`confirmed` and the room's verdict sensor (rooms_overview: verdict_sensor), never by "
                    "a streamer's raw state — 'idle' is not evidence of failure.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "app": {"type": "string", "description": "app name, e.g. 'Netflix'"},
         "device": {"type": "string", "description": "entity_id of the device, when the person named one"}},
         "required": ["area_id", "app"]}},
    {"name": "app_shortcut_create",
     "description": "Save an app as a favourite (an App Shortcut) in a room — ONLY when the person asks ('save that as a "
                    "favourite', 'keep Netflix on the Apple TV'). An app just opened in this conversation is saved as it "
                    "ran; otherwise Core tests it on the device first and saves it only if the device took it. Say the "
                    "returned `say` — it tells them where it now appears.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "app": {"type": "string"},
         "device": {"type": "string", "description": "entity_id of the device (omit to save the app just opened)"}},
         "required": []}},
    # 970oo: "find me something to watch" — what a room can play, starting a show, learning what works (watchplay.py)
    {"name": "watch_options",
     "description": "What a room can PLAY before you suggest anything to watch: each app set up in the room, the "
                    "device it runs on, and how far it goes — 'direct' (straight to the show, playing), 'app' (opens the "
                    "app, they pick the show) or 'untested' (it will try straight to the show, then you ask whether it "
                    "played). Only suggest titles on services the room can play, and say how far it will go. Give `app` "
                    "to ask about one service: if it isn't set up you get the devices that say they have it (offer to "
                    "set it up with app_shortcut_create).",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "app": {"type": "string", "description": "optional: one service, e.g. 'Netflix'"}},
         "required": ["area_id"]}},
    {"name": "watch_play",
     "description": "Start what they chose, in the room they are in, after they said yes. Give the title's own web page "
                    "for that service (find it with web_search — for Netflix the netflix.com/title/<number> page) as "
                    "`link`; without one the app just opens. Say `say`. When `ask_after` is true, ask them in a few "
                    "words whether it started playing, then call watch_result with their answer.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "app": {"type": "string", "description": "the service, e.g. 'Netflix'"},
         "title": {"type": "string", "description": "the show or film, for what you say"},
         "link": {"type": "string", "description": "the title's web page on that service"},
         "device": {"type": "string", "description": "entity_id, when the room has the app on more than one device"}},
         "required": ["area_id", "app"]}},
    {"name": "watch_result",
     "description": "Record what the person told you after watch_play asked: did it start playing on its own? This is how "
                    "the home learns which devices go straight to a show. Only call it with THEIR answer.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "app": {"type": "string"},
         "device": {"type": "string", "description": "the device watch_play used"},
         "played": {"type": "boolean"}},
         "required": ["app", "device", "played"]}},
    {"name": "area_entities",
     "description": "List the REAL entities assigned to a room, with their current state — use this "
                    "before building a scene so you use actual light/cover/climate ids and never "
                    "invent one. Accepts an area_id or a room name; domains defaults to "
                    "light/cover/climate/fan/switch.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "domains": {"type": "array", "items": {"type": "string"}}},
         "required": ["area_id"]}},
    {"name": "verify",
     "description": "AFTER acting, verify reality: each check compares an entity's live state to "
                    "what you expect. Report failures honestly to the user — never claim success "
                    "on a command echo. But a failed check is ONE WITNESS, not a verdict: a "
                    "media_player's driver may be UNABLE to see what you asked about (app playback "
                    "especially — some sit at 'idle' while the screen plays). Before reporting an "
                    "AV failure, read the room's verdict sensor; if it says the activity is "
                    "running, believe it — or ask the user what they SEE, which outranks every "
                    "sensor.",
     "input_schema": {"type": "object", "properties": {
         "checks": {"type": "array", "items": {"type": "object", "properties": {
             "entity_id": {"type": "string"},
             "expect_state": {"type": "string"},
             "expect_attr": {"type": "object", "description": "attribute:value pairs"}},
             "required": ["entity_id"]}}},
         "required": ["checks"]}},
    {"name": "music_search",
     "description": "Search the home's music library + streaming services for artists, albums, "
                    "tracks or playlists. Returns items with a `uri` you pass to music_play or "
                    "music_playlist_create. kinds is optional (artist/album/track/playlist).",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string"},
         "kinds": {"type": "array", "items": {"type": "string"},
                   "description": "optional: artist, album, track, playlist, radio"},
         "limit": {"type": "integer", "description": "per kind, default 6"}},
         "required": ["query"]}},
    {"name": "music_search_play",
     "description": "ONE STEP for 'play <something> in <room>': searches the room speaker's own "
                    "music services (the home's own accounts) — or ProOS Music where it is added — "
                    "plays a result named exactly as asked, otherwise the best fit for the "
                    "description, and confirms the speaker is actually playing. Use this instead of "
                    "music_search + music_play unless the person wants to choose.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "query": {"type": "string", "description": "what they asked for, e.g. 'something relaxing', 'Triple M'"}},
         "required": ["area_id", "query"]}},
    {"name": "music_play",
     "description": "Play (or queue) music in a room. area_id is the room; the room's committed "
                    "MA speaker is resolved automatically. media_uri comes from music_search. "
                    "mode: play (now), next (play next), add (end of queue).",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "media_uri": {"type": "string"},
         "mode": {"type": "string", "description": "play | next | add (default play)"}},
         "required": ["area_id", "media_uri"]}},
    {"name": "music_playlist_create",
     "description": "Create a personalised playlist and fill it with tracks. Curate track_uris "
                    "yourself via music_search (search, pick, then create). Returns the new playlist.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"},
         "track_uris": {"type": "array", "items": {"type": "string"}}},
         "required": ["name"]}},
    # THE KNOWLEDGE STORE (19 Aug 2026 — Dave: "the only difference
    # should be having all this project documentation"). What the
    # product and this house have LEARNED, read when it is relevant
    # instead of recited before every answer.
    {"name": "knowledge_search",
     "description": "Search what ProOS and this house have learned — how devices present "
                    "themselves, what awareness may claim, how a moment is built and proven, "
                    "who may do what, and the installer's own notes about THIS house. Search "
                    "here BEFORE you conclude anything you are unsure of, and whenever "
                    "something behaves in a way you did not expect: the answer has usually "
                    "been written down already, and it was written because it was learned the "
                    "hard way. Returns each document's own words.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "what you want to know about"}},
         "required": ["query"]}},
    {"name": "knowledge_read",
     "description": "Read one knowledge document whole, by the path a search returned.",
     "input_schema": {"type": "object", "properties": {
         "path": {"type": "string"}}, "required": ["path"]}},
    {"name": "knowledge_write",
     "description": "Write a note about THIS house into the installer's record — a quirk, a "
                    "decision, something you found out that the next person would waste an "
                    "hour rediscovering. Ask before writing one, and write what you READ, not "
                    "what you concluded.",
     "input_schema": {"type": "object", "properties": {
         "title": {"type": "string"},
         "body": {"type": "string", "description": "plain words; what was read, and when"}},
         "required": ["title", "body"]}},
    {"name": "history_search",
     "description": "Search your PAST CONVERSATIONS with this person — everything you two "
                    "have said before, dated, kept across restarts. Use it whenever they "
                    "refer to something 'we talked about', 'last time', 'the other day', or "
                    "ask what was decided or set up earlier. Returns the matching turns, "
                    "newest first, with the date and the room they were in if known. This "
                    "is the record; memory_get holds the short list of pinned facts.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "the words to look for"},
         "days": {"type": "integer", "description": "how far back to look (default 90)"}},
         "required": ["query"]}},
    {"name": "memory_get",
     "description": "Recall what you know about this person — `facts` they TOLD you and `learned` "
                    "preferences you picked up from how they use the home (soft). Call at the start "
                    "of a conversation when personalisation would help.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "memory_set",
     "description": "Remember something about this person for future conversations. Default is a "
                    "TOLD fact they stated ('likes jazz at dinner', 'kids' bedtime is 8pm'). Set "
                    "learned=true for a LEARNED preference you INFERRED from how they use the home "
                    "('prefers the kitchen HomePod', 'watches Apple TV most weekday evenings') — "
                    "it's kept separately and treated as soft. This is how your memory GROWS: pin "
                    "durable, meaningful patterns as you notice them, never one-offs. Keep it short. "
                    "forget=true removes a matching item from both. Per person. "
                    "HOUSE RULES (house=true): a rule about how THIS HOME must behave — what a word means "
                    "here ('lamps' = only the lamps, never the main light), what never to do, how something "
                    "must be done. It applies to EVERYONE and on EVERY road, not just this person. When "
                    "you are corrected after getting something wrong ('I said lamps', 'not the volume'), "
                    "save the correction as a house rule AT ONCE, with `words` = the words that bring it "
                    "into play ('lamp', 'lamps'), then put the mistake right. A house rule is not optional "
                    "afterwards: follow it every time.",
     "input_schema": {"type": "object", "properties": {
         "fact": {"type": "string"},
         "house": {"type": "boolean", "description": "true = a rule for the whole home, every person and every road (needs words)"},
         "words": {"type": "array", "items": {"type": "string"},
                   "description": "house rules only: the spoken words that bring the rule into play, e.g. ['lamp','lamps']"},
         "learned": {"type": "boolean", "description": "true = a preference you inferred (soft), not one they stated"},
         "decline": {"type": "boolean", "description": "true = a suggestion they waved off; record it so you never re-offer (a no sticks)"},
         "forget": {"type": "boolean", "description": "true to remove a previously-pinned item matching `fact` from all streams"}},
         "required": ["fact"]}},
    {"name": "scenes_list",
     "description": "List existing ProOS-created scenes: name, entity_id, which room each lives "
                    "in (area_id) and what devices it contains. ALWAYS call this FIRST when the "
                    "user refers to a scene by name — find it here by name and room, never assume "
                    "which room a scene belongs to. If more than one matches, ask.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "scene_create",
     "description": "Create a NEW scene, or UPDATE one you already made. A scene is a saved MOMENT. "
                    "states is a list of {entity_id, state, attributes} and is stored EXACTLY as "
                    "given — nothing is converted, stripped or added, so send what you have READ "
                    "from the device itself, then apply it and read the devices back to prove it. "
                    "The only thing refused is an entity that is not on this box. "
                    "For a full moment ('dinner scene with some jazz') pass music: {query: 'smooth "
                    "jazz', area_id: the room, volume: 25} — that music then starts EVERY time the "
                    "scene runs, from chat or a dashboard tap. Suggest music that fits the mood when "
                    "the user hasn't named any, and ask before attaching it. To make a new scene, "
                    "omit scene_entity_id — a fresh scene is created even if another room has the "
                    "same name. To change a scene you created, pass its scene_entity_id (do NOT rely "
                    "on the name). photo_query is a short vivid MOOD description (e.g. 'dim cinema "
                    "room, warm glow') matched to a dashboard photo. After creating, apply and "
                    "verify (the test loop). Reuse committed member ids from rooms_overview.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"},
         "scene_entity_id": {"type": "string", "description": "ONLY to update an existing ProOS scene; omit for a new one"},
         "states": {"type": "array", "items": {"type": "object", "properties": {
             "entity_id": {"type": "string"},
             "state": {"type": "string"},
             "attributes": {"type": "object", "description": "the attributes to save, stored "
                            "exactly as given. Read the device first and send what IT uses; "
                            "if a scene doesn't restore what you sent, the read-back will "
                            "show it and you fix it there."}},
             "required": ["entity_id", "state"]}},
         "music": {"type": "object", "description": "music that starts with the scene", "properties": {
             "query": {"type": "string", "description": "what to play, e.g. 'smooth jazz playlist'"},
             "area_id": {"type": "string", "description": "room it plays in"},
             "volume": {"type": "number", "description": "1-100, optional"}}},
         "activity_script": {"type": "string",
             "description": "a room activity that fires with the scene — the script entity_id "
                            "from rooms_overview (e.g. the room's Watch Apple TV). THIS is how "
                            "TV/AV belongs in a scene: user wants a scene that turns the TV on "
                            "or starts a source, attach the activity — don't refuse."},
         "remove_entities": {"type": "array", "items": {"type": "string"},
             "description": "UPDATE only: entity_ids to drop from the scene. Naming the "
                            "activity companion's source device also removes the activity."},
         "remove_activity": {"type": "boolean",
             "description": "UPDATE only: detach the activity — 'take the TV/Apple TV out "
                            "of the scene' means THIS, not remove_entities"},
         "remove_music": {"type": "boolean",
             "description": "UPDATE only: detach the music companion"},
         "photo_query": {"type": "string", "description": "vivid mood description to match a photo"},
         "phrases": {"type": "array", "items": {"type": "string"},
                     "description": "trigger phrases that start the scene on their own (\"movie time\"). Offer two "
                                    "or three in the household's words when you create a scene; refused if one is a "
                                    "room's name or already taken (you are told which)."}},
         "required": ["name", "states"]}},
    # THE HALF THE PLATFORM HAS NEVER HEARD OF (19 Aug 2026, register 245).
    # Its own scene tool is better at scenes than ours — optimistic locking,
    # surgical edits. Use that. Then attach the MOMENT here.
    {"name": "scene_companions",
     "description": "Attach ProOS's half of a moment to a scene that already exists: the MUSIC "
                    "that should start and the room ACTIVITY (TV/source) that should come up. "
                    "Make the scene itself with the platform's own scene tool, then call this. "
                    "Also removes them: remove_music / remove_activity.",
     "input_schema": {"type": "object", "properties": {
         "scene_entity_id": {"type": "string", "description": "e.g. scene.work"},
         "music": {"type": "object", "description": "{query, area_id, volume} — what to play and where",
                   "properties": {"query": {"type": "string"},
                                  "area_id": {"type": "string"},
                                  "volume": {"type": "number"}}},
         "activity_script": {"type": "string", "description": "script.* proven to start the source"},
         "remove_music": {"type": "boolean"},
         "remove_activity": {"type": "boolean"}},
         "required": ["scene_entity_id"]}},
    {"name": "scene_photo",
     "description": "Match a new photo to a scene from a vivid description (e.g. 'cosy reading nook, "
                    "warm lamp light'). Use when the user wants a different picture. Updates the "
                    "dashboard image.",
     "input_schema": {"type": "object", "properties": {
         "scene_entity_id": {"type": "string"},
         "photo_query": {"type": "string"}},
         "required": ["scene_entity_id", "photo_query"]}},
    {"name": "scene_apply",
     "description": "Activate (fire) a scene by its entity_id to TEST or use it. Follow with verify "
                    "to confirm the devices actually reached the intended states.",
     "input_schema": {"type": "object", "properties": {
         "scene_entity_id": {"type": "string"}}, "required": ["scene_entity_id"]}},
    {"name": "scene_delete",
     "description": "Delete a ProOS-created scene by entity_id. Confirm with the user first.",
     "input_schema": {"type": "object", "properties": {
         "scene_entity_id": {"type": "string"}}, "required": ["scene_entity_id"]}},
    {"name": "scene_dashboard",
     "description": "Show (or hide) a scene on the homeowner's dashboard Scenes page — ProOS's own page; the "
                    "platform has no way to put a scene there. Any scene on the box. The dashboard picks a photo "
                    "from the scene NAME (e.g. Movie, Dinner, Relax, Night, Party, Away, Morning, Work).",
     "input_schema": {"type": "object", "properties": {
         "scene_entity_id": {"type": "string"},
         "show": {"type": "boolean", "description": "true to add to the dashboard, false to remove"}},
         "required": ["scene_entity_id", "show"]}},
    {"name": "page_widget",
     "description": "Add or remove a widget on the homeowner's own page ON THE SCREEN THEY ARE ASKING FROM (each "
                    "screen keeps its own layout — say 'on this screen'). The page is the room they are on, or "
                    "Home; pass area_id only when they name another room. Widgets: lights, climate, weather, sun, "
                    "people, security, garage, covers, media (now playing), energy, irrigation, awareness, assist, "
                    "scene, camera. Remove takes every widget of that kind off the page. Tell them it is done on "
                    "this screen; nothing changes on their other screens.",
     "input_schema": {"type": "object", "properties": {
         "op": {"type": "string", "enum": ["add", "remove"]},
         "widget": {"type": "string", "enum": ["lights", "climate", "weather", "sun", "people", "security", "garage",
                                               "covers", "media", "energy", "irrigation", "awareness", "assist",
                                               "scene", "camera"]},
         "area_id": {"type": "string", "description": "a room's id, only when they name a room other than the one they are on"}},
         "required": ["op", "widget"]}},
    {"name": "scene_phrases",
     "description": "Set the TRIGGER PHRASES of a scene or an activity — the words that start it on their own "
                    "(\"movie time\", \"goodnight\"), from every voice door, instantly. Pass the WHOLE list "
                    "(it replaces what is there; [] clears). Works on any scene.* or script.* on the box, including "
                    "ones made by hand. A phrase that is a room's name or already belongs to something else is "
                    "refused with the reason — tell the person and suggest another. Use the household's own words.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string", "description": "scene.* or script.*"},
         "phrases": {"type": "array", "items": {"type": "string"}}},
         "required": ["entity_id", "phrases"]}},
    {"name": "automation_create",
     "description": "Create OR update an automation (installer/tech only). trigger/condition/action "
                    "are lists of standard automation config dicts. Prefer firing a scene or a room activity "
                    "as the action. Pass the same alias to update. Test with automation_trigger.",
     "input_schema": {"type": "object", "properties": {
         "alias": {"type": "string"},
         "trigger": {"type": "array", "items": {"type": "object"}},
         "condition": {"type": "array", "items": {"type": "object"}},
         "action": {"type": "array", "items": {"type": "object"}},
         "mode": {"type": "string", "description": "single | restart | queued (default single)"}},
         "required": ["alias", "trigger", "action"]}},
    {"name": "automation_trigger",
     "description": "Manually run an automation's actions now to TEST it (installer/tech only). "
                    "Follow with verify.",
     "input_schema": {"type": "object", "properties": {
         "automation_entity_id": {"type": "string"}}, "required": ["automation_entity_id"]}},
    {"name": "automation_delete",
     "description": "Delete an automation by entity_id (installer/tech only). Confirm first.",
     "input_schema": {"type": "object", "properties": {
         "automation_entity_id": {"type": "string"}}, "required": ["automation_entity_id"]}},
    # ── awareness: the assistant answers from VERDICTS, not vibes ────────────
    {"name": "home_status",
     "description": "The health of the whole home right now, from ProOS's live device "
                    "watchers and room monitors: every watched device's status (ok / "
                    "standby / amber / fault), what's wrong and the guidance for it. "
                    "ALWAYS call this for 'is everything ok', 'any problems', or any "
                    "question about the state of the home — never guess.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "room_health",
     "description": "Diagnose ONE room: its live health check (issues found + suggested "
                    "actions), device fault verdicts and current activity state. ALWAYS "
                    "call this when something in a room 'isn't working', before "
                    "explaining or attempting anything.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"}}, "required": ["area_id"]}},
    {"name": "recovery_history",
     "description": "Recent awareness events: faults, recoveries and what ProOS did "
                    "about them, newest first. Use for 'what happened', 'did anything "
                    "go wrong overnight', or to check whether a device has been "
                    "flapping before promising it's fine.",
     "input_schema": {"type": "object", "properties": {
         "limit": {"type": "integer", "description": "events to return (default 30)"}}}},
    {"name": "device_liveness",
     "description": "RAW EVIDENCE per watched device: integration state, whether its "
                    "independent network witness can see it right now, and the current "
                    "verdict. This is how 'everything is normal' gets EARNED — call it "
                    "before making any all-clear claim, and whenever a device's power "
                    "state matters. A device reporting 'off' whose witness says GONE is "
                    "dead, unplugged or cut off — never 'normal'.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string",
                     "description": "optional — limit to one room"}}}},
    {"name": "device_recover",
     "description": "ProOS's own first door for a faulted device: the installer-assigned "
                    "smart-plug/PoE power-cycle when one is set, else an integration "
                    "reload — READ BACK: ok is true only when the device itself reports "
                    "again. It is one act, not the answer: if it reads back as nothing, "
                    "do not repeat it — read recovery_history and device_port and act "
                    "through the platform's own controls next. Check room_health or "
                    "home_status first and only recover devices that actually show a "
                    "fault. For a HOMEOWNER: explain what you found in plain words, ask "
                    "'would you like me to try fixing it?', and only after a clear yes "
                    "call this with confirmed=true.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string"},
         "confirmed": {"type": "boolean",
                       "description": "the user said yes to attempting the fix"}},
         "required": ["entity_id"]}},
    {"name": "device_confirm",
     "description": "For a device device_liveness reports as UNCONFIRMED (verdict "
                    "'unconfirmed': its own readings disagree — e.g. it reports 'off' but "
                    "its switch port has had no link, which it has never done in that state "
                    "before). Nothing is assumed: ASK the person in plain words what they see, "
                    "or whether they would like ProOS to test it. answer='test' sends the "
                    "device ONE command (turn on) and reads its own answer back, then puts it "
                    "back — call it only after a clear yes, with consented=true. "
                    "answer='normal' when the person says it is fine (recorded for this device "
                    "and state, never asked again). answer='not_working' when they say it is "
                    "not working — it is handed to recovery, which reads back. The person's "
                    "answer is both the confirmation and the consent.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string"},
         "answer": {"type": "string", "enum": ["test", "normal", "not_working"]},
         "consented": {"type": "boolean",
                       "description": "the person said yes to the test / gave this answer"}},
         "required": ["entity_id", "answer"]}},
    {"name": "device_port",
     "description": "WHERE A DEVICE IS PHYSICALLY PLUGGED IN, as readings from the network "
                    "controller: the switch, the port, link, speed, whether PoE power is "
                    "flowing and how many watts, whether the switch itself is online; "
                    "whether that port may be switched off and, if not, why (it feeds other "
                    "gear, carries several devices, or carries this box); and the "
                    "platform's own control for the port (its entity and whether it is "
                    "enabled). Use it whenever a fix has read back as changing nothing, "
                    "or a device is off the network: the physical path is the next thing "
                    "to look at. A wireless device has no port — the answer says so.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string"}}, "required": ["entity_id"]}},
    # REGISTER 1222 — Dave's camera test: find the port, report it, and with permission turn it back on and re-test.
    {"name": "switch_port",
     "description": "Act on the switch port a device is plugged into (found by device_port, never "
                    "chosen by you): port_on, port_off, poe_on, poe_off or power_cycle, through the "
                    "platform's own control for that port; the switch is then read back and the answer "
                    "says whether the switch confirmed it. Off and power_cycle are refused on a locked "
                    "port (an uplink, a port feeding other gear or several devices, this box) or one "
                    "ProOS cannot read; port_on is always allowed. ASK FIRST, in plain words — which "
                    "port, on which switch, what it carries — and call with consented=true only after a "
                    "clear yes. After port_on or power_cycle, check the device itself again "
                    "(device_liveness / cameras_status) before saying it is back.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string", "description": "the DEVICE whose port to act on"},
         "action": {"type": "string", "enum": ["port_on", "port_off", "poe_on", "poe_off", "power_cycle"]},
         "consented": {"type": "boolean", "description": "the person said yes to exactly this"}},
         "required": ["entity_id", "action", "consented"]}},
    {"name": "platform_control_enable",
     "description": "Enable a platform control the integration ships DISABLED — for "
                    "example a switch's PoE port control reported by device_port as "
                    "not enabled — so it can be read and switched with device_control. "
                    "Reads back whether the control is reporting. Pro tiers only.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string"}}, "required": ["entity_id"]}},
    # ── capability tools: offered ONLY when the home actually has the class ──
    {"name": "security_status",
     "description": "The security system: every alarm panel's state (armed_home / "
                    "armed_away / disarmed / triggered) and any open or faulted zones.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "security_arm",
     "description": "Arm or disarm the security system. Arming is immediate. "
                    "Disarming requires the user's explicit yes in this "
                    "conversation (confirmed=true) — ask plainly first; their "
                    "answer is both the confirmation and the consent — and the "
                    "panel's own code is passed through if it uses one.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string"},
         "mode": {"type": "string", "description": "home | away | disarm"},
         "confirmed": {"type": "boolean",
                       "description": "true only after the user explicitly "
                                      "agreed to DISARM in this conversation"},
         "code": {"type": "string",
                  "description": "the panel's own code, if it uses one — "
                                 "passed through, never stored"}},
         "required": ["entity_id", "mode"]}},
    {"name": "locks_status",
     "description": "Every door lock's current state (locked / unlocked / jammed).",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "lock_control",
     "description": "Lock a door (immediate) or unlock one. Unlocking requires "
                    "the user's explicit yes in this conversation "
                    "(confirmed=true) — ask plainly first; their answer is both "
                    "the confirmation and the consent.",
     "input_schema": {"type": "object", "properties": {
         "entity_id": {"type": "string"},
         "action": {"type": "string", "description": "lock | unlock"},
         "confirmed": {"type": "boolean",
                       "description": "true only after the user explicitly "
                                      "agreed to UNLOCK in this conversation"}},
         "required": ["entity_id", "action"]}},
    {"name": "cameras_status",
     "description": "Every camera: recording state and any current motion/doorbell "
                    "activity from its detection sensors. Status only — no video.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "weather",
     "description": "Current conditions and forecast from the home's own weather "
                    "provider. Use for any weather question, and to ADVISE: rain "
                    "coming → offer to close covers; a hot afternoon → suggest "
                    "pre-cooling; a cold snap → suggest adjusting heating times.",
     "input_schema": {"type": "object", "properties": {}}},
    # THE SAVED ROOM, READ AND CHANGED FROM HERE (5 Sep 2026, register 323).
    # Dave: "assist needs to be able to fix these issues … and a red flag its
    # addressing Home Assistant." Health named a source saved without an
    # input (320); Assist could read that card and had no tool to see the
    # saved room or change it — so it reached for the platform. Now it has
    # ProOS's own doors: the record, the SAME save Pro runs, and Health's
    # own repairs.
    {"name": "room_record",
     "description": "The SAVED room, as the installer built it in Pro: the display, every "
                    "source with its input (on the display or on the AV switch), the audio, "
                    "the AV switch, anything seen twice and folded, and every PROVISIONAL "
                    "activity with WHY it is provisional (a source saved with no input, or "
                    "unexplained). Read this whenever a Health card says a room's commit "
                    "didn't apply, a source has no input, or an activity is provisional — "
                    "it is the fact behind the card. Names are for speech; entity_ids are "
                    "for room_member. Accepts an area_id or the room's name.",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"}}, "required": ["area_id"]}},
    {"name": "room_member",
     "description": "CHANGE the saved room — the same edit an installer makes in Pro's "
                    "Devices & AV, saved through the same door: action 'set_input' gives a "
                    "source its input (the display's input name, e.g. 'HDMI 2', or the AV "
                    "switch's, e.g. 'Blu-ray'); action 'remove' takes a member out of the "
                    "room (a device seen twice, a source that is not one). The room is "
                    "re-saved, labels mirrored, activities regenerated. Read room_record "
                    "first; confirm with the person; then call this. Not the display "
                    "(that is Pro's).",
     "input_schema": {"type": "object", "properties": {
         "area_id": {"type": "string"},
         "entity_id": {"type": "string"},
         "action": {"type": "string", "enum": ["set_input", "remove"]},
         "value": {"type": "string", "description": "the input name, for set_input"}},
         "required": ["area_id", "entity_id", "action"]}},
    {"name": "incident_fix",
     "description": "Run a Health card's OWN repair — the same button the installer taps on "
                    "Health: reload the device's integration, bind a traffic witness, apply "
                    "the recommended display settings, restart ProOS Music, rebuild a lost "
                    "record. Pass the incident id from health_incidents (and, when the card "
                    "carries more than one action, the action kind). The result says what "
                    "it did and whether the card cleared; a repair that could not run says "
                    "why in words. This IS how ProOS binds witnesses and reloads — never "
                    "the platform's own restart.",
     "input_schema": {"type": "object", "properties": {
         "id": {"type": "string"},
         "action": {"type": "string", "description": "action kind when the card has several (reload, witness, apply_settings, restart_music, heal_record)"}},
         "required": ["id"]}},
    {"name": "flag_for_pro",
     "description": "Log an issue for the home's installer to look at — with everything "
                    "you've diagnosed attached, so they arrive knowing the story. Use "
                    "when a problem needs hands or parts, when recovery didn't fix it, "
                    "or whenever the user asks you to 'tell the installer'. Tell the "
                    "user it's been passed on.",
     "input_schema": {"type": "object", "properties": {
         "summary": {"type": "string", "description": "one-line issue"},
         "detail": {"type": "string", "description": "what you found: device, room, verdicts, what was tried"},
         "entity_id": {"type": "string"}},
         "required": ["summary"]}},
]

# Which tools exist only under a condition. domain: at least one entity of that
# HA domain is present in the home; pro: only offered to installer/tech/owner.
# Everything else is universal. This is what makes the toolset GROW with the
# home: add an alarm panel and the assistant gains security tools, remove the
# last lock and lock tools vanish — nothing hardcoded per site.
_TOOL_GATES = {
    "platform_control_enable": {"pro": True},
    "switch_port":  {"pro": True},           # register 1222: switching a switch port is a professional's tool
    "room_record":  {"pro": True},
    "room_member":  {"pro": True},
    "incident_fix": {"pro": True},
    "security_status": {"domain": "alarm_control_panel"},
    "security_arm":    {"domain": "alarm_control_panel"},
    "locks_status":    {"domain": "lock"},
    "lock_control":    {"domain": "lock"},
    "cameras_status":  {"domain": "camera"},
    "weather":         {"domain": "weather"},
    "automation_create":  {"pro": True},
    "automation_trigger": {"pro": True},
    "automation_delete":  {"pro": True},
    # A TOOL THAT CANNOT WORK IS NOT OFFERED (18 Aug 2026). The music
    # engine is an OPTIONAL add-on. When it isn't linked these tools can
    # only fail — and on Dave's box the model called one, got "not
    # connected", and reported that to him as the answer instead of
    # doing the job with the platform's own tools on the room's own
    # speaker. This is the SAME law as the domain gates above, not a new
    # one: no lock, no lock tools; no engine, no engine tools.
    # A note about THIS house is the professional's record.
    "knowledge_write":       {"pro": True},
    "music_search":          {"engine": True},
    "music_play":            {"engine": True},
    "music_playlist_create": {"engine": True},
    # device_recover, recovery_history and device_liveness are offered to
    # EVERYONE: a homeowner
    # runs recovery through in-chat consent (the tool requires confirmed=true
    # for them), and the history is how "what happened overnight" gets an
    # honest answer. The homeowner-facing wording is the prompt's job.
}


# A ProOS tool that only RE-ASKS THE PLATFORM a question the platform
# answers better steps aside for a caller who is holding the platform's
# whole toolset (18 Aug 2026 — Dave: "get it working 100% for developer
# first and then we can build a filter for installer and Homeowner").
# Today that is the Developer alone; anyone holding only part of the
# platform keeps these, and a homeowner — who holds none of it — keeps
# them all. Nothing is DELETED here: the same code still serves the
# tiers that have nothing to replace it with.
#
# WHY area_entities IS IN THIS LIST: it filters to light/cover/climate/
# fan/switch, so on a room whose devices are SPEAKERS it returns
# nothing, and the model reported "the office has no committed devices"
# to a man looking at two speakers playing Triple M 80s. The platform's
# own search answers it in one call. rooms_overview still carries the
# commissioned view — that is ProOS's own knowledge and is untouched.
#
# NOT IN THIS LIST, having read them: scenes_list (carries the companion
# record and the Scenes-page flag), device_powerlog (reads through
# ProOS's own power record), get_states (the missing-entity honesty
# shaper). The audit filed all three under 'retire'; the audit was wrong.
_MIRROR_DUPLICATES = {"weather", "locks_status", "cameras_status",
                      "security_status", "area_entities"}

# ── THE SAME LAW, EXTENDED FROM READS TO WRITES (19 Aug 2026, register 245)
#
# DAVE, 19 Aug, after watching Pro Assist fail a job a plain Claude session
# with the platform's MCP had done without trouble: "what I asked for was to
# have Pro Assist working exactly the same as this chat in Claude… if you
# look at the transcript I posted using a separate session it has no issues
# creating the scene or any scene or automation."
#
# THE REASON THE OTHER SESSION WORKED IS THAT IT HAD NO PROOS TOOLS IN THE
# WAY. As Developer he was handed 78 platform tools AND 41 of ours, and the
# model reached for `scene_create` — ours, familiar-sounding, and worse: the
# platform's own scene tool has optimistic locking and surgical edits that
# ProOS has never had.
#
# So these step aside for a caller who holds the platform's own ACTS, the
# same way the reads above step aside for a caller who holds its reads. No
# new law: it is ruling B's law, applied to the other half of the tool list,
# and it still follows the server's own testimony rather than a tier name.
#
# WHAT IS NOT ON THIS LIST, AND WHY: room verdicts, health, witnesses,
# recovery, the journal, the knowledge store, music (the engine is not the
# platform), and scene_companions — the music and activity halves of a
# moment, which no platform tool has ever heard of. That is the product.
# FOUR OF THESE I TRIED TO PUT ON THE LIST AND THE GATE STOPPED ME. Read
# before arguing with it, and it was right every time:
#   scenes_list  — lists each scene's COMPANIONS; the platform cannot see them
#   scene_apply  — fires the companions; scene.turn_on would leave the music
#                  and the activity dead, and the person in a silent room
#   scene_delete — cleans the companion sidecar AND the photo; the platform's
#                  remove would orphan both
#   get_states   — the missing-entity honesty shaper (register 220), pinned
#                  by his ruling on 18 Aug and worth more than its ten lines
# A tool is only a re-ask if the platform's version loses NOTHING.
_MIRROR_WRITE_DUPLICATES = {
    "scene_create",       # ha_config_set_scene — and it has the locking and
                          # surgical edits ours never had. Safe to stand down
                          # ONLY because the companions moved to their own
                          # tool in this same build.
    "automation_create",  # ha_config_set_automation
    "automation_delete",  # ha_config_remove_automation
    "automation_trigger",  # ha_call_service automation.trigger
    "device_control",     # ha_call_service / ha_bulk_control
    "area_control",       # ha_bulk_control
    # security_arm and lock_control joined this set for a few hours on
    # 23 Aug (reg 265, item 1d) as pure re-asks — and LEFT it the same day
    # (reg 266) when Dave's consent ruling made them the GUARDED DOORS:
    # unlock and disarm now require the user's explicit yes, the mirror
    # refuses those services for everyone (see _guarded_act), so these two
    # are the only way through and must be in every hand. Both decisions
    # are dated in assist_platform_first_bench so the reversal reads as a
    # ruling, not drift. app_launch was read at the same time and is not
    # here either: it carries the ProOS app catalogue and the register-109
    # which-witness-to-believe fact; the platform's select_source loses
    # both.
}


# THE RISKY DIRECTION HAS ONE DOOR (Dave's consent ruling, 23 Aug 2026,
# reg 266). Unlocking and disarming through chat are refused AT THE
# MIRROR, for everyone — the Developer included — and the refusal names
# the ProOS door that carries consent as a parameter (lock_control /
# security_arm with confirmed=true). The login proves WHO; it cannot
# prove a model's guess matches intent, so the yes is asked for in the
# conversation itself, and a disarm carries the panel's own code.
_GUARDED_SERVICES = {("lock", "unlock"), ("lock", "open"),
                     ("alarm_control_panel", "alarm_disarm")}


# THE PLATFORM IS NEVER RESTARTED OR RELOADED FROM HERE — AT ANY TIER (5 Sep
# 2026, register 323). Dave's screenshot: Assist, unable to clear a Health
# card, ran the platform's reload-core and offered to "restart Home
# Assistant". Neither touches a saved room, a witness, or a device; both
# take the whole home down for a minute. ProOS has its own doors for every
# repair — device_recover, incident_fix, room_member — so these two are
# refused for everyone, the Developer included, with the door named.
_PLATFORM_RESTARTS = {"ha_restart", "ha_reload_core"}


def _guarded_act(tool_name, args, doors=True):
    """The refusal for a guarded platform act, or None to let it pass.
    Checks both argument shapes (domain+service, and dotted service), and
    the bulk tool's whole payload — fail-closed on the words that matter."""
    a = args or {}
    if tool_name in _PLATFORM_RESTARTS:
        return {"error": "ProOS does not restart or reload the platform underneath it — "
                         "that takes the whole home down and repairs nothing. Say plainly "
                         "what is not working instead."}
    if tool_name == "ha_call_service":
        dom = str(a.get("domain") or "")
        svc = str(a.get("service") or "")
        if not dom and "." in svc:
            dom, svc = svc.split(".", 1)
        if dom == "homeassistant" and svc in ("restart", "stop", "reload_all", "reload_core_config"):
            return _guarded_act("ha_restart", {})
    if tool_name == "ha_call_service":
        dom = str(a.get("domain") or "")
        svc = str(a.get("service") or "")
        if not dom and "." in svc:
            dom, svc = svc.split(".", 1)
        if doors and (dom, svc) in _GUARDED_SERVICES:      # 1273: doors=False on the platform road
            door = ("security_arm" if dom == "alarm_control_panel"
                    else "lock_control")
            return {"error": "that goes through ProOS's own guarded tool — "
                             "use %s with confirmed=true after the user's "
                             "explicit yes; their answer is both the "
                             "confirmation and the consent" % door}
    if tool_name == "ha_bulk_control":
        blob = str(a)
        if doors and ("unlock" in blob or "alarm_disarm" in blob
                or "lock.open" in blob):
            return {"error": "unlocking or disarming never rides in a bulk "
                             "call — use lock_control or security_arm with "
                             "confirmed=true after the user's explicit yes"}
    return None


# ── THE TOOL LIST IS HANDED OVER IN TWO TIERS (register 489) ────────────────
#
# MEASURED, 17 Sep 2026: ProOS's own 53 tools are 32,942 characters of schema,
# about 8,200 tokens. An owner or tech is handed those PLUS roughly 78 mirrored
# platform tools — around 130 in total, on every one of up to 24 rounds. So the
# slowest, most wandering Assist in the product is the one Dave tests with, and
# it is the only one he ever sees.
#
# More tools cost twice: tokens and time on every round, and ROUNDS, because a
# model with 130 options takes more wrong turns before it finds the right one.
# The 7-8 steps and the slowness are the same problem.
#
# So the everyday surface is offered always, and the specialist sets are named
# but not loaded. The model asks for the one it needs, once, with more_tools,
# and it is there for the rest of the turn.
#
# WHAT IS NOT DEFERRED, AND WHY. Everything a person asks for in ordinary
# speech: rooms, devices, lights, volume, transport, music, scenes, status,
# health, memory, weather. Deferring one of those to save a few thousand tokens
# would trade a certain slow round for an occasional missing capability, which
# is the wrong way round. THE DEFERRED SETS ARE THE ONES A HOMEOWNER NEVER
# REACHES AND A PROFESSIONAL REACHES DELIBERATELY.
_TOOL_GROUPS = {
    "automation": {
        "what": "creating, deleting and firing automations and schedules",
        "tools": {"automation_create", "automation_delete", "automation_trigger"},
    },
    "diagnostics": {
        "what": "deep fault-finding: switch ports, power history, recovery "
                "history, forcing a device's control back on, and the proof run",
        "tools": {"device_port", "device_powerlog", "recovery_history",
                  "platform_control_enable", "usage_history", "history_search", "switch_port"},
    },
    "knowledge": {
        "what": "the installer's own written knowledge about this site",
        "tools": {"knowledge_read", "knowledge_search", "knowledge_write"},
    },
    "pages": {
        "what": "the homeowner's own pages on the screen they are asking from — add or remove a widget (register 1388)",
        "tools": {"page_widget"},
    },
    "scene_extras": {
        "what": "scene pictures, dashboards, music/activity companions and trigger phrases "
                "(scene_create and scene_apply are always available)",
        "tools": {"scene_photo", "scene_dashboard", "scene_companions", "scene_phrases"},
    },
    "platform": {
        "what": "the underlying platform's own tools, for anything ProOS does "
                "not cover directly",
        "tools": set(),          # filled from the mirror at runtime
    },
}

# The one tool that opens a set. Its description is the whole mechanism, so it
# is written to be impossible to miss.
# REGISTER 1252: set by Core each time it tries the platform's MCP server — {connected, why, tools, read_only, at}
MIRROR_STATE = {}
_MORE_TOOLS = {
    "name": "more_tools",
    "description":
        "Load a set of specialist tools you do not currently have. Your tool "
        "list holds everything needed for everyday requests; less common work "
        "is kept out of the way until asked for. If a request needs something "
        "you cannot see a tool for, CALL THIS FIRST rather than saying you "
        "cannot do it — the tools arrive immediately and stay for the rest of "
        "this conversation. Sets: " +
        "; ".join("%s (%s)" % (k, v["what"]) for k, v in sorted(_TOOL_GROUPS.items())),
    "input_schema": {"type": "object", "properties": {
        "set": {"type": "string",
                "description": "one of: " + ", ".join(sorted(_TOOL_GROUPS))}},
        "required": ["set"]},
}

_DEFERRED = set().union(*(g["tools"] for g in _TOOL_GROUPS.values()))

# REGISTER 1346 — the platform's tools that ride EVERY call on the platform road: find, read, control, history, the
# activity/automation/scene editors, rooms and floors, the log. Everything else of the platform's arrives on request.
_PLATFORM_EVERYDAY = {"ha_search", "ha_get_state", "ha_get_entity", "ha_call_service", "ha_bulk_control",
                      "ha_get_history", "ha_get_logs", "ha_list_floors_areas", "ha_eval_template",
                      "ha_config_get_script", "ha_config_set_script", "ha_config_get_automation",
                      "ha_config_set_automation", "ha_config_get_scene", "ha_config_set_scene"}
_MORE_TOOLS_PF = {
    "name": "more_tools",
    "description":
        "You hold the platform's everyday tools (find, read, control, history, logs, and the script, automation and "
        "scene editors). For anything else of the platform's — integrations, devices and entities' registry settings, "
        "helpers, dashboards, zones, backups, updates, apps, blueprints, labels, the energy setup — CALL THIS with "
        "set='platform' first; the platform's whole tool list arrives at once for the rest of this conversation.",
    "input_schema": {"type": "object", "properties": {
        "set": {"type": "string", "description": "platform"}}, "required": ["set"]},
}


# ── THE TOOLS THAT ONLY LOOK (register 490) ─────────────────────────────────
#
# When a round asks for several things at once, Core ran them one after
# another. Three reads of 300ms each were 900ms of a turn for no reason.
#
# THE LIST IS WRITTEN DOWN RATHER THAN WORKED OUT AT RUNTIME, because a tool
# that is wrongly believed to be a read would be run beside another one and
# could act twice or out of order -- and "turn the amplifier on, then select
# the input" is not the same instruction backwards.
#
# It is DERIVED and then FIXED: assist_reads_run_together_bench walks each
# handler and everything it calls on self, looking for the writing verbs
# (_audit, call_service, ws_call, a POST/DELETE/PUT, a save, a file write), and
# fails if this set and that analysis ever disagree. So adding a write to one
# of these tools reds the gate rather than quietly making it unsafe to run
# beside another.
_READ_TOOLS = frozenset({
    "area_entities", "cameras_status", "device_liveness", "device_port",
    "device_powerlog", "get_states", "health_incidents", "history_search",
    "home_status", "knowledge_read", "knowledge_search", "locks_status",
    "memory_get", "music_search", "recovery_history", "room_health",
    "room_read", "room_record", "room_status", "rooms_overview",
    "room_activities",   # 1338: lists a room's activities and their test marks — only looks
    "scenes_list", "security_status", "usage_history", "verify", "weather",
    "watch_options",                   # 970oo: reads the room's shortcuts and what the home learned
})

def _run_calls(runner, calls):
    """Every tool the model asked for in one round, and its results in the
    order it asked.

    TOGETHER ONLY WHEN EVERY ONE OF THEM ONLY LOOKS. One act in the round and
    the whole round runs in order, exactly as it always did -- not because
    acting in parallel is slow, but because the ORDER an act happens in is part
    of the instruction.
    """
    names = [c.get("name") for c in calls]
    if len(calls) < 2 or not all(n in _READ_TOOLS for n in names):
        return [runner.run(c.get("name"), c.get("input") or {}) for c in calls]
    import concurrent.futures as _cf
    out = [None] * len(calls)
    with _cf.ThreadPoolExecutor(max_workers=min(len(calls), 6)) as ex:
        futs = {ex.submit(runner.run, c.get("name"), c.get("input") or {}): i
                for i, c in enumerate(calls)}
        for f in _cf.as_completed(futs):
            i = futs[f]
            try:
                out[i] = f.result()
            except Exception as e:                               # noqa: BLE001
                out[i] = {"error": str(e)}
    return out


def _active_tools(runner) -> list:
    """The tool list for THIS turn: universal tools, plus capability tools for
    device classes the home actually has, minus pro tools below the caller's
    tier. A tool that isn't offered can't be attempted — the model never sees
    it, so a homeowner is never told 'access denied', and the assistant never
    talks about a security system the home doesn't have."""
    doms = runner.home_domains()
    pro = _is_pro(runner.user)
    # WHAT THE CALLER HOLDS OF THE PLATFORM decides whether our re-asks
    # of it are offered at all — see _MIRROR_DUPLICATES. Computed first
    # because it filters the ProOS list below.
    # REGISTER 1256 (Dave 8 Nov 15:22): "Homeowners get everything … everything is by concent" — a homeowner is offered
    # every tool (the platform's and ProOS's); anything beyond everyday control needs their proven yes (ToolRunner.run).
    home = _is_home(runner.user)
    whole = runner._mcp_list() if (runner.user.get("is_owner") or pro or home) else []
    # A tool that is never allowed is never offered (register 323): the
    # platform's restart and reload-core are refused at dispatch for
    # everyone, so the model does not see them either — the same law as
    # the domain gates: no door, no doorknob.
    whole = [t for t in whole if t.get("name") not in _PLATFORM_RESTARTS]
    if runner.user.get("is_owner") or runner.user.get("tech") or home:
        # DAVE'S 1a RULING (23 Aug 2026, reg 266): the TECH tier is granted
        # the platform's acts — the factory test (D3) needs a tech
        # commissioning through the mirror, and the guarded classes are
        # refused at dispatch for everyone (_guarded_act), so the grant and
        # the guard ship together. The installer stays as before.
        mirror = list(whole)
    elif pro:
        mirror = [t for t in whole
                  if t.get("read_only") or not t.get("destructive")]
    else:
        mirror = []
    # THE TIER FILTER (19 Aug 2026, register 229 — Dave: "then we can
    # build a filter for installer and Homeowner"). A ProOS re-ask steps
    # aside for anyone holding the platform's own tool that ANSWERS IT.
    # Every tool in _MIRROR_DUPLICATES is a READ, so the test is whether
    # this caller holds the platform's reads — which the census (register
    # 223) measured them doing: 33 read-only tools on this box, offered
    # to installer and tech alike. A homeowner holds none of it and keeps
    # every one of them. No tier name is written anywhere in this test.
    # REGISTER 489: THE STEP-ASIDE FOLLOWS WHAT IS ACTUALLY OFFERED, not what
    # exists. Register 229's rule is that a ProOS re-ask steps aside for a
    # caller HOLDING the platform's own tool that answers it. Now that the
    # mirror is loaded on request rather than always, "holding" had to stop
    # meaning "entitled to". Read it the old way and an owner would lose OUR
    # weather to a platform weather tool that is not in the list — neither
    # tool, for the commonest question there is.
    # REGISTER 1267 — PLATFORM FIRST, FOR REAL (Dave 9 Nov 13:04/13:45, after the test: the platform's tools alone did the
    # three jobs in seconds; Assist took 149 s and 24 rounds for one). A caller who holds the platform's acts gets them
    # from the FIRST word — not after asking to "load more" — and of ProOS's own tools only what the platform cannot do.
    pf = _platform_first(runner.user, mirror)
    _mirror_open = pf or "platform" in set(getattr(runner, "opened_tools", None) or ())
    holds_reads = _mirror_open and any(t.get("read_only") for t in mirror)
    # …and the same question for the WRITE side (register 245): does this
    # caller hold acts of the platform's? On this box only the Developer
    # does — the census found ZERO acts the server vouches as safe, so
    # installer and tech keep every ProOS write tool exactly as before.
    # Nothing here loosens a tier; it only stops handing the Developer two
    # tools for one job and letting the model pick the worse one.
    holds_acts = _mirror_open and any(not t.get("read_only") for t in mirror)
    opened = set(getattr(runner, "opened_tools", None) or ())
    # REGISTER 1346 (Dave 14 Nov 13:38/13:45: "why the fuck would we send all the tools everytime" … "yes"): 1267 put the
    # platform's WHOLE tool list on every call from the first word — measured on the ledger, ~129,000 tokens a call
    # (30 Oct: ~11,700), 47c a question on Opus. Platform first stays; the platform's EVERYDAY tools ride every call, the
    # rest arrive when a job asks for them (more_tools "platform", register 489's door).
    out = []
    for t in TOOLS:
        if pf:
            # 1267: platform first — ProOS's own only where the platform has nothing
            if t["name"] not in _PLATFORM_FIRST_KEEP:
                continue
        elif holds_reads and t["name"] in _MIRROR_DUPLICATES:
            continue
        elif holds_acts and t["name"] in _MIRROR_WRITE_DUPLICATES:
            continue
        # REGISTER 489: a specialist tool is named in more_tools and loaded
        # when it is asked for, not carried on every round of every turn.
        if t["name"] in _DEFERRED and not pf:
            grp = next((k for k, g in _TOOL_GROUPS.items()
                        if t["name"] in g["tools"]), None)
            if grp not in opened:
                continue
        g = _TOOL_GATES.get(t["name"])
        if g:
            if g.get("pro") and not (pro or home):
                continue
            if g.get("engine") and not getattr(runner, "ma", None):
                continue
            d = g.get("domain")
            if d and d not in doms:
                continue
        out.append(t)
    # THE MIRROR'S TOOLS (Dave, 16 Aug 2026: "our Assist should be using
    # the HA MCP, same as you — it should be a mirror"). His tier ruling,
    # decided by the SERVER'S OWN read-only testimony, never a name rule:
    # the Developer (owner) receives everything; installer and tech
    # receive the tools the server marks read-only (the diagnosing power);
    # a homeowner receives none — the railed ProOS tools above are their
    # surface. A tool with NO annotation is an act, fail-closed. Offered
    # here AND enforced again at dispatch (_run_mcp).
    # DAVE'S RULING B (18 Aug 2026): the platform's tools are the MAIN
    # surface; ProOS adds what only ProOS knows. The tier line follows the
    # SERVER'S OWN TESTIMONY — never a list of tool names written by us:
    #   Developer (owner) — everything.
    #   installer / tech  — every READ, plus the acts the server itself
    #                       marks NON-destructive. An act whose
    #                       destructiveness the server does not state is
    #                       treated as destructive and withheld (fail
    #                       closed). If the server states nothing at all,
    #                       this lands exactly where it stood before —
    #                       reads only — and the boot census SAYS so.
    #   homeowner         — none; the railed ProOS tools are their surface.
    have = {t["name"] for t in out}
    # THE MIRROR IS THE BIGGEST SINGLE BLOCK AND IT IS DEFERRED TOO (register
    # 489). Around 78 tools for an owner or tech — more than ProOS's entire
    # surface — carried on every round whether the turn touches the platform or
    # not. Register 245's finding stands untouched: when the model DOES hold
    # them, ours step aside for them. It holds them the moment it asks.
    if mirror and ("platform" in opened or pf):
        whole_list = "platform" in opened
        out.extend({"name": t["name"], "description": t.get("description") or "",
                    "input_schema": t.get("input_schema") or {"type": "object", "properties": {}}}
                   for t in mirror if t.get("name") and t["name"] not in have
                   and (whole_list or t["name"] in _PLATFORM_EVERYDAY))
    if pf:
        if "platform" not in opened and any(t.get("name") not in _PLATFORM_EVERYDAY for t in mirror):
            out.append(dict(_MORE_TOOLS_PF))   # 1346: the rest of the platform's tools, on request
    elif mirror or _DEFERRED - set(t["name"] for t in out):
        out.append(dict(_MORE_TOOLS))
    if runner.user.get("engine"):
        # the unattended turn is offered only what it may use (ruling, 5 Oct 2026)
        ro = {t.get("name") for t in mirror if t.get("read_only")}
        out = [t for t in out if t["name"] in _ENGINE_TOOLS or t["name"] in ro
               or t["name"] == "ha_call_service"]
    return out

# UNATTENDED REPAIR IS NARROW (Dave's ruling, 5 Oct 2026). When the watcher hands a
# fault to Assist with nobody present (the engine user), Assist may READ anything, run
# the installer's bound power path (device_recover: plug or PoE cycle, read back), and
# reload an integration through the platform. Anything bigger — remove a device, change
# an integration, edit a room, a scene, an automation — is NOT available to it; it
# flags the installer instead.
_ENGINE_TOOLS = _READ_TOOLS | {"device_recover", "flag_for_pro", "more_tools"}
_ENGINE_SERVICES = {("homeassistant", "reload_config_entry")}


_YES_RE = re.compile(r"^\W*(yes|yeah|yep|yup|sure|ok|okay|go ahead|go for it|do it|please do|"
                     r"confirm(ed)?|correct|affirmative|go|unlock it|disarm it|try it)\b", re.I)
_NO_RE = re.compile(r"\b(no|nope|don'?t|do not|stop|cancel|wait|hold on|not yet)\b", re.I)


def _consent_proven(prior, text):
    """CORE PROVES THE YES (Dave's ruling, 5 Oct 2026). True only when the last thing
    Assist said in this conversation was a question, and this turn's words are a plain
    yes with no 'no' in them. A flag the model sets is not consent; this is."""
    last = next((m for m in reversed(prior or []) if m.get("role") == "assistant"), None)
    if not last:
        return False
    c = last.get("content")
    if isinstance(c, list):
        c = " ".join(str(b.get("text") or "") for b in c if isinstance(b, dict))
    c = str(c or "").strip()
    if "?" not in c[-400:]:
        return False
    t = str(text or "").strip()
    return bool(_YES_RE.match(t)) and not _NO_RE.search(t)


_CONSENT_UNPROVEN = ("the person's yes has to be their reply to your question — ask them "
                     "plainly now, end with the question, and act on their next answer")


def _engine_refusal(name, args):
    """None when an unattended (engine) turn may make this call, else the refusal."""
    if name in _ENGINE_TOOLS:
        return None
    if name == "ha_call_service":
        a = args or {}
        dom, svc = str(a.get("domain") or ""), str(a.get("service") or "")
        if not dom and "." in svc:
            dom, svc = svc.split(".", 1)
        if (dom, svc) in _ENGINE_SERVICES:
            return None
    return {"error": "an unattended repair may only read, run the bound power path "
                     "(device_recover) or reload the integration — this needs the "
                     "installer: flag_for_pro with what you found"}


_ATTR_KEYS = ("friendly_name", "brightness", "volume_level", "source", "media_title",
              "app_name", "current_temperature", "temperature", "hvac_mode",
              "current_position", "device_class", "supported_color_modes",
              "supported_features", "hvac_modes",
              # THE READING WAS WITHHELD, NOT THE CAPABILITY (Dave, 16 Aug
              # 2026: "go look for an alternative — you're writing rules
              # again"). select_source was always an allowed act, but the
              # model could not SEE a speaker's own source list (where a
              # Sonos publishes its favourites), so the intelligence had
              # nothing to find and the coded music path looked like the
              # only door. The device's own report, visible; no lane, no
              # platform named. (Capped in _slim_state — a cut is said.)
              "source_list",
              # Colour: without these, verify compared every colour against
              # None — lamps turned blue while the assistant reported failure
              # and flagged the installer for a problem that didn't exist.
              "rgb_color", "hs_color", "color_temp", "color_temp_kelvin",
              "color_mode")


def _attr_close(key, got, want) -> bool:
    """Attribute equality with the tolerance devices actually have. Integrations
    quantise AND convert: ask for brightness 77 and a lamp reports 76; ask for
    rgb [0,0,255] and a lamp that thinks in hue/saturation reports back
    [0,0,254]. Exact matching turns working devices into reported failures —
    the lamp that turned blue instantly while the assistant apologised and
    flagged the installer."""
    if got == want:
        return True
    # Colour lists/tuples (rgb_color, hs_color, xy_color): element-wise with
    # per-channel tolerance — colour round-trips through the device's native
    # colour space and comes back a whisker off.
    if isinstance(got, (list, tuple)) and isinstance(want, (list, tuple)):
        if len(got) != len(want):
            return False
        try:
            return all(abs(float(a) - float(b)) <= 5 for a, b in zip(got, want))
        except (TypeError, ValueError):
            return list(got) == list(want)
    try:
        g, w = float(got), float(want)
    except (TypeError, ValueError):
        return False
    if key == "brightness":
        return abs(g - w) <= 5
    if 0 <= w <= 1:
        return abs(g - w) <= 0.02          # unit floats (volume_level, position)
    return abs(g - w) <= 1                 # temperatures, color_temp, percentages


def _light_caps(attrs: dict) -> dict:
    """What a light can actually do, from supported_color_modes. A light whose
    ONLY mode is onoff can't dim — so the assistant must not promise brightness."""
    modes = [str(m).lower() for m in (attrs.get("supported_color_modes") or [])]
    dimmable = any(m not in ("onoff", "unknown") for m in modes) if modes else False
    color = any(m in ("hs", "rgb", "rgbw", "rgbww", "xy") for m in modes)
    color_temp = "color_temp" in modes
    return {"dimmable": dimmable, "color": color, "color_temp": color_temp}

# ── scene music (moments) ────────────────────────────────────────────────────
# An HA scene can only RESTORE states — it cannot start playback. But "dinner
# scene" MEANS warm lights AND the jazz starting. So a scene ProOS Assist
# creates can carry a music companion in a sidecar here, and applying the scene
# — from chat OR a dashboard tap routed through Core — fires both. The scene
# stays a clean HA scene; the moment lives at the ProOS layer.
_SCENE_MUSIC_PATH = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"),
                                 "assist_scene_music.json")


def _scene_music_load() -> dict:
    try:
        with open(_SCENE_MUSIC_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _scene_music_save(d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_SCENE_MUSIC_PATH), exist_ok=True)
        tmp = _SCENE_MUSIC_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1)
        os.replace(tmp, _SCENE_MUSIC_PATH)
    except Exception:
        pass


def _resolve_activity_script(client, project_mod, rec) -> str:
    """The CURRENT script for a stored activity companion, resolved at fire
    time from identity — the source's entity_id + area — never trusted from a
    cached script name. Script object_ids embed the source's LABEL slug, and
    labels are modifiable: an installer renames 'Apple TV' to 'ATV 4K',
    regenerates, and a stored script id points at nothing. The source's
    entity_id is the identity the standard allows, and every generated script
    carries it in variables.proos_source — so we look the script up fresh each
    time. The cached script id is only a last-resort fallback."""
    src = (rec.get("activity_source") or "").strip()
    area = (rec.get("activity_area") or "").strip()
    if src and area and project_mod is not None:
        try:
            proj = project_mod.load()
            acts = (project_mod.activities_status(client, proj, area) or {}).get("activities") or []
            for a in acts:
                if a.get("source_eid") == src and a.get("entity_id"):
                    return a["entity_id"]
        except Exception:
            pass
    return (rec.get("activity_script") or "").strip()


def apply_scene(client, ws_call, project_mod, ma, scene_entity_id: str,
                user: dict | None = None) -> dict:
    """Apply a scene AND its companions. The single apply path: the chat tool
    and the dashboard's scene tap both land here, so a moment behaves
    identically wherever it's triggered.

    A moment can carry an ACTIVITY (the room's generated watch script — TV on,
    right input, proper ordering) and MUSIC. Order matters: the activity fires
    first because AV takes seconds, lights land instantly on top, music last."""
    eid = (scene_entity_id or "").strip()
    if not eid.startswith("scene."):
        return {"error": "scene_entity_id required"}
    out = {"ok": True, "applied": eid}
    rec = _scene_music_load().get(eid) or {}
    act = _resolve_activity_script(client, project_mod, rec)
    if act.startswith("script."):
        try:
            client._req("POST", "/api/services/script/turn_on", {"entity_id": act})
            out["activity"] = act
        except Exception as e:                                   # noqa: BLE001
            out["activity"] = "failed — %s" % e
    client._req("POST", "/api/services/scene/turn_on", {"entity_id": eid})
    if not rec.get("query"):
        return out
    # NO RESOLVER LIVES HERE (deleted 16 Aug 2026, register 222). Yesterday
    # I put one in: it matched the asked-for station against each committed
    # speaker's source_list. Dave's Sonos publishes only ["Line-in", "TV"] —
    # the station it plays is a content id — so that code could never have
    # fired on his box, and its bench passed only because I wrote the fake
    # speaker to contain what my rule needed. A rule, and a wrong one.
    # THE PROVEN THING IS A SCRIPT: whoever builds the moment reads the
    # devices, writes the script, RUNS it and reads the result back — then
    # attaches it as the scene's activity companion (fired above). A tile
    # tap then replays something already proven, with nothing here guessing.
    if not ma:
        out["music"] = ("not played — no music engine is linked. A music "
                        "moment should be a proven script attached as the "
                        "scene's activity (build it, run it, read it back), "
                        "not a phrase resolved at tap time.")
        return out
    runner = ToolRunner(client, ws_call, project_mod, user or {}, ma=ma)
    try:
        uri = (rec.get("uri") or "").strip()
        if not uri:
            found = ma.search((rec.get("query") or "").strip(), limit=3) or {}
            for kind in ("playlists", "radio", "albums", "tracks"):
                items = found.get(kind) or []
                if items and items[0].get("uri"):
                    uri = items[0]["uri"]
                    break
        spk = runner._room_ma_speaker(rec.get("area_id") or "")
        if not (uri and spk):
            out["music"] = "skipped — no %s" % ("music found" if spk else "speaker in that room")
            return out
        vol = rec.get("volume")
        if isinstance(vol, (int, float)) and 0 < vol <= 100:
            try:
                client._req("POST", "/api/services/media_player/volume_set",
                            {"entity_id": spk, "volume_level": round(vol / 100.0, 2)})
            except Exception:
                pass
        _ref = _music_send(client, spk, uri, "play").refused()   # register 738
        if _ref:
            out["music"] = "failed — %s" % _ref
            return out
        out["music"] = {"playing": rec.get("query") or uri, "speaker": spk}
    except Exception as e:                                       # noqa: BLE001
        out["music"] = "failed — %s" % e
    return out


# ── pinned memory (phase 2) ──────────────────────────────────────────────────
# Long-term facts the assistant should remember about a user ("Dave likes jazz
# at dinner", "kids' bedtime is 8pm"). Per-user, in a small JSON store; cleared
# by factory reset with the rest of the assist data.
_MEM_PATH = os.path.join(os.environ.get("PROOS_DATA_DIR", "/data"), "assist_memory.json")
_MEM_MAX = 40   # facts per user (oldest dropped)


# REGISTER 1137: HOUSE RULES. Dave, 1 Nov 10:07: "it doesnt learn I told it before not to do something and it said it
# leared but then did it"; 10:31 "if it does [make a mistake] then it does remember what it did wrong". Read on the box:
# memory_set saved "lamps means only the lamps" for ONE person (the dashboard and Pro are two people to it), and only the
# AI read it — the instant road and the plan road never did, so the next "turn lamps on" went the instant road and
# switched every light. The platform keeps no memory of what anyone told its assistant (read in its own code: the only
# "remember" is the pronoun of one conversation), so this stays ProOS's: the SAME store, one more key.
_HOUSE_KEY = "_house"


class _RuledOut(Exception):
    """A house rule covers the sentence: the quick roads stand aside (register 1137)."""


def _rule_word(w) -> str:
    return re.sub(r"[^a-z0-9]", "", str(w or "").lower().replace("’", "'").replace("'", ""))


# REGISTER 1763 — ONE MEMORY FOR THE HOME. Dave, 9 Dec 2026: "Jarvis still does not know my favourite movie this needs to
# be exactly the same as the conversations on iPads or mobiles"; "look into why this mic is independant of the rest of
# assist". Read on his box: the house's microphone speaks as the house's own login, and a login was only ever given what
# THAT login had been told. There is one Assist. What anyone told it is in front of it everywhere, under their name.
_NAMES_KEY = "_names"
_ROOM_DEVICE_NAMES = ("proos panel",)


def know_people(names: dict) -> None:
    """The home's people, id -> name (from the Users list, and from each turn's own speaker). Kept with the memory."""
    try:
        add = {str(k): str(v) for k, v in (names or {}).items() if k and v}
        if not add:
            return
        store = _mem_load()
        have = store.get(_NAMES_KEY) or {}
        if all(have.get(k) == v for k, v in add.items()):
            return
        have.update(add)
        store[_NAMES_KEY] = have
        _mem_save(store)
    except Exception:                                            # noqa: BLE001
        pass


def _person_name(uid) -> str:
    nm = str(((_mem_load().get(_NAMES_KEY) or {}).get(str(uid))) or "")
    if nm.strip().lower() in _ROOM_DEVICE_NAMES:
        return "a room device"
    return nm or "someone"


def _people_memory(skip_uid="") -> list:
    """[(name, facts)] for everyone but skip_uid who has told Assist something."""
    out = []
    for k, rec in sorted(_mem_load().items()):
        if str(k).startswith("_") or str(k) == str(skip_uid) or not isinstance(rec, dict):
            continue
        facts = [str(f) for f in (rec.get("facts") or []) if f]
        if facts:
            out.append((_person_name(k), facts))
    return out


def house_rules() -> list:
    """The home's rules: [{text, words, by, ts}]."""
    return list(((_mem_load().get(_HOUSE_KEY) or {}).get("rules")) or [])


def house_rule_for(text) -> dict | None:
    """The first house rule whose words are in what was said ("lamps" ~ "lamp"), or None. When one is, no quick road
    may take the sentence — the AI has it, with the rule in front of it."""
    said = {_rule_word(t) for t in str(text or "").split()}
    said |= {w[:-1] for w in said if w.endswith("s") and len(w) > 3}
    for r in house_rules():
        for w in r.get("words") or []:
            if w in said or (w.endswith("s") and w[:-1] in said):
                return r
    return None


def _mem_load() -> dict:
    try:
        with open(_MEM_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _mem_save(d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_MEM_PATH), exist_ok=True)
        tmp = _MEM_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(tmp, _MEM_PATH)
    except Exception:
        pass


def _media_map(client):
    """entity_id -> what each media player IS, read LIVE from the home's
    own registries (C2 slice 1, 23 Aug 2026, reg 261). For every enabled,
    visible media_player: the room it sits in (its own assignment, else
    its device's), the device it belongs to, and — when its DEVICE also
    carries a camera — kind "camera": that speaker is the camera's own,
    a physical read from the registry, never a guess from a name.

    The engine's twin players (music_assistant) are skipped: an engine
    lane of a real speaker is not a device in the home — the same line
    the homeowner app draws. Blind is not broken: any failure returns {}
    and the caller claims nothing."""
    try:
        ents = client.entity_registry() or []
        devs = client.device_registry() or []
    except Exception:  # noqa: BLE001
        return {}
    if not ents or not devs:
        return {}
    dev_area = {d.get("id"): d.get("area_id") for d in devs}
    dev_name = {d.get("id"): (d.get("name_by_user") or d.get("name"))
                for d in devs}
    cam_devs = {e.get("device_id") for e in ents
                if str(e.get("entity_id") or "").startswith("camera.")
                and e.get("device_id")}
    out = {}
    for e in ents:
        eid = str(e.get("entity_id") or "")
        if not eid.startswith("media_player."):
            continue
        if e.get("disabled_by") or e.get("hidden_by"):
            continue
        if e.get("platform") == "music_assistant":
            continue
        did = e.get("device_id")
        row = {"area_id": e.get("area_id") or dev_area.get(did),
               "name": e.get("name") or e.get("original_name") or eid}
        if dev_name.get(did):
            row["device"] = dev_name[did]
        if did in cam_devs:
            row["kind"] = "camera"
        out[eid] = row
    return out


def _platforms_live(client) -> dict:
    """entity_id -> platform (integration domain) from the live entity
    registry — the platform's own word for what a device is (register 442).
    {} when the registry cannot be read; callers then fall back to the
    committed record's last scan."""
    try:
        return {e.get("entity_id"): e.get("platform")
                for e in (client.entity_registry() or []) if e.get("platform")}
    except Exception:  # noqa: BLE001
        return {}


# ── ASSIST OPEN (register 851; Dave 14 Oct 08:25/08:34: "have it all working with no restrictions between Pro and
# Dashboard and once its working as expected we then write the rules"). ONE add-on option, assist_open, default off. On
# (the test box), every signed-in person is given the developer's Assist surface — the same tools, the same mirror, the
# same consent road — in ONE place: the ToolRunner's view of the person (open_user). Nothing else in Core changes: Pro's
# pages, routes and the tech gate keep their own rules; the audit still names who asked and says "assist-open". The
# rules between homeowner, installer, tech and developer are written afterwards, on this switch.
# register 857: where a wrong instant reply goes (server sets it to the dashboards' live wire; None = log only)
CORRECTION_HOOK = None
OPEN_OPTION = "assist_open"
_OPEN = {"at": 0.0, "on": False}
OPEN_KEPT_S = 30          # plumbing: how long one read of the option is kept


def open_mode(now=None, path="/data/options.json"):
    now = now or time.time()
    if now - _OPEN["at"] < OPEN_KEPT_S:
        return _OPEN["on"]
    on = False
    try:
        with open(path, encoding="utf-8") as fh:
            on = bool((json.load(fh) or {}).get(OPEN_OPTION))
    except Exception:                                            # noqa: BLE001
        on = False
    _OPEN.update(at=now, on=on)
    return on


def open_user(user: dict) -> dict:
    """The person as Assist sees them: themselves, or — with assist_open on — themselves holding the developer's surface."""
    u = dict(user or {})
    if u.get("id") and open_mode():
        u.update(is_owner=True, tech=True, assist_open=True)
    return u


def _tier(user: dict) -> str:
    """Permission tier from the platform user on the request (§4 rails) — the
    product's four words from the ONE answer, users.tier_of (register 721)."""
    from proos import users as _users
    return _users.tier_of(user)


def _is_pro(user: dict) -> bool:
    from proos import users as _users
    return _tier(user) in _users.PRO_TIERS


def _is_home(user: dict) -> bool:
    """REGISTER 1256: a homeowner (not a professional tier, not the unattended engine) — offered every tool, and
    anything beyond everyday control only with their own proven yes."""
    u = user or {}
    return not u.get("engine") and not u.get("is_owner") and not _is_pro(u)


# ── REGISTER 1267 — PLATFORM FIRST, FOR REAL ─────────────────────────────────────────────────────────────────────────
# Dave 9 Nov 12:56: "when I first started … I installed native Home Assistant and connected the platform MCP to Claude …
# asked for 4 or 5 different scenes or automations to be built and it did all of them … now we spend 6 months building
# all of this ProOS and our own assist and I cant get it to do anything without an issue"; 13:04 "Assist was only ever
# meant to add whatever the platform didnt already support"; 13:45 "go". THE TEST (register 1267, his box): the platform's
# tools alone built and proved the Work scene in 8 s; Assist took 149 s and 24 rounds, built a scene AND a companion
# script, and "tested" automations by switching his lights in daylight.
# So: a person who holds the platform's acts (the Developer, a tech, a homeowner — every login while Everybody-the-same
# is on) gets the platform's tools from the first word, and of ProOS's own ONLY these — each something the platform does
# not do. Everything else of ours steps aside — room_on, device_control, area_control, get_states, area_entities, the
# weather/lock/camera/alarm read-outs, scene_create/scene_delete/scene_companions, automation_create/trigger/delete and
# platform_control_enable: each one the platform's own tools already do (and its guards still check them, in _run_mcp).
# The installer tier (platform reads only) is unchanged.
_PLATFORM_FIRST_KEEP = {"scene_dashboard", "rooms_overview", "room_activity", "room_off",
                        "room_activities", "activity_rewrite", "activity_test",
                        "app_launch", "app_shortcut_create",
                        "music_search_play",
                        # REGISTER 1754 (Dave 8 Dec 2026 17:46 "Yes approved", to stage 2 of the plan in 1753): ASSIST'S
                        # MEMORY. Read on his box: ~900 conversations kept, ONE remembered fact — since 1267 these were
                        # not offered on this road, so Assist could not remember, look back, or use what the house has
                        # learned. The platform has no memory of a person, of a past conversation or of this house:
                        # exactly what Assist is here to add.
                        "memory_get", "memory_set", "history_search",
                        "knowledge_search", "knowledge_read", "knowledge_write"}
# REGISTER 1540 (Dave 28 Nov 2026 15:49 "2. yes" — to "give the AI the music tool as a tenth kept tool"): music_search_play.
# The platform cannot search a streaming service on a Sonos or HEOS speaker at all (1519, read from its own pages), so a music
# request that reached the AI itself ("Put some music on" — the Office run 1520: it started nothing and turned the volume up)
# had nothing to play with. The tool is the one music road (section J of docs/ProOS_Assist_On_Top_Of_Platform_2026-11-28.md).
# REGISTER 1388: page_widget (a widget on the asking screen's page) is NOT in this set — the set is Dave's ruling
# (1267/1273/1279, pinned in three benches); adding it waits for his yes. Until then a platform-first login is not offered it.
# REGISTER 1339 (Dave 14 Nov 08:01/08:07): opening an app in a room — the room's activity first, then the app the way
# its shortcut would, on the device the room uses — and saving it as a favourite only when asked. The platform's own
# select_source/play_media knows neither the room's activity nor ProOS's launch methods, nor where a favourite shows.
# WHERE A SAVED APP APPEARS — read from the pages (14 Nov): the room's App Shortcuts ARE its favourites (1045); every
# ProOS app dashboard (phone, iPad) draws them on that room's page (_favMerge of /areas/<room>/appfavs) and Pro lists them
# under the room's App Shortcuts; the wall panel draws no app widget (_ppRoomWidgets has no 'apps' case).
WHERE_SAVED_APPS = ("It now shows on the <room> page of the ProOS app on every phone and iPad, and in Pro under the "
                    "<room>'s App Shortcuts. The wall panels don't show app favourites yet.")
# REGISTER 1338 (Dave 14 Nov 07:02 "Yes"): fitting a room's activities to the room and proving them. The platform's script
# tool can write steps, but knows nothing of what a ProOS activity must END in, of testing it from the room's rest, or of
# keeping the generator off an activity Assist has fitted — those three are ProOS's.
# REGISTER 1337 (Dave 13 Nov 18:56, after the Family Room review: Assist rebuilt Watch Apple TV by hand and GUESSED "HDMI 1
# … the input it's been on most this week" — "it needs to know about activities"; "still keeping the activities … once
# you add this"): the three tools that carry what only ProOS knows — the commissioned rooms with their activities
# (rooms_overview), running an activity (room_activity), and a whole room off by the room's own rule (room_off, Dave's
# 1 Nov ruling). The platform has no activity, no committed room and no room-off rule; without these Assist could only
# rebuild them from guesses.
# REGISTER 1279 (Dave 10 Nov 08:47 "1. yes"): the first thing Assist adds back — putting a scene on the dashboard's Scenes
# page. The page is ProOS's; the platform has no tool for it, so without this Assist made a scene and said "added to your
# dashboard" with no way to do it.
# REGISTER 1273 (Dave 9 Nov 18:43 "no restrictions for anyone until we know system is fully functional"): not even the two
# guarded doors — the platform's own unlock and disarm are sent as they are (_guarded_act doors=False on this road).


def _platform_first(user: dict, mirror=None) -> bool:
    """True when this person holds the platform's ACTS and the platform's tools are actually there (mirror passed, or
    Core's last connect said so). The unattended engine and the installer tier (reads only) keep the old road."""
    u = user or {}
    if u.get("engine"):
        return False
    if not (u.get("is_owner") or u.get("tech") or _is_home(u)):
        return False
    if mirror is not None:
        # fail closed (register 229): ProOS's re-asks stand down only when the server SAYS which of its tools only read
        return any(not t.get("read_only") for t in mirror) and any(t.get("read_only") for t in mirror)
    return bool((MIRROR_STATE or {}).get("connected"))


# REGISTER 1256: the ProOS tools that were the professional's alone. A homeowner holds them now (Dave 8 Nov 15:22); one
# that changes something needs their proven yes. Reading needs none.
_HOME_NEEDS_YES = {"platform_control_enable", "switch_port", "room_member", "incident_fix", "automation_create",
                   "automation_trigger", "automation_delete", "knowledge_write"}


_SOURCE_LIST_CAP = 40    # a Sonos can hold dozens of favourites; the cut is SAID


def _slim_state(snap_val) -> dict:
    st = (snap_val or {})
    a = st.get("attributes") or {}
    # AN ENTITY THAT DOES NOT EXIST IS NOT A BROKEN DEVICE (16 Aug 2026,
    # read live on Dave's box: Assist called a PAUSED Sonos "unavailable"
    # from an id the house never had — one word doing two jobs). The model
    # is the audience that was misled, so its own shaper says the fact in
    # words and never the word that means broken.
    if st.get("missing"):
        return {"state": None, "missing": True,
                "note": "no such entity on this box — the id is wrong or "
                        "stale; find the real one before saying anything "
                        "about it"}
    out = {"state": st.get("state"),
           "attributes": {k: a.get(k) for k in _ATTR_KEYS if a.get(k) is not None}}
    # SINCE WHEN (plan item 4, G-40): the platform's own last_changed rides
    # with every reading — "off" for twenty seconds and "off" for a day are
    # not the same fact, and Assist was never told which.
    if st.get("last_changed"):
        out["since"] = st.get("last_changed")
    sl = out["attributes"].get("source_list")
    if isinstance(sl, list) and len(sl) > _SOURCE_LIST_CAP:
        out["attributes"]["source_list"] = (
            sl[:_SOURCE_LIST_CAP]
            + ["… (+%d more not shown)" % (len(sl) - _SOURCE_LIST_CAP)])
    # FRIENDLY WORDS BY CONSTRUCTION (Dave, 13 Aug: "friendly names across the
    # board, not entities — when Assist is communicating it is also using
    # friendly words and can't leak by mistake"). Every state payload flows
    # through here — get_states, rooms_overview members, verify's actuals,
    # the area_entities fallback — so promoting the NAME to a first-class
    # field beside the state puts the speakable word in the model's hand at
    # every surface at once, one mechanism. Never invented: a device with no
    # friendly_name simply carries none.
    if a.get("friendly_name"):
        out["name"] = a.get("friendly_name")
    return out


# ── REGISTER 738: A PLAY IS JUDGED BY THE SPEAKER, NEVER BY WHETHER THE REQUEST CAME BACK IN TIME ──
# Dave, 10 Oct 2026 5:50 am: "Said I couldn't do that — timed out — but started playing anyway."
# Read on the box: the platform's play_media call does not return until the music engine has
# fetched what it is playing; the service was slow (its own retries, 05:48:05–05:48:20), Core's
# request gave up at its 10-second limit, and the turn reported "timed out" as a failure — the
# Office started playing at 05:48:24. A request that has not answered YET is not a refusal. So
# the play is SENT without the turn waiting on it, and the only things that decide what is said
# are the platform's own refusal (an HTTP error it returned) or the speaker's own state.
MUSIC_REFUSAL_WAIT_S = 2.0          # how long a turn listens for an outright refusal


class _MusicSent:
    """One play, sent. refused() is the platform's own refusal (its HTTP error) once it has
    answered with one, else None — a request still waiting, or one that gave up waiting, is
    not a refusal; the speaker's state is what says whether it plays."""
    def __init__(self):
        self.err, self.done = "", False

    def refused(self):
        return self.err if "HTTP " in self.err else None


def _music_send(client, eid, uri, enqueue, wait=None):
    sent = _MusicSent()

    def _go():
        try:
            client._req("POST", "/api/services/music_assistant/play_media",
                        {"entity_id": eid, "media_id": uri, "enqueue": enqueue})
        except Exception as e:  # noqa: BLE001
            sent.err = str(e)
        sent.done = True

    th = threading.Thread(target=_go, daemon=True, name="proos-music-send")
    th.start()
    th.join(MUSIC_REFUSAL_WAIT_S if wait is None else wait)
    return sent


# Register 1324: the ONLY platform commands a read tool may send — lists and gets, nothing that changes the home.
# A read tool is given ws_read (below), never ws_call, so "it only looks" is true by construction, not by trust.
_WS_READS = frozenset({"config/auth/list", "config/area_registry/list", "config/device_registry/list",
                       "config/entity_registry/list", "get_states", "get_config"})


class ToolRunner:
    """Executes tool calls for one chat turn as one authenticated caller."""

    def ws_read(self, msg_type, **fields):
        """The platform's command line, for READS only (register 1324): anything outside _WS_READS is refused."""
        if msg_type not in _WS_READS:
            raise PermissionError("not a read: %s" % msg_type)
        return self.ws_call(msg_type, **fields)

    def __init__(self, client, ws_call, project_mod, user: dict, ma=None,
                 awareness=None, mcp=None):
        self.client = client
        self.ws_call = ws_call
        self.project = project_mod
        self.ma = ma               # MaCommissioner (music tools); None if unlinked
        self.mcp = mcp             # HaMcp — the mirror's toolset; None = as before
        self._mcp_cache = None
        # Bridge to the awareness layer: dict of callables supplied by server.py
        # (watchers report, monitor, per-room health, audit trail, recover).
        # The whole point of ProAssist is that it answers from these VERDICTS —
        # a "Pro in the box" who has actually looked, not one who guesses.
        self.awareness = awareness or {}
        self.user = open_user(user)          # register 851: assist_open gives everyone the developer's surface
        self.actions = []          # audit of every side-effect this turn
        self.trace = []            # EVERY tool call this turn — reads and
                                   # acts alike (Dave, 16 Aug: "how do I
                                   # know it's checking?"). Checking is
                                   # evidence; it is recorded like evidence.

    def _audit(self, tool, **info):
        rec = {"tool": tool, **info}
        self.actions.append(rec)
        # Same log stream the watcher uses, so every side-effect is traceable.
        print("  [assist] %s %s by %s(%s%s)" % (
            tool, {k: v for k, v in info.items() if k != 'result'},
            self.user.get("name") or "?", _tier(self.user),
            ", assist-open" if self.user.get("assist_open") else ""), flush=True)

    # Not a t_ tool, on purpose: the model is never offered it and cannot name it.
    # Only the direct path calls it, after the platform's own recogniser matched.
    _PLATFORM_NOTHING_DONE = ("no_intent_match", "no_valid_targets")

    def platform_command(self, text, intent="", template=""):
        """REGISTER 731. The platform's OWN agent does one sentence it recognised.

        Returns None when the platform did nothing (it found no match or nothing it
        was told about) -- the turn then goes on to Assist as before. Otherwise
        {"say", "intent", "error"?}. An unattended (engine) turn never gets here.
        """
        if (self.user or {}).get("engine"):
            return None
        res = self.ws_call("conversation/process", text=str(text or ""),
                           agent_id="conversation.home_assistant") or {}
        resp = (res.get("response") or {}) if isinstance(res, dict) else {}
        kind = str(resp.get("response_type") or "")
        data = resp.get("data") or {}
        said = str((((resp.get("speech") or {}).get("plain") or {}).get("speech")) or "").strip()
        if kind == "error" and str(data.get("code") or "") in self._PLATFORM_NOTHING_DONE:
            return None
        done = [str(t.get("id") or t.get("name") or "") for t in (data.get("success") or [])
                if isinstance(t, dict)]
        failed = [str(t.get("id") or t.get("name") or "") for t in (data.get("failed") or [])
                  if isinstance(t, dict)]
        # REGISTER 734: read on the box — the platform answers a QUESTION ("what time is it")
        # with response_type action_done and nothing in success or failed. An act is one
        # that touched something; a sentence trigger (an activity) is an act by definition.
        # REGISTER 1166 — Dave 2 Nov 08:25: "Whatever I say it just responds Sent". Read on the box: "What's the weather
        # today?" → ProOS's own weather sentence (voiceweather) → the platform answered "Today: rain, a high of 19 and low of
        # 12, about 28 millimetres of rain." — and this said "Sent.", because every sentence trigger counted as an ACT and
        # an act with nothing to read back is "Sent." (1082b). A weather question acts on nothing; its words ARE the answer.
        question = intent == "trigger" and _voiceweather_is_question(template)
        acted = kind == "action_done" and bool(done or failed or (intent == "trigger" and not question))
        if acted:
            self._audit("platform_command", intent=intent, text=str(text or ""),
                        done=done, failed=failed)
        t = {"tool": "platform_command", "kind": "act" if acted else "read",
             "target": intent}
        if kind not in ("action_done", "query_answer") or failed:
            t["error"] = True
        with _TRACE_LOCK:
            self.trace.append(t)
        if kind in ("action_done", "query_answer"):
            # REGISTER 1082b (Device Truth Review F6): the platform's "Turned off the light" is the platform accepting the
            # command, not a reading. An act is said in its words only when the things it touched now report the state
            # asked for (on/off intents); otherwise — or when it can't be read — "Sent."
            if acted and not self._platform_confirmed(done, intent):
                return {"say": "Sent.", "intent": intent}
            return {"say": said or "Done.", "intent": intent}
        # It TRIED and it did not work: said plainly, never handed on to run twice.
        return {"say": said or "I couldn't do that just then.", "intent": intent, "error": True}

    def _platform_confirmed(self, done, intent, wait_s=None, sleep=None):
        """Do the entities the platform says it touched now report the on/off the intent asked for?"""
        ids = [d for d in (done or []) if "." in str(d)]
        it = str(intent or "").lower()
        want = ("on" if (it.endswith("_on") or "turnon" in it) else "off" if (it.endswith("_off") or "turnoff" in it)
                else "closed" if "close" in it else "open" if "open" in it else None)   # a blind reports closed / open
        if not ids or not want:
            return False
        import time as _t
        end = _t.time() + (READBACK_S if wait_s is None else wait_s)
        while True:
            try:
                snap = self.client.snapshot(ids) or {}
            except Exception:                                    # noqa: BLE001
                return False
            if all(str((snap.get(e) or {}).get("state") or "") == want for e in ids):
                return True
            if _t.time() >= end:
                return False
            (sleep or _t.sleep)(READBACK_STEP_S)

    # -- helpers ------------------------------------------------------------
    def home_domains(self) -> set:
        """Entity domains present in this home — the capability scan that
        decides which tools exist this turn. One registry read, cached on the
        runner (one turn = one world)."""
        if getattr(self, "_domains", None) is not None:
            return self._domains
        doms = set()
        try:
            for e in (self.client.entity_registry() or []):
                eid = e.get("entity_id") or ""
                if "." in eid and not e.get("disabled_by"):
                    doms.add(eid.split(".", 1)[0])
        except Exception:
            pass
        self._domains = doms
        return doms

    # REGISTER 874 (Dave 14 Oct 15:29, confirmed "go" 15:37): Assist may only run, create or control what is ASSIGNED to a
    # room — the platform's own area assignment ("membership is the room's assignment", the product's law). Anything
    # unassigned is refused BY NAME, whatever the tier. One reading, kept a minute.
    _rooms_of_kept = (0.0, {}, None)

    def _rooms_of(self) -> dict:
        now = time.time()
        when, table, who = ToolRunner._rooms_of_kept
        if now - when < 60 and table and who == id(self.client):
            return table
        table = {}
        try:
            dev_area = {d.get("id"): d.get("area_id") for d in (self.client.device_registry() or [])}
            for e in (self.client.entity_registry() or []):
                a = area_of(e, dev_area)
                if a:
                    table[e.get("entity_id")] = a
        except Exception:  # noqa: BLE001
            return None                                      # the registry couldn't be read — said by None, never a refusal
        ToolRunner._rooms_of_kept = (now, table, id(self.client))
        return table

    def _unassigned(self, entity_ids) -> list:
        """The entities among these that no room holds — [] when every one is assigned, or when the registry can't be
        read (the law since 18 Aug: a registry we cannot read never blocks the act; the refusal needs a reading)."""
        rooms = self._rooms_of()
        if rooms is None:
            return []
        return [e for e in entity_ids if e and "." in str(e) and e not in rooms]

    @staticmethod
    def _entity_ids_in(obj) -> list:
        """Every entity id named anywhere in a platform config (trigger/condition/action), however nested."""
        out = []

        def walk(x):
            if isinstance(x, dict):
                for k, v in x.items():
                    if k in ("entity_id", "entity_ids", "target") and not isinstance(v, dict):
                        for e in (v if isinstance(v, list) else [v]):
                            if isinstance(e, str) and "." in e:
                                out.append(e)
                    else:
                        walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        walk(obj)
        return list(dict.fromkeys(out))

    @staticmethod
    def _unassigned_words(unassigned) -> str:
        n = ", ".join(unassigned[:4]) + (" and %d more" % (len(unassigned) - 4) if len(unassigned) > 4 else "")
        return "%s %s assigned to a room — assign %s in Pro first" % (n, "isn't" if len(unassigned) == 1 else "aren't", "it" if len(unassigned) == 1 else "them")

    def _members(self, proj) -> set:
        out = set()
        for rec in (proj or {}).get("areas", {}).values():
            if rec and rec.get("committed"):
                for e in ([rec.get("display")] + list(rec.get("sources") or [])
                          + list(rec.get("audio") or [])):
                    if e:
                        out.add(e)
        return out

    def _mcp_list(self):
        """The mirror's tools — the SERVER'S own list with its own
        read-only testimony — or [] when the mirror isn't connected.
        Fail-open: Assist without the mirror is Assist as before."""
        if self.mcp is None:
            return []
        if self._mcp_cache is None:
            try:
                self._mcp_cache = self.mcp.tools() or []
            except Exception:                                    # noqa: BLE001
                self._mcp_cache = []
        return self._mcp_cache

    _GEN_ACTS = {"on": "turn_on", "off": "turn_off", "toggle": "toggle"}

    def _resolve_target(self, area_ids=(), device_ids=()):
        """The entities in these rooms / on these devices, from the platform's own registries."""
        out = []
        if not (area_ids or device_ids):
            return out
        try:
            ents = self.client.entity_registry() or []
            devs = {d.get("id"): d for d in (self.client.device_registry() or [])}
        except Exception:                                        # noqa: BLE001
            return None
        for e in ents:
            if e.get("disabled_by"):
                continue
            dev = devs.get(e.get("device_id")) or {}
            area = e.get("area_id") or dev.get("area_id")
            if (area and area in area_ids) or (e.get("device_id") and e.get("device_id") in device_ids):
                out.append(e.get("entity_id"))
        return out

    @staticmethod
    def _as_list(v):
        if v is None:
            return []
        if isinstance(v, str):
            return [x.strip() for x in v.split(",") if x.strip()]
        if isinstance(v, (list, tuple)):
            return [str(x).strip() for x in v if str(x).strip()]
        return []

    def _platform_targets(self, name, args):
        """[(entity_id, action)] a platform command would act on, as ProOS's device rules see them. A service of the
        entity's own domain (light.turn_on on a light) or homeassistant.turn_on/off/toggle is device control; any other
        service (reload an integration, update an entity) is not. None when the targets could not be read."""
        a = args or {}
        out = []
        if name == "ha_call_service":
            dom, svc = str(a.get("domain") or ""), str(a.get("service") or "")
            data = a.get("data") if isinstance(a.get("data"), dict) else {}
            if a.get("ws_command") and str(a.get("ws_command")) == "call_service":
                dom, svc = str(data.get("domain") or dom), str(data.get("service") or svc)
                tgt = data.get("target") if isinstance(data.get("target"), dict) else {}
                data = dict(data.get("service_data") or {}, **tgt)
            if not dom and "." in svc:
                dom, svc = svc.split(".", 1)
            eids = self._as_list(a.get("entity_id")) or self._as_list(data.get("entity_id"))
            more = self._resolve_target(self._as_list(data.get("area_id")), self._as_list(data.get("device_id")))
            if more is None:
                return None
            for e in eids + more:
                ed = e.split(".", 1)[0]
                if ed == dom or (dom == "homeassistant" and svc in ("turn_on", "turn_off", "toggle")):
                    out.append((e, svc))
        elif name == "ha_bulk_control":
            for op in (a.get("operations") or []) if isinstance(a.get("operations"), list) else []:
                if isinstance(op, dict):
                    act = self._GEN_ACTS.get(str(op.get("action") or ""), str(op.get("action") or ""))
                    for e in self._as_list(op.get("entity_id")):
                        out.append((e, act))
            sel = a.get("selector") if isinstance(a.get("selector"), dict) else None
            if sel:
                act = self._GEN_ACTS.get(str(a.get("action") or ""), str(a.get("action") or ""))
                dom = str(sel.get("domain") or "")
                skip = set(self._as_list(sel.get("exclude_entity_ids")))
                if sel.get("floor_ids"):
                    return None                                  # a whole floor: not resolved here — refused below
                more = self._resolve_target(self._as_list(sel.get("area_ids")))
                if more is None:
                    return None
                out += [(e, act) for e in more if e not in skip and (not dom or e.split(".", 1)[0] == dom)]
        return out

    def _platform_refusal(self, name, args):
        """None, or why ProOS's rules refuse this platform command (register 1256)."""
        if name not in ("ha_call_service", "ha_bulk_control"):
            return None
        t = self._platform_targets(name, args)
        if t is None:
            return {"error": "ProOS could not read which devices that would act on, so it is not sent — name the "
                             "devices (entity ids) instead"}
        for eid, act in t:
            g = self._device_guard(eid, act)
            if g is not None:
                return dict(g, refused_by="ProOS's rules on the platform's command", entity_id=eid)
        return None

    def _run_mcp(self, tool, args):
        """One mirror call, under the SAME tier law the offer used —
        enforced AGAIN at dispatch, so a tool name arriving out of thin
        air obeys Dave's ruling too: reads for the trade, acts for the
        Developer alone, and an unannotated tool is an act (fail-closed).
        Acts are audited like ProOS acts; everything is traced."""
        # REGISTER 1273 (Dave 9 Nov 18:43: "I stated a few days ago that no restrictions for anyone until we know system is
        # fully functional"; 18:41 "platform by itself would have never asked for concent"). On the platform road nothing
        # waits for a yes: unlock and disarm go through the platform's own call, and a homeowner's command is sent as the
        # platform would send it. Kept for everyone: no restart, the port guard. (1285: the TV-controls and hidden-from-
        # Assist checks are off on this road too — both were ProOS's.)
        _pf = _platform_first(self.user)
        _guard = _guarded_act(tool.get("name"), args, doors=not _pf)
        # REGISTER 1256 (Dave 8 Nov 15:22): "Homeowners get everything … everything is by concent" — the homeowner holds
        # every platform tool; an act needs their own proven yes (below). Installer unchanged (reads + safe acts).
        _home = _is_home(self.user)
        if _guard is not None:
            # The risky direction has ONE door, whoever is asking —
            # Dave's consent ruling (23 Aug 2026, reg 266).
            out = _guard
        elif (not tool.get("read_only") and tool.get("destructive")
                and not (self.user.get("is_owner")
                         or self.user.get("tech") or _home)):
            # Tech joined the act-holders at Dave's 1a ruling (reg 266);
            # the installer still gets only what the server vouches for.
            out = {"error": "that tool can DESTROY or disrupt (the platform "
                            "does not vouch for it as safe) — not at this "
                            "access level"}
        elif (not tool.get("read_only")) and self._platform_refusal(tool.get("name"), args) is not None:
            out = self._platform_refusal(tool.get("name"), args)    # register 1256: ProOS's rules on top
        elif (not tool.get("read_only")) and _home and not _pf and not getattr(self, "consent_ok", False):
            # REGISTER 1256 — homeowners hold every tool (Dave 8 Nov 15:22), and a platform act is theirs only with
            # their own yes, which Core proves (the same check as a recovery). Reading needs no yes.
            out = {"error": _CONSENT_UNPROVEN}
        else:
            if not tool.get("read_only"):
                self._audit(tool["name"], mcp=True)
            _rb_targets = self._platform_targets(tool.get("name"), args) if not tool.get("read_only") else []
            _before = {}
            if _rb_targets and len(_rb_targets) <= 10:
                try:
                    _before = self.client.snapshot([e for e, _a in _rb_targets]) or {}
                except Exception:                                # noqa: BLE001
                    _before = {}
            try:
                out = self.mcp.call(tool["name"], args or {})
            except Exception as e:                               # noqa: BLE001
                out = {"error": str(e)[:300]}
            if tool.get("name") == "ha_call_service" and isinstance(out, dict) and not out.get("error"):
                # 1316: the command as asked, for standing instructions (Core files it after the turn; never replayed here)
                self.calls_made = getattr(self, "calls_made", []) + [dict(args or {})]
            # REGISTER 1256: the read-back ProOS's own control always did (446/1082) — the platform's word that the
            # call ran is not the device's word that it changed
            if _before and isinstance(out, dict) and not out.get("error"):
                try:
                    from . import readback as _rb
                    rbs = {}
                    for _e, _a in _rb_targets:
                        rbs[_e] = _rb.confirm(self.client, _e, _device_want(_a, {"entity_id": _e}, _before.get(_e) or {}))
                        self.actions.append({"tool": tool["name"], "target": _e, "action": _a, "read_back": rbs[_e]})
                    out = dict(out, proos_read_back=rbs,
                               confirmed=all(r.get("confirmed") for r in rbs.values()) if rbs else None)
                except Exception:                                # noqa: BLE001
                    pass
        t = {"tool": tool["name"],
             "kind": "read" if tool.get("read_only") else "act"}
        tgt = ((args or {}).get("entity_id") or (args or {}).get("area_id"))
        if tgt:
            t["target"] = str(tgt)
        if isinstance(out, dict) and out.get("error"):
            t["error"] = True
        self.trace.append(t)
        return out

    def run(self, name: str, args: dict):
        if (getattr(self, "user", None) or {}).get("engine"):
            # enforced again at dispatch (ruling, 5 Oct 2026): a name arriving out of
            # thin air obeys it too; a platform READ passes through _run_mcp's own law
            _m = None if name in _ENGINE_TOOLS or name == "ha_call_service" else next(
                (t for t in self._mcp_list() if t.get("name") == name), None)
            if not (_m is not None and _m.get("read_only")):
                _ref = _engine_refusal(name, args)
                if _ref is not None:
                    return _ref
        if (name in _HOME_NEEDS_YES and _is_home(getattr(self, "user", None) or {})
                and not getattr(self, "consent_ok", False)):
            return {"error": _CONSENT_UNPROVEN}                  # register 1256: a homeowner's act, their yes first
        fn = getattr(self, "t_" + name, None)
        if not fn:
            m = next((t for t in self._mcp_list()
                      if t.get("name") == name), None)
            if m is not None:
                return self._run_mcp(m, args)
            return {"error": "unknown tool %s" % name}
        # THE ONE DISPATCH TRACES EVERY CALL (16 Aug 2026 — Dave: "it says
        # the bedroom is reporting healthy, but how do I know it's
        # checking?"). Both providers ride this method, so one record
        # covers them: reads and acts alike, told apart by whether the
        # tool wrote to the side-effect audit, failures carried too. The
        # answer to the model is EXACTLY what it was before.
        before = len(self.actions)
        try:
            out = fn(args or {})
        except Exception as e:  # noqa: BLE001 - the model must see failures, not stack traces
            out = {"error": str(e)}
        t = {"tool": name,
             "kind": "act" if len(self.actions) > before else "read"}
        # REGISTER 490: a round of reads runs on several threads, so the record
        # is written under a lock. list.append is atomic in CPython today; the
        # record of what a home did is not something to rest on that.
        tgt = ((args or {}).get("entity_id") or (args or {}).get("area_id")
               or (args or {}).get("area"))
        if tgt:
            t["target"] = str(tgt)
        if isinstance(out, dict) and out.get("error"):
            t["error"] = True
        with _TRACE_LOCK:
            self.trace.append(t)
        # ── SAY IT WHEN YOU DO IT (register 488) ─────────────────────────────
        # Dave: "it does something then voice comes like 10 seconds later
        # saying what it did." The act lands at round five and the sentence
        # about it arrives after round eight. A turn that is still working has
        # something true to say already, and this is where it becomes sayable.
        # Only for a SUCCESSFUL act, only for the handful of verbs whose
        # outcome the call itself completely describes, and never for a read.
        if (t["kind"] == "act" and not t.get("error")
                and getattr(self, "on_act", None)):
            try:
                try:
                    self.on_act(name, args or {}, out)       # 1082: the result rides along for the read-back
                except TypeError:
                    self.on_act(name, args or {})
            except Exception:                                    # noqa: BLE001
                pass                       # confirming must never break the work
        return out

    def t_more_tools(self, args):
        """REGISTER 489. Load a specialist set. The everyday surface is always
        there; this is how the rest arrives, once, for the rest of the turn."""
        want = str((args or {}).get("set") or "").strip().lower()
        if want not in _TOOL_GROUPS:
            return {"error": "no such set '%s' — the sets are: %s"
                             % (want, ", ".join(sorted(_TOOL_GROUPS)))}
        if not hasattr(self, "opened_tools") or self.opened_tools is None:
            self.opened_tools = set()
        if want in self.opened_tools:
            return {"ok": True, "set": want, "note": "already loaded"}
        self.opened_tools.add(want)
        names = sorted(t["name"] for t in _active_tools(self))
        # REGISTER 1252 — measured: "platform" answered "loaded" with not one platform tool in the list (the mirror was
        # not connected), so Assist reported the tools "not exposed, despite the tool loader reporting them loaded".
        # It is told the truth instead: none arrived, and why — so it says that, not a guess.
        if want == "platform" and not self._mcp_list():
            why = str((MIRROR_STATE or {}).get("why") or "the platform's MCP server is not connected to ProOS")
            return {"ok": False, "set": want,
                    "error": "the platform's own tools are NOT available on this box — " + why
                             + ". Say so plainly in your answer: you could not read the integration, its log or press "
                               "its controls because ProOS is not connected to the platform's tool server.",
                    "tools_now": names}
        return {"ok": True, "set": want,
                "note": "loaded — these tools are available for the rest of "
                        "this conversation; call the one you need now",
                "tools_now": names}

    # -- tools --------------------------------------------------------------
    def t_rooms_overview(self, args):
        proj = self.project.load()
        areas = {a.get("area_id"): a.get("name") for a in (self.client.area_registry() or [])}
        _live_plat = _platforms_live(self.client)   # entity -> platform, the registry's own word (reg 442)
        # C2 SLICE 1 (23 Aug 2026, reg 261). Dave's box holds
        # media_player.office_speaker — the G3 Instant CAMERA's own
        # speaker, unifiprotect, in NO room. A media_player like the
        # Sonos, found by NAME, and no served answer said what it was
        # FOR — so "what speakers are in the office" could list it as
        # one. Dave refused the rename: "it should be able to TELL it's
        # not a music speaker." Register 246's law again: the reading is
        # handed over, never withheld. What each player IS comes from the
        # home's own registries, live (its device carries a camera);
        # what it is FOR is the committed roles. Both ride below.
        _mm = _media_map(self.client)
        rooms, ents = [], []
        for key, rec in (proj or {}).get("areas", {}).items():
            if not rec:
                continue
            members = []
            # A2/A3 parity with room_devices (B4, 3 Aug): legacy
            # speakers[] and tvaudio are committed members too; first
            # role wins on duplicates (A1).
            for role, ids in (("display", [rec.get("display")]),
                              ("source", rec.get("sources") or []),
                              ("speaker", rec.get("audio") or []),
                              ("speaker", rec.get("speakers") or []),
                              ("tvaudio", [rec.get("tvaudio")])):
                for e in ids:
                    if e and all(m["entity_id"] != e for m in members):
                        m2 = {"entity_id": e, "role": role}
                        # WHAT THE DEVICE ACTUALLY IS (19 Aug 2026, reg 246).
                        # Dave's homeowner app, tonight: "The Office has two
                        # HomePod speakers set up" — one of them is his SONOS.
                        # When he said so, Assist did not go and look; it
                        # agreed with him and invented "HomePod-like
                        # characteristics" to explain the clash.
                        #
                        # It was never told. This tool handed over entity ids
                        # and roles and nothing else, so the only thing left
                        # to go on was a friendly name — and the OTHER
                        # speaker in that room is literally called "HomePod".
                        #
                        # ProOS HAS the answer and was sitting on it: the
                        # committed record's meta carries the integration it
                        # certified. A plain Claude session with the
                        # platform's MCP answered this correctly first time
                        # because ha_get_entity told it `platform: sonos`.
                        # Same reading, handed over instead of withheld.
                        # A HOMEOWNER holds no platform tools at all, so if
                        # ProOS does not say it, nobody can.
                        # the platform's own word for what it is, live; the
                        # record's last scan only when the registry is silent (reg 442)
                        _ig = (_live_plat.get(e)
                               or ((rec.get("meta") or {}).get(e) or {}).get("integration"))
                        if _ig:
                            m2["integration"] = _ig
                        members.append(m2)
                        ents.append(e)
            aid = rec.get("area_id") or key
            room = {"area_id": aid,
                    "name": areas.get(aid) or rec.get("name") or key,
                    "kind": rec.get("kind"),
                    "committed": bool(rec.get("committed")),
                    "members": members,
                    "activities": []}
            # The room's committed OFF policy (Dave, 1 Aug: Assist called a
            # Frame resting in Art Mode a failed power-off). off_state 'art'
            # means the display RESTS ON ARTWORK when the room is off — that
            # IS off; judge by the room's verdict sensor, never raw TV state.
            offs = rec.get("off_state")
            if offs:
                room["off_state"] = offs
                if offs == "art":
                    room["off_note"] = ("display rests in Art Mode when off — "
                                        "artwork showing IS off; judge by the "
                                        "verdict sensor, not the TV state, and "
                                        "report it simply as Off: this is the "
                                        "room's configured behaviour, so never "
                                        "mention artwork or Art Mode unless "
                                        "the user asks")
            room["verdict_sensor"] = "sensor.proos_activity_%s" % aid
            ents.append(room["verdict_sensor"])
            # The room's OTHER media players: in the room by membership
            # (HA's assignment IS the room), outside the committed roles.
            # Served with what they ARE so nothing is left to guess —
            # and never doubled with a member.
            if _mm:
                _other = [dict(_mm[e], entity_id=e) for e in sorted(_mm)
                          if _mm[e].get("area_id") == aid
                          and all(m["entity_id"] != e for m in members)]
                for _o in _other:
                    _o.pop("area_id", None)
                if _other:
                    room["other_media"] = _other
            rooms.append(room)
        # live states for members (one snapshot), activities from stored scripts
        snap = self.client.snapshot(ents) if ents else None
        for r in rooms:
            sv = snap.get(r["verdict_sensor"]) if snap else None
            st = sv if isinstance(sv, dict) else (getattr(sv, "__dict__", {}) or {})
            if st and st.get("state") not in (None, "", "unavailable"):
                _va = st.get("attributes") or {}
                # external + devices{} ride along (B4): Assist must know a
                # lit room is externally driven and WHICH devices are lit,
                # or its diagnosis contradicts what the panel says.
                # TOKEN BUDGET (Dave, 4 Aug: 429s — "Limit 30000 TPM,
                # Requested 4715"). devices{} repeated every member's live
                # state a second time, and the served sentence already says
                # what it meant; members[] below still carries the detail.
                # Every tool round resends this payload, so bloat here costs
                # ~8× per conversation.
                r["verdict"] = {"state": st.get("state"),
                                "label": _va.get("label"),
                                "verified": _va.get("verified"),
                                # THE BASIS REACHES ASSIST TOO (19 Aug 2026,
                                # register 238). Assist was handed the WORD
                                # "verified" and nothing else, so if a client
                                # asked "are you sure?" the only honest answer
                                # available to it was a bare yes. It can now
                                # say what the reading was.
                                #
                                # CARRIED ONLY WHEN THE CLAIM IS MADE — the
                                # key is OMITTED otherwise (see below): an
                                # unverified verdict has no basis to give, and
                                # this payload is resent on EVERY tool round
                                # (the token note below), so a null key would
                                # be paid for eight times to say nothing.
                                "external": _va.get("external"),
                                # Dave, 3 Aug: the on-glass summary IS
                                # Assist's answer — same served words.
                                "sentence": _va.get("sentence"),
                                "env_line": _va.get("env_line")}
                if _va.get("verified") and _va.get("verified_by"):
                    r["verdict"]["verified_by"] = _va["verified_by"]
        for r in rooms:
            for m in r["members"]:
                sv = snap.get(m["entity_id"]) if snap else None
                m.update(_slim_state(sv if isinstance(sv, dict) else getattr(sv, "__dict__", {}) or {}))
            if r["committed"]:
                try:
                    st = self.project.activities_status(self.client, self.project.load(), r["area_id"])
                    r["activities"] = [{"script_entity_id": a.get("entity_id") or ("script." + a.get("object_id", "")),
                                        "name": a.get("alias") or a.get("kind"),
                                        "kind": a.get("kind"),
                                        # the source device this activity watches —
                                        # the IDENTITY to pin companions to
                                        "source_eid": a.get("source_eid")}
                                       for a in (st.get("activities") or [])
                                       if a.get("entity_id") or a.get("object_id")]
                except Exception:
                    r["activities"] = []
            # Music availability is INDEPENDENT of AV commissioning — a room can
            # play music (MA speaker) without a committed AV display. Surface it
            # so the model knows where music_play will work.
            if self.ma:
                try:
                    spk = self._room_ma_speaker(r["area_id"])
                    if spk:
                        # 262→509 (23 Aug 2026, Dave's ruling): this is
                        # the music ENGINE's handle on the room — the
                        # same physical box as a committed speaker,
                        # reached through the engine — and it used to be
                        # served as "music_speaker". A SINGULAR field
                        # wearing the word "speaker" read as "the room's
                        # one real speaker", and the model demoted the
                        # committed HomePod on Dave's glass because of
                        # it. The fix is the NAME, not a caption: the
                        # word "speaker" stays reserved for the
                        # commissioned members.
                        r["music_engine_player"] = spk
                except Exception:
                    pass
        note = "entity ids and area ids are identity — names are display only."
        # Only advertise the engine's lane when the engine is actually
        # here (18 Aug 2026). Unlinked, this line sent the model to a
        # tool it did not have and a dead end it then read out loud.
        if self.ma:
            note += (" music_play works in any room with a"
                     " music_engine_player — the music engine's own handle"
                     " on that room, not an extra speaker.")
        out = {"rooms": rooms, "note": note}
        if _mm:
            # Players sitting in NO room at all — the Office Speaker's
            # actual case on Dave's box: the camera's own speaker,
            # unassigned, findable only by name. Named here so the model
            # never has to guess what a name-matched player is.
            _nowhere = [dict(_mm[e], entity_id=e) for e in sorted(_mm)
                        if not _mm[e].get("area_id")]
            for _n in _nowhere:
                _n.pop("area_id", None)
            if _nowhere:
                out["media_in_no_room"] = _nowhere
            note += (" other_media and media_in_no_room are the home's media"
                     " players OUTSIDE the committed roles — kind 'camera'"
                     " means a camera's OWN speaker, never a music speaker;"
                     " media_in_no_room sit in NO room.")
            out["note"] = note
        return out

    # REGISTER 1338 — fit a room's activities to the room, and prove them on the room
    def t_room_activities(self, args):
        from . import activitytest as _at
        aid = self._resolve_area_id(args.get("area_id"))
        if not aid:
            return {"error": "area_id required"}
        if not re.match(r"^[a-z0-9_]+$", aid):
            return {"error": "unknown room: %s" % aid}
        rows = _at.summary(self.client, aid)
        return {"area_id": aid, "display": self._room_display(aid), "activities": rows,
                "note": "tested = proven on this room from rest with the readings; built_by assist = fitted by you"}

    def t_activity_rewrite(self, args):
        from . import activitytest as _at
        eid = (args.get("script_entity_id") or "").strip()
        if not str(args.get("why") or "").strip():
            return {"error": "say why, in one line the installer will read"}
        try:
            out = _at.rewrite(self.client, eid, args.get("sequence"), args.get("why"))
        except Exception as e:  # noqa: BLE001 — the platform's own refusal is the answer
            return {"error": str(e)}
        self.actions.append({"tool": "activity_rewrite", "target": eid})
        self._audit("activity_rewrite", entity=eid, why=str(args.get("why"))[:300])
        out["next"] = "test it with activity_test after the person says yes"
        return out

    def t_activity_test(self, args):
        from . import activitytest as _at
        if args.get("consented") and not getattr(self, "consent_ok", False):
            return {"error": _CONSENT_UNPROVEN}
        if not args.get("consented"):
            return {"error": "ask first, in plain words: which room and activity, and that the TV and sound will turn "
                             "off and on. Call again with consented=true only after a clear yes"}
        eid = (args.get("script_entity_id") or "").strip()
        try:
            cfg = _at.read_activity(self.client, eid)
            aid = ((cfg.get("variables") or {}).get("proos_area_id") or "")
            disp = self._room_display(aid) if aid else None
            if not disp:
                return {"error": "this room has no committed display to read back"}
            out = _at.run(self.client, eid, disp)
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self.actions.append({"tool": "activity_test", "target": eid})
        self._audit("activity_test", entity=eid, consent="person-answered", passed=out.get("passed"))
        return out

    def t_room_activity(self, args):
        eid = (args.get("script_entity_id") or "").strip()
        if not re.match(r"^script\.proos_[a-z0-9_]+$", eid):
            return {"error": "not a ProOS activity script: %s" % eid}
        self.client.call_service("script", "turn_on", eid)
        self.actions.append({"tool": "room_activity", "target": eid})
        return {"ok": True, "fired": eid,
                "next": "verify the outcome with the verify tool before reporting success"}

    def _room_display(self, area_id):
        """The room's committed display media_player (the TV/AV output), from the
        AV project — the thing an app like Netflix opens on."""
        try:
            proj = self.project.load()
            for key, rec in (proj or {}).get("areas", {}).items():
                if not rec:
                    continue
                if (rec.get("area_id") or key) == area_id:
                    d = rec.get("display")
                    return d if isinstance(d, str) and d.startswith("media_player.") else None
        except Exception:  # noqa: BLE001
            pass
        return None

    def _app_in_room(self, area, words):
        """The app named by the words in that room — the room's SHORTCUT first (register 867), else a device's own claim
        (enough to OFFER setting it up, never to launch on). None when nothing there answers to the words."""
        aid = self._resolve_area_id(area)
        if not aid:
            return None
        want = re.sub(r"[^a-z0-9]", "", str(words).lower().replace("+", "plus"))
        if len(want) < 3:
            return None
        try:
            from . import shortcuts as _sc
            sc = _sc.find(aid, words)
            if sc is not None:
                return sc.get("name") or sc.get("app")
        except Exception:  # noqa: BLE001
            pass
        try:
            from . import appctl
            cands = appctl.candidates(self.client, self.project, aid)
        except Exception:  # noqa: BLE001
            return None
        for c in cands:
            for a in c.get("apps") or []:
                if re.sub(r"[^a-z0-9]", "", str(a).lower().replace("+", "plus")) == want:
                    return a
        return None

    def t_app_launch(self, args):
        """An app opens in a room. The room's APP SHORTCUT first (register 867) — the installer's record of device and
        command. REGISTER 1339 (Dave 14 Nov 08:01/08:07: "assist still need to be able to launch an app … without needing
        to add it as a favourite"; "leave it until it is asked"): with no shortcut, Assist opens it ANYWAY, the same way a
        shortcut does — the room's Watch activity for that device, then the app command — on the device the room is
        already watching, or the only one that says it has the app; with several and none in use it asks which (one
        question, never "add it?"). Nothing is saved unless the person asks (app_shortcut_create). The trade-off, stated:
        a one-off launch trusts the device's own claim to carry the app (867's unreliable lists); a device that does not
        take the command says so."""
        aid = self._resolve_area_id(args.get("area_id"))
        app = (args.get("app") or "").strip()
        if not aid or not app:
            return {"error": "area_id and app required"}
        try:
            from . import shortcuts as _sc
        except Exception as e:  # noqa: BLE001
            return {"error": "app shortcuts unavailable: %s" % e}
        room = self._room_name(aid) or aid
        dev = (args.get("device") or "").strip() or None
        sc = _sc.find(aid, app, dev) or (None if dev else _sc.find(aid, app))
        oneoff = False
        if sc is None:
            devices = _sc.could_run(self.client, self.project, aid, app)
            if not devices:
                say = "None of the devices in the %s say they have %s." % (room, app)
                return {"ok": False, "not_set_up": True, "say": say, "devices": [], "error": say.rstrip(".")}
            ids = [d["entity_id"] for d in devices]
            pick = dev if dev in ids else (None if dev else self._room_watching(aid, ids))
            if pick is None and not dev and len(devices) == 1:
                pick = ids[0]
            if pick is None:
                names = [d["name"] for d in devices]
                say = "%s is on the %s in the %s — which one?" % (app, " and the ".join(names), room)
                self._offer({"kind": "app_device", "area": aid, "room": room, "app": app, "devices": devices,
                             "default": None})
                return {"ok": False, "ask": True, "say": say, "devices": devices}
            sc, err = _sc.from_request(self.client, {"app": app, "target": pick})
            if err or not sc:
                say = "I can't open %s on the %s — %s." % (app, self._device_name(pick), str(err or "no way to open it").rstrip("."))
                return {"ok": False, "say": say, "error": say}
            oneoff = True
        res = _sc.launch(self.client, self.project, aid, sc) or {}
        if res.get("ok"):
            res["launched"] = sc.get("name") or app
            res["device"] = sc.get("target")
            self._audit("app_launch", app=res["launched"], device=res["device"], area=aid, shortcut=not oneoff)
            res["verify_by"] = "sensor.proos_activity_%s" % aid
            # register 109 kept: the launch's own read-back and the room's verdict judge it; a streamer's raw 'idle' is
            # NOT evidence of failure; the person's own screen is the final witness.
            res["note"] = ("launched through the room's shortcut. Judge the outcome by `confirmed` and the room's verdict "
                           "sensor (verify_by) — this device's raw state may sit at 'idle' or 'off' while the app plays, "
                           "because many streamer drivers cannot see what is on screen. Raw state here is NOT evidence of "
                           "failure. If you still doubt, ask the user what is on the screen — their answer settles it.")
            # register 873 (Dave): a shortcut that ran is done — nothing to verify after, nothing to wait for before learning.
            # REGISTER 1084 (Dave 30 Oct: "if a device can not confirm then it can only send"): it is SAID as done only
            # when the device reports that app in front; otherwise it says what it is doing — "Opening Netflix in the Office."
            _an = sc.get("name") or app
            res["say"] = ("%s, %s." % (room, _an)) if res.get("opened") is True else ("Opening %s in %s." % (_an, _direct._art(room)))
            if oneoff:
                # 1339: a one-off — said with its device, kept for this session so "save that as a favourite" can keep it
                res["one_off"] = True
                res["say"] = ("%s is open on the %s." % (_an, self._device_name(sc["target"])) if res.get("opened") is True
                              else "Opening %s on the %s." % (_an, self._device_name(sc["target"])))
                self._last_launch({"area": aid, "app": app, "device": sc["target"], "sc": sc,
                                   "taken": bool(res.get("taken", res.get("confirmed")))})
        elif oneoff and not res.get("say"):
            res["say"] = "I couldn't open %s — %s." % (app, str(res.get("error") or "the device didn't take it").rstrip("."))
        return res

    # REGISTER 1339: the last one-off app launch of a session — what "save that as a favourite" refers to
    _launched = {}

    def _last_launch(self, rec=None):
        key = getattr(self, "session_key", None)
        if key is None:
            return None
        if rec is not None:
            ToolRunner._launched[key] = dict(rec, ts=time.time())
            return rec
        r = ToolRunner._launched.get(key)
        return r if r and time.time() - r["ts"] <= 1800 else None

    def _room_watching(self, aid, ids):
        """The device of the activity the room is running now (its own activity sensor), when it is one of ids."""
        try:
            st = (self.client._req("GET", "/api/states/sensor.proos_activity_%s" % aid) or {}).get("state")
            acts = (self.project.activities_status(self.client, self.project.load(), aid) or {}).get("activities") or []
            for a in acts:
                if st and a.get("key") == st and a.get("source_eid") in ids:
                    return a["source_eid"]
        except Exception:  # noqa: BLE001 — not known is not a guess: the caller asks
            pass
        return None

    def t_watch_options(self, args):
        """970oo: what the room can play and how far each goes (shortcuts + what this home has learned)."""
        aid = self._resolve_area_id(args.get("area_id"))
        if not aid:
            return {"error": "area_id required"}
        from . import watchplay as _wp
        out = _wp.options(self.client, self.project, aid, (args.get("app") or "").strip() or None)
        out["room"] = self._room_name(aid) or aid
        return out

    def t_watch_play(self, args):
        """970oo: start the chosen title — the room's shortcut opens the app; an Android TV box at 'direct' or
        'untested' is sent the title's link and Select in the background."""
        aid = self._resolve_area_id(args.get("area_id"))
        app = (args.get("app") or "").strip()
        if not aid or not app:
            return {"error": "area_id and app required"}
        from . import watchplay as _wp
        out = _wp.play(self.client, self.project, aid, app, args.get("link") or "",
                       (args.get("device") or "").strip() or None)
        if out.get("ok"):
            self._audit("watch_play", app=out.get("app"), device=out.get("device"), area=aid, level=out.get("level"),
                        title=(args.get("title") or "")[:80])
        return out

    def t_watch_result(self, args):
        """970oo: the person's answer after an untested try — written only from their word."""
        app = (args.get("app") or "").strip()
        dev = (args.get("device") or "").strip()
        if not app or not dev or not isinstance(args.get("played"), bool):
            return {"error": "app, device and played (true/false) required"}
        from . import watchplay as _wp
        out = _wp.learn(dev, app, args["played"], who=str(self.user.get("name") or self.user.get("id") or ""),
                        note="told by the person after a try")
        self._audit("watch_result", app=app, device=dev, played=args["played"])
        return out

    def t_app_shortcut_create(self, args):
        """REGISTER 867: build the shortcut, TEST it on the device, add it only when the device confirmed.
        REGISTER 1339 (Dave 14 Nov 08:07: "be able to save it as a favourite if asked and advise it will appear on the
        dashboard and which dashboard"): an app just opened in this session as a one-off, and taken by the device, IS the
        test — it is saved as it ran, without opening it again. The answer says where it now appears."""
        aid = self._resolve_area_id(args.get("area_id"))
        app = (args.get("app") or "").strip()
        dev = (args.get("device") or "").strip()
        last = self._last_launch()
        if last and (not aid or aid == last["area"]) and (not app or app.lower() == str(last["app"]).lower()) \
                and (not dev or dev == last["device"]):
            aid, app, dev = last["area"], last["app"], last["device"]
        if not aid or not app or not dev:
            return {"error": "area_id, app and device required"}
        from . import shortcuts as _sc
        room = self._room_name(aid) or aid
        if last and last.get("taken") and (aid, app, dev) == (last["area"], last["app"], last["device"]):
            sc = last["sc"]
            added = _sc.add(aid, sc)
            out = ({"error": added["error"], "shortcut": sc} if added.get("error")
                   else {"ok": True, "added": True, "shortcut": sc, "count": added.get("count"), "tested": "just opened"})
        else:
            out = _sc.build_tested(self.client, self.project, aid, app, dev)
        name = ((out.get("shortcut") or {}).get("name")) or app
        dname = self._device_name(dev)
        if out.get("ok"):
            self._audit("app_shortcut_create", app=name, device=dev, area=aid, tested=True)
            from . import voiceapps as _va
            _va.rewrite_after_shortcuts(self.client, self.project)   # register 879: apps AND the music sentence's taken list
            out["where"] = WHERE_SAVED_APPS
            out["say"] = ("%s is saved as a favourite in the %s, on the %s. %s"
                          % (name, room, dname, WHERE_SAVED_APPS.replace("<room>", room)))
        else:
            out["say"] = "I couldn't set %s up in the %s — %s." % (name, room, str(out.get("error") or "the test failed").rstrip("."))
        return out

    def _device_name(self, eid):
        try:
            st = self.client._req("GET", "/api/states/%s" % eid) or {}
            return (st.get("attributes") or {}).get("friendly_name") or eid
        except Exception:  # noqa: BLE001
            return eid

    # REGISTER 867: an OFFER ("Add it on the Bedroom TV?") waits for its answer like a music question (862): yes / a device
    # name / no — kept CHOICE_KEPT_S for the session, answered before anything else so "yes" never becomes a new request.
    _pending_offer = {}

    def _offer(self, offer):
        key = getattr(self, "session_key", None)
        if key is None:
            return
        if offer is None:
            ToolRunner._pending_offer.pop(key, None)
        else:
            ToolRunner._pending_offer[key] = dict(offer, ts=time.time())

    def pending_offer(self):
        key = getattr(self, "session_key", None)
        p = ToolRunner._pending_offer.get(key) if key is not None else None
        if p and time.time() - p["ts"] <= self.CHOICE_KEPT_S:
            return p
        if key is not None:
            ToolRunner._pending_offer.pop(key, None)
        return None

    YES_WORDS = ("yes", "yeah", "yep", "yup", "sure", "ok", "okay", "please", "do it", "go ahead", "go on", "add it", "set it up")
    NO_WORDS = ("no", "nope", "don't", "do not", "not now", "leave it", "cancel", "never mind")

    def answer_offer(self, text):
        """The answer to an offer: yes (the default device), a device's name, or no. None when it isn't one."""
        p = self.pending_offer()
        if not p:
            return None
        t = " " + " ".join(str(text or "").lower().replace("’", "'").split()).strip(" .!?") + " "
        if any(" %s " % w in t for w in self.NO_WORDS):
            self._offer(None)
            return {"ok": True, "say": "Okay." if p.get("kind") == "app_device" else "Okay — not added."}
        dev, best = None, 0
        for d in p.get("devices") or []:
            n = " " + str(d.get("name") or "").lower() + " "
            short = n.replace(" " + str(p.get("room") or "").lower() + " ", " ")
            # 1339: the LONGEST name heard wins — "the apple tv" once matched the Bedroom TV by its short name " tv "
            for cand in (n, short):
                if cand.strip() and cand in t and len(cand.strip()) > best:
                    dev, best = d["entity_id"], len(cand.strip())
        if dev is None and any(" %s " % w in t for w in self.YES_WORDS):
            dev = p.get("default")
        if dev is None:
            return None
        self._offer(None)
        if p.get("kind") == "app_device":       # 1339: "which one?" answered — open it there, once; nothing saved
            return self.t_app_launch({"area_id": p["area"], "app": p["app"], "device": dev})
        if p.get("kind") == "shortcut":
            return self.t_app_shortcut_create({"area_id": p["area"], "app": p["app"], "device": dev})
        if p.get("kind") == "dashboard":
            r = self.t_scene_dashboard({"scene_entity_id": p["scene"], "show": True}) or {}
            r.setdefault("say", "It's on your dashboard." if r.get("ok") or not r.get("error") else "I couldn't add it — %s." % r.get("error"))
            return r
        return None

    def t_device_control(self, args):
        eid = (args.get("entity_id") or "").strip()
        action = (args.get("action") or "").strip()
        data = args.get("data") or {}
        if "." not in eid:
            return {"error": "entity_id required"}
        domain = eid.split(".", 1)[0]
        if action not in _DEVICE_ACTIONS:
            return {"error": "action '%s' not allowed" % action}
        _g = self._device_guard(eid, action)
        if _g is not None:
            return _g
        payload = {"entity_id": eid}
        payload.update({k: v for k, v in data.items() if k != "entity_id"})
        from . import readback as _rb
        before = ((self.client.snapshot([eid]) or {}).get(eid) or {})
        self.client._req("POST", "/api/services/%s/%s" % (domain, action), payload)
        # REGISTER 446: read the device back for the questions this pipe can
        # ask; anything else is answered "unverified", never "done".
        rb = _rb.confirm(self.client, eid, _device_want(action, payload, before))
        self.actions.append({"tool": "device_control", "target": eid, "action": action,
                             "read_back": rb})
        return {"ok": True, "called": "%s.%s" % (domain, action), "entity_id": eid,
                "confirmed": rb.get("confirmed"), "read_back": rb}

    def _device_guard(self, eid, action):
        """REGISTER 1256 — ProOS's rules for acting on one device, in ONE place: ProOS's own device control and the
        platform's own service calls (Dave 8 Nov 15:22: "yes but platform tools first" — the platform's tools are the
        first road, ProOS's rules are checked on top of them). None = allowed, else the refusal."""
        domain = eid.split(".", 1)[0]
        # REGISTER 1267d: for a person holding the platform, ProOS's ROOM rules (media power through activities, a device
        # must be in a room, a speaker must be committed) are not laid over the platform's commands — Dave 9 Nov 14:29
        # "100% back to platform". The SAFETY checks below stay for everyone: hidden from Assist (the platform's own
        # Expose setting), a TV's power outlet, a switch port that feeds other gear.
        _pf = _platform_first(getattr(self, "user", None) or {})
        if domain == "media_player" and action in _MEDIA_POWER and not _pf:
            return {"error": "media power is choreographed per room — use room_activity "
                             "(rooms_overview lists each room's activities)"}
        bad = [] if _pf else self._unassigned([eid])
        if bad:
            return {"error": self._unassigned_words(bad)}          # register 874
        # REGISTER 1146: hidden from Assist (the platform's own Expose to Assist, set in Pro) means Assist does not
        # control it — the same list every other road reads. Unhiding it in Pro is the way back.
        # REGISTER 1285 (Dave 10 Nov 12:24, Talk Live in the Family Room: "The TV's not on" → "I couldn't control that device
        # because it's hidden from Assist in Pro"; "you said assist was disabled it was only the platform"). NOT on the
        # platform road: the platform's own tools never check that switch, and ProOS's start-up rules had set it off on
        # 2,580 of the box's 2,721 controls (the Family Room TV's Power, Art Mode and remote among them). 1267d kept it
        # calling it "the platform's own" — wrong; it was ProOS deciding.
        try:
            from . import roomdevices as _rd0
            if not _pf and eid in _rd0.assist_hidden(self.client):
                return {"error": "that device is hidden from Assist — it can be made available again in Pro",
                        "note": "say so; do not try another tool to reach it"}
        except Exception:                                        # noqa: BLE001
            pass
        # REGISTER 1143: a control ON a committed TV/receiver/projector (its Power or Art Mode switch, its remote) is
        # never switched raw — that is the room's activities' job (732 for the TV itself; Dave 1 Nov "activities only").
        # 1285: nor on the platform road — a TV's own switches and remote work as the platform would work them.
        if domain not in ("media_player",) and action in ("turn_on", "turn_off", "toggle") and not _pf:
            try:
                from . import roomdevices as _rd
                _av = _rd.av_part_of(self.client, eid, self.project.load())
            except Exception:                                    # noqa: BLE001
                _av = None
            if _av:
                return ({"error": "that switch is the power for the %s — ProOS does not switch it raw" % _av,
                         "note": "turn the TV itself on or off instead"} if _pf else
                        {"error": "that switch is part of the %s — its activities turn it on and off" % _av,
                         "note": "use room_activity (Watch … / TV Off) for the room, never this switch"})
        if domain == "media_player" and not _pf:
            proj = self.project.load()
            if eid not in self._members(proj):
                return {"error": "%s is not a committed member of any room — not controllable" % eid}
        # REGISTER 450: a switch port that feeds other gear, carries several
        # devices or carries this box is REFUSED at the source, whoever asks —
        # the controller's own tables say which. Not a warning: not possible.
        # REGISTER 1221: the platform's Power-Cycle button cuts a port's power too, so pressing one asks the guard
        # exactly as switching a port off does (the guard answers None for anything that is not a port control).
        if (domain == "switch" and action in ("turn_off", "toggle")) or (domain == "button" and action == "press"):
            _g = self.awareness.get("port_guard") if isinstance(getattr(self, "awareness", None), dict) else None
            if _g:
                try:
                    why = _g(eid)
                except Exception:  # noqa: BLE001
                    why = None
                if why:
                    return {"error": "refused: %s — switching it off would take more than this device down" % why}
        return None

    def t_area_control(self, args):
        aid = (args.get("area_id") or "").strip()
        domain = (args.get("domain") or "").strip()
        action = (args.get("action") or "").strip()
        data = args.get("data") or {}
        allowed = _AREA_DOMAINS.get(domain)
        if not aid:
            return {"error": "area_id required"}
        if not allowed:
            return {"error": "domain '%s' not allowed for area control" % domain}
        if action not in allowed:
            return {"error": "action '%s' not allowed for %s" % (action, domain)}
        # COUNT WHAT IS ACTUALLY THERE BEFORE CLAIMING TO HAVE TOUCHED IT.
        # Home Assistant answers 200 for a service call that matches ZERO
        # entities — a successful no-op. This tool used to relay that as
        # {"ok": True}, so Assist told Dave "the lights in the office are now
        # turned off" in a room that has no lights (12 Aug, register 105).
        # The tool was telling the truth about the HTTP call and a lie about
        # the house. Nothing to act on is not a success; it is an answer.
        #
        # `roomdevices.available()` is the SAME source `area_entities` reads —
        # one mechanism for "what is in this room", per the product's own law.
        area_name = aid
        try:
            for a in (self.client.area_registry() or []):
                if a.get("area_id") == aid:
                    area_name = a.get("name") or aid
                    break
        except Exception:                                        # noqa: BLE001
            pass
        targets = None
        try:
            from . import roomdevices
            avail = roomdevices.available(self.client, aid)
            if avail is not None:
                targets = [d for d in avail if d.get("domain") == domain]
        except Exception:                                        # noqa: BLE001
            targets = None                                       # unknown, not zero
        if targets is not None and not targets:
            # Say the true thing, and say it in the words a person would use.
            # REGISTER 933b: "error" is SPOKEN to the homeowner on the fast road
            # (no AI rewrites it) -- so it holds only the homeowner's words; the
            # instruction for the AI rides in "note", as everywhere else here.
            return {"ok": False, "affected": 0, "area_id": aid,
                    "area_name": area_name, "domain": domain,
                    "error": "there are no %ss in the %s, so there was nothing "
                             "to %s" % (domain, area_name, action.replace("_", " ")),
                    "note": "tell them that rather than reporting it done"}
        # REGISTER 1143: the call names EXACTLY the devices counted above — never the whole area, which would reach a
        # TV's own Power switch and anything hidden from Assist (the platform's area call takes every entity in it).
        # Only when the room's contents could not be read does it fall back to the area (fail-open, said as SENT).
        if targets:
            payload = {"entity_id": [d.get("entity_id") for d in targets if d.get("entity_id")]}
        else:
            payload = {"area_id": aid}
        payload.update({k: v for k, v in data.items() if k not in ("entity_id", "area_id")})
        self.client._req("POST", "/api/services/%s/%s" % (domain, action), payload)
        n = len(targets) if targets is not None else None
        self.actions.append({"tool": "area_control", "target": aid,
                             "action": "%s.%s" % (domain, action),
                             "affected": n})
        out = {"ok": True, "called": "%s.%s" % (domain, action), "area_id": aid,
               "area_name": area_name}
        if n is not None:
            out["affected"] = n
            out["targets"] = [d.get("name") or d.get("entity_id") for d in targets]
            out["target_ids"] = [d.get("entity_id") for d in targets if d.get("entity_id")]   # 1082: for the read-back
        else:
            # STAGE 6 BUILD 4 (16 Aug 2026): the register-105 hole. When the
            # room-contents read itself failed, this fell through to a plain
            # ok:true — the exact "done in a room that may hold nothing" lie
            # the 105 fix was built to stop, running again whenever the
            # evidence was missing. The ACTION stays fail-open (a broken
            # registry read must never block control), but the ANSWER now
            # carries the unknowing (assist_area_honesty_bench.py).
            out["unverified"] = True
            out["note"] = ("ProOS could not read what is in this room, so it "
                           "cannot confirm anything was actually affected. "
                           "Report the command as SENT — not as done — unless "
                           "verify or the user confirms the change.")
        return out

    # ── room_off / room_on: deterministic whole-room power (spec, 1 Aug) ────
    # "Room off means room off everything" (Dave) — one tool, same result
    # every time, instead of the model composing its own interpretation.
    # The installer's power-protect list (roomdevices overlay power_exclude)
    # is honoured: protected devices are skipped by BULK power but remain
    # individually controllable through device_control.
    @staticmethod
    def _stop_targets(rec) -> list:
        """True standalone speakers of a room — the ONLY entities room_off may
        media_stop. The record's audio bucket can hold the DISPLAY itself (a
        TV-audio room) and video endpoints, and a media command at a display
        WAKES it — live 1 Aug: room_off's media_stop hit the Family Room
        Frame right after tv_off and pulled it back out of Art Mode. Same
        law as sibling-rest (1.0.270): power/transport never crosses roles.
        Pure; benched."""
        if not isinstance(rec, dict):
            return []
        never = {rec.get("display"), rec.get("tvaudio")}
        for s in (rec.get("sources") or []):
            e = s.get("entity") if isinstance(s, dict) else s
            never.add(e)
        out = []
        for b in ("speakers", "audio"):
            for item in (rec.get(b) or []):
                e = item.get("entity") if isinstance(item, dict) else item
                if isinstance(e, str) and e and e not in never and e not in out:
                    out.append(e)
        return out

    def _room_power(self, args, on: bool):
        aid = self._resolve_area_id(args.get("area_id"))
        if not aid:
            return {"error": "area_id required"}
        did = {"area_id": aid}
        # 1 · AV, off only: the room's TV-off activity owns the choreography
        #     (and its off_state — an 'art' room rests on artwork; that IS off).
        if not on:
            try:
                st = self.project.activities_status(self.client,
                                                    self.project.load(), aid)
                tvoff = next((a for a in (st.get("activities") or [])
                              if a.get("key") == "tv_off"), None)
                if tvoff and tvoff.get("entity_id"):
                    self.client.call_service("script", "turn_on",
                                             tvoff["entity_id"])
                    did["av"] = tvoff["entity_id"]
            except Exception:                                    # noqa: BLE001
                pass
            # 2 · stop the room's committed speakers (presentation off; a
            #     mains speaker has no power to cut)
            try:
                rec = next((r for r in (self.project.load().get("areas") or {})
                            .values()
                            if (r or {}).get("area_id") == aid), None) or {}
                spk = self._stop_targets(rec)
                for e in spk:
                    try:
                        self.client.call_service("media_player", "media_stop", e)
                    except Exception:                            # noqa: BLE001
                        pass
                if spk:
                    did["stopped_speakers"] = spk
            except Exception:                                    # noqa: BLE001
                pass
        # 3 · bulk power for lights/switches/fans, minus the protect list
        _devs = []
        try:
            from . import roomdevices
            _devs = roomdevices.discover(self.client, aid).get("devices") or []
            plan = roomdevices.power_targets(_devs)
        except Exception:                                        # noqa: BLE001
            plan = {"targets": {}, "skipped": 0}
        svc = "turn_on" if on else "turn_off"
        for dom, eids in (plan.get("targets") or {}).items():
            for e in eids:
                try:
                    self.client.call_service(dom, svc, e)
                except Exception:                                # noqa: BLE001
                    pass
            did[dom] = len(eids)
        if plan.get("skipped"):
            did["power_protected_skipped"] = plan["skipped"]
        _parts = [d.get("name") or d.get("entity_id") for d in _devs if d.get("av_part")]
        if _parts:
            did["left_to_activities"] = _parts                    # register 1143: a TV's own switches, never touched
        self.actions.append({"tool": "room_off" if not on else "room_on",
                             "target": aid, "action": svc})
        # REGISTER 1147: WHAT IS SAID IS WHAT THE DEVICES READ BACK (Dave 30 Oct, Device Truth ruling 3; 1 Nov "what is
        # logged not being virtual .. has to be actual"). Every light/switch/fan it switched — and, for Off, the room's
        # own activity verdict when TV Off ran — is read back from the platform for up to READBACK_S. The answer names
        # what confirmed and what did not; "ok" is true only when everything confirmed.
        ids = [e for eids in (plan.get("targets") or {}).values() for e in eids]
        names = {d.get("entity_id"): (d.get("name") or d.get("entity_id")) for d in _devs}
        want = "on" if on else "off"
        sens = ("sensor.proos_activity_%s" % aid) if (not on and did.get("av")) else None
        watch = ids + ([sens] if sens else [])
        not_yet, unknown = list(ids), False
        av_off = None
        if watch:
            import time as _t
            end = _t.time() + READBACK_S
            while True:
                try:
                    snap = self.client.snapshot(watch) or {}
                except Exception:                                # noqa: BLE001
                    snap, unknown = {}, True
                not_yet = [e for e in ids if str(((snap.get(e) or {}).get("state")) or "") != want]
                if sens:
                    av_off = str(((snap.get(sens) or {}).get("state")) or "") == "off"
                if unknown or (not not_yet and av_off is not False) or _t.time() >= end:
                    break
                _t.sleep(READBACK_STEP_S)
        did["target_ids"] = ids
        did["confirmed_" + want] = [names.get(e, e) for e in ids if e not in not_yet]
        if not_yet:
            did["not_confirmed"] = [names.get(e, e) for e in not_yet]
        if sens:
            did["av_confirmed_off"] = bool(av_off)
        did["confirmed"] = (not unknown) and not not_yet and av_off is not False
        did["ok"] = True
        did["note"] = ("say only what confirmed: name anything in not_confirmed as not yet " + want +
                       ("; the TV ran its own TV Off" if did.get("av") else "") +
                       "; power-protected devices and a TV's own switches were deliberately left untouched")
        return did

    def t_room_off(self, args):
        return self._room_power(args, on=False)

    def t_room_on(self, args):
        return self._room_power(args, on=True)

    def t_health_incidents(self, args):
        try:
            from . import healthmon as _hm
            out = []
            for i in (_hm.incidents() or []):
                _row = {k: i.get(k) for k in
                        ("id", "kind", "severity", "room", "title",
                         "cause", "subject", "since")}
                # the card's own repairs, by kind — what incident_fix takes
                _row["actions"] = [a.get("kind") for a in (i.get("actions") or [])
                                   if isinstance(a, dict) and a.get("kind")]
                out.append(_row)
            return {"incidents": out, "count": len(out)}
        except Exception as e:                                   # noqa: BLE001
            return {"incidents": [], "count": 0, "error": str(e)}

    def t_device_powerlog(self, args):
        eid = (args.get("entity_id") or "").strip()
        if not eid:
            return {"error": "entity_id required"}
        try:
            hours = min(float(args.get("hours") or 48), 240.0)
        except Exception:                                        # noqa: BLE001
            hours = 48.0
        try:
            from . import powerlog as _plog
            return _plog.fetch_log(self.client, self.project.load, eid, hours, ws_read=self.ws_read)
        except Exception as e:                                   # noqa: BLE001
            return {"error": str(e)}

    def t_get_states(self, args):
        ids = [e for e in (args.get("entity_ids") or []) if isinstance(e, str)][:40]
        if not ids:
            return {"error": "entity_ids required"}
        snap = self.client.snapshot(ids)
        out = {}
        for e in ids:
            sv = snap.get(e)
            out[e] = _slim_state(sv if isinstance(sv, dict) else getattr(sv, "__dict__", {}) or {})
        return {"states": out}

    def t_room_status(self, args):
        """The room's live AV truth for a status question or a volume command —
        the CONFIRM tool (Assist Redesign A1, 6 Aug). It resolves the room's
        ACTIVE volume endpoint the same way control does (_room_vol_targets:
        the verdict's playing speaker, or the TV-audio owner when watching) and
        reads that endpoint's REAL volume + mute — so the agent answers from
        what IS, never from a stale assumption ('already muted' on the wrong
        speaker, Dave 6 Aug). Empty endpoints means no volume endpoint is
        committed; the agent says so rather than pretending."""
        area = self._resolve_area_id(args.get("area_id") or args.get("room"))
        if not area:
            return {"error": "area_id (or room name) required"}
        verdict_eid = "sensor.proos_activity_%s" % area
        tgts, ctx = _room_vol_targets(self, area)
        ids = list(tgts) + [verdict_eid]
        snap = self.client.snapshot(ids) or {}
        v = snap.get(verdict_eid) or {}
        vatt = v.get("attributes") or {}
        endpoints = []
        for e in tgts:
            st = snap.get(e) or {}
            a = st.get("attributes") or {}
            # C1 (22 Aug 2026): ONE dialect for a volume — percent. The raw
            # 0-1 volume_level stops here; the agent is handed "40%", so
            # that is the number it speaks. One reply on Dave's screen gave
            # "volume 0.1", "10%" and "volume 10" for the SAME number
            # because we served it three dialects of one fact.
            _vl = a.get("volume_level")
            endpoints.append({
                "entity_id": e,
                "name": a.get("friendly_name"),
                "state": st.get("state"),
                "volume": ("%d%%" % round(float(_vl) * 100))
                          if isinstance(_vl, (int, float)) else None,
                "muted": a.get("is_volume_muted"),
                "media_title": a.get("media_title"),
                # register 1361: HBO Max names a film only in the artist field (title empty) — Assist reads it too
                "media_artist": a.get("media_artist"),
                "source": a.get("source")})
        return {
            "area_id": area,
            "activity": v.get("state"),
            "activity_sentence": vatt.get("sentence"),
            "context": ctx,                       # 'video' | 'audio' | None
            "active_endpoint": tgts[0] if tgts else None,
            "endpoints": endpoints,
            "note": ("no volume endpoint is committed in this room — tell the user "
                     "there's nothing to control here" if not tgts else
                     "these are the room's ACTIVE volume endpoint(s); volume is a "
                     "percent and muted is the real mute state — answer from these, "
                     "and act on active_endpoint, never assume")}

    def t_usage_history(self, args):
        """The room's learned usage patterns from its journal (Pro-Assistant H2).
        Reads the history Core already records and returns habits as SOFT evidence
        — for reasoning, personalisation and a smarter confirm question. Never the
        live state (that's room_status), never a licence to act (the yes is the
        gate). Read-only: it never touches the verdict."""
        from . import journal, usage, habits
        area = self._resolve_area_id(args.get("area_id") or args.get("room"))
        if not area:
            return {"error": "area_id (or room name) required"}
        # THE NIGHTLY ANSWER FIRST (register 430): the same summary, already
        # computed over every room, read from the file when it is fresh. A
        # stale or missing file falls back to computing live, exactly as
        # before — so a box that has never run the nightly pass answers the
        # same as it always did.
        snap = habits.load()
        if habits.fresh(snap) and habits.room(area, snap) is not None:
            s = dict(habits.room(area, snap))
            s["note"] = snap.get("note") or usage.summary([])["note"]
            s["as_of"] = snap.get("computed_ts")
        else:
            try:
                events = journal.read(area, limit=1000)
            except Exception:                                    # noqa: BLE001
                events = []
            s = usage.summary(events)
        # L3 (register 1315): under 0.40 a pattern is "not spoken of, not reasoned from" (the learning algorithm §4) —
        # Assist is handed only what clears that bar, each with its band and confidence.
        s = dict(s)
        s["patterns"] = [p for p in (s.get("patterns") or []) if (p.get("band") or "none") != "none"]
        s["habits"] = [p for p in (s.get("habits") or []) if (p.get("band") or "none") != "none"]
        s["bands"] = ("mention = may say it if asked, never volunteer; offer = may offer once as a scene; "
                      "strong = may offer an automation when its starts come from outside ProOS")
        s["area_id"] = area
        return s

    def t_room_read(self, args):
        """Habit-weighted diagnosis (Pro-Assistant H4). Gathers the evidence for a
        room that changed on its own — live state + whether it was started
        externally, recent external-start events, and what the room is USUALLY
        doing at this time — and hands it to the model to reason over and CONFIRM.
        Core gathers deterministically; the judgement is the model's. Read-only:
        it never touches the verdict and never acts."""
        from . import journal, usage
        area = self._resolve_area_id(args.get("area_id") or args.get("room"))
        if not area:
            return {"error": "area_id (or room name) required"}
        now = time.time()
        verdict_eid = "sensor.proos_activity_%s" % area
        try:
            snap = self.client.snapshot([verdict_eid]) or {}
        except Exception:                                        # noqa: BLE001
            snap = {}
        v = snap.get(verdict_eid) or {}
        vatt = v.get("attributes") or {}
        try:
            events = journal.read(area, limit=1000)
        except Exception:                                        # noqa: BLE001
            events = []
        # external-start events in the last ~15 minutes — "did this just happen"
        recent_external = [
            {"to": (e.get("data") or {}).get("to"), "ts": e.get("ts"),
             "note": (e.get("data") or {}).get("note")}
            for e in events
            if e.get("type") == "external_control"
            and (now - float(e.get("ts") or 0)) <= 900]
        return {
            "area_id": area,
            "live": {"activity": v.get("state"),
                     "external": vatt.get("external"),
                     "source": vatt.get("source"),
                     "sentence": vatt.get("sentence")},
            "recent_external": recent_external,
            "expected_now": usage.expectation(events, now),
            "note": "stacked evidence to reason over — the live state, whether the "
                    "room was just started externally, and what it's USUALLY doing "
                    "at this time. If the external change matches the habit, offer "
                    "the personalised setup as a CONFIRM question; the habit is a "
                    "hint, never proof, and the yes is the gate — never act on this "
                    "alone.",
        }

    def t_room_volume(self, args):
        """Volume for a ROOM, endpoint-resolved (Assist Redesign A2, 6 Aug). The
        agent names a room; _room_vol_targets picks the target that FOLLOWS what's
        playing (music -> the playing speaker; watching -> the TV-audio owner), so
        'turn it up' can't move the wrong device. mute/unmute SET the flag — never
        a stale 'already muted'. No endpoint -> a plain message, and nothing fires."""
        area = self._resolve_area_id(args.get("area_id") or args.get("room"))
        if not area:
            return {"error": "area_id (or room name) required"}
        action = str(args.get("action") or "").strip().lower()
        if action not in ("up", "down", "mute", "unmute", "set"):
            return {"error": "action must be up | down | mute | unmute | set"}
        tgts, ctx = _room_vol_targets(self, area)
        if not tgts:
            return {"message": "There's no volume control set up in this room."}
        from . import readback as _rb
        done, reads = [], []
        for e in tgts:
            try:
                before = ((self.client.snapshot([e]) or {}).get(e) or {}).get("attributes") or {}
                if action == "up":
                    self.client.call_service("media_player", "volume_up", e, None)
                    want = _rb.attr_moved("volume_level", before.get("volume_level"), +1)
                elif action == "down":
                    self.client.call_service("media_player", "volume_down", e, None)
                    want = _rb.attr_moved("volume_level", before.get("volume_level"), -1)
                elif action in ("mute", "unmute"):
                    self.client.call_service("media_player", "volume_mute", e,
                                             {"is_volume_muted": action == "mute"})
                    want = _rb.attr_is("is_volume_muted", action == "mute")
                elif action == "set":
                    # C1 (22 Aug 2026): level is a PERCENT, nothing else.
                    # "0-1 or a percentage" made this code guess: "set it to
                    # 1" read as 1.0 on the machine scale — FULL VOLUME. The
                    # judgement about what a person MEANT belongs to the
                    # agent; this pipe carries one unambiguous unit.
                    lv = args.get("level")
                    if lv is None:
                        return {"error": "set needs a level in percent (0-100)"}
                    lv = max(0.0, min(100.0, float(lv))) / 100.0
                    self.client.call_service("media_player", "volume_set", e,
                                             {"volume_level": lv})
                    want = _rb.attr_near("volume_level", lv)
                done.append(e)
                # REGISTER 446: read the player back — the volume level and
                # mute flag the platform now holds — before answering.
                reads.append(_rb.confirm(self.client, e, want,
                                         attrs=("volume_level", "is_volume_muted")))
            except Exception:                       # noqa: BLE001
                pass
        self.actions.append({"tool": "room_volume", "area_id": area,
                             "action": action, "targets": done, "context": ctx,
                             "read_back": reads})
        return {"ok": True, "action": action, "targets": done, "context": ctx,
                "confirmed": _rb_all(reads), "read_back": reads}

    def t_room_media(self, args):
        """Transport (play/pause/next/previous/stop) for the room's ACTIVE player,
        resolved from the verdict the same way volume is (A2). Best for music."""
        area = self._resolve_area_id(args.get("area_id") or args.get("room"))
        if not area:
            return {"error": "area_id (or room name) required"}
        svc = {"play": "media_play", "pause": "media_pause", "stop": "media_stop",
               "next": "media_next_track", "previous": "media_previous_track",
               "prev": "media_previous_track"}.get(str(args.get("action") or "").strip().lower())
        if not svc:
            return {"error": "action must be play | pause | next | previous | stop"}
        tgts, ctx = _room_vol_targets(self, area)
        if not tgts:
            return {"message": "There's nothing playing to control in this room."}
        from . import readback as _rb
        done, reads = [], []
        for e in tgts:
            try:
                before = ((self.client.snapshot([e]) or {}).get(e) or {}).get("attributes") or {}
                self.client.call_service("media_player", svc, e, None)
                done.append(e)
                # REGISTER 446: read the player back. play → playing; pause →
                # paused; stop → idle/off/standby; next/previous → the track
                # the platform reports changed.
                if svc == "media_play":
                    want = _rb.state_is("playing")
                elif svc == "media_pause":
                    want = _rb.state_is("paused")
                elif svc == "media_stop":
                    want = _rb.state_is("idle", "off", "standby")
                else:
                    want = _rb.attr_changed("media_content_id", before.get("media_content_id"))
                reads.append(_rb.confirm(self.client, e, want,
                                         attrs=("media_title", "media_content_id")))
            except Exception:                       # noqa: BLE001
                pass
        self.actions.append({"tool": "room_media", "area_id": area,
                             "service": svc, "targets": done, "read_back": reads})
        return {"ok": True, "service": svc, "targets": done,
                "confirmed": _rb_all(reads), "read_back": reads}

    def t_room_group(self, args):
        """ROOMS THAT PLAY AS ONE — the PLATFORM's grouping, not a ProOS idea.

        Register 516, 19 Sep 2026. Dave: "I asked it to play triple m 80s in all
        the rooms and it just played the same in every room, not one room and
        then grouped it, and when I asked it to group it it said it does not
        have control of grouping or zoning — we have that I believe with the
        native audio players and ProOS Music, can you confirm."

        CONFIRMED, off his own box, before this was written:

            media_player.office       supported_features 8322623  (GROUPING set)
            media_player.family_room  group_members [ryans_room, family_room]

        — two rooms grouped at that moment. And the homeowner app has grouped
        rooms since long before this: dashboard.html's group sheet calls
        media_player.join / unjoin directly. THE PRODUCT COULD ALWAYS DO IT.
        ASSIST HAD NO VERB FOR IT, so it told the truth about itself and the
        person heard "ProOS cannot do this" about something ProOS does.

        So this adds no mechanism (register 495: if the platform already does
        it, use the platform). It is the same two service calls the glass has
        always made, reachable by speech, and the answer is READ BACK from
        group_members rather than assumed (register 446)."""
        act = str(args.get("action") or "join").strip().lower()
        if act not in ("join", "unjoin", "status"):
            return {"error": "action must be join | unjoin | status"}
        host_area = self._resolve_area_id(args.get("host") or args.get("area_id"))
        if not host_area:
            return {"error": "host (a room name or area_id) required"}
        host_t, _ctx = _room_vol_targets(self, host_area)
        if not host_t:
            return {"message": "There is no speaker committed in that room, so "
                               "there is nothing to group."}
        host = host_t[0]

        def _read(eid):
            try:
                a = ((self.client.snapshot([eid]) or {}).get(eid) or {}).get("attributes") or {}
                m = a.get("group_members")
                return [str(x) for x in m] if isinstance(m, list) else []
            except Exception:                                    # noqa: BLE001
                return []

        if act == "status":
            members = _read(host)
            self.actions.append({"tool": "room_group", "action": "status",
                                 "host": host, "members": members})
            return {"ok": True, "host_area": host_area, "host": host,
                    "grouped": len(members) > 1, "members": members}

        # THE ROOMS, RESOLVED THE SAME WAY THE HOST WAS. A room this box does
        # not know, or one with no speaker, is NAMED back rather than silently
        # dropped -- "I grouped three of the four" is a lie by omission.
        want, missing = [], []
        for r in (args.get("rooms") or []):
            aid = self._resolve_area_id(r)
            t, _c = _room_vol_targets(self, aid) if aid else ([], None)
            if aid and t:
                if t[0] != host:
                    want.append(t[0])
            else:
                missing.append(str(r))
        if not want:
            return {"error": "no rooms with a speaker to %s" % act,
                    "not_found": missing} if missing else                    {"message": "No other rooms were named."}

        before = _read(host)
        try:
            if act == "join":
                self.client.call_service("media_player", "join", host,
                                         {"group_members": want})
            else:
                for e in want:
                    self.client.call_service("media_player", "unjoin", e, None)
        except Exception as e:                                   # noqa: BLE001
            return {"error": "the platform refused to %s: %s" % (act, str(e)[:160])}

        # READ IT BACK. Sonos takes a few seconds to settle -- the homeowner
        # app's own comment says so -- so this waits the way readback does
        # rather than reporting the request as the result.
        import time as _t
        members = before
        for _i in range(12):
            _t.sleep(0.25)
            members = _read(host)
            joined = set(members)
            if act == "join" and all(e in joined for e in want):
                break
            if act == "unjoin" and not any(e in joined for e in want):
                break
        ok = (all(e in set(members) for e in want) if act == "join"
              else not any(e in set(members) for e in want))
        self.actions.append({"tool": "room_group", "action": act, "host": host,
                             "asked": want, "members": members, "confirmed": ok})
        out = {"ok": True, "action": act, "host_area": host_area, "host": host,
               "members": members, "confirmed": ok}
        if missing:
            out["not_found"] = missing
        if not ok:
            out["note"] = ("the platform accepted it but the players do not "
                           "show it yet — read group_members again in a moment")
        return out

    # Devices whose state REPORTS slowly. A TV or AVR obeys the command within
    # a second, but its integration may only confirm on the next poll — up to
    # ~15s for the slowest. Reading instantly and announcing "still on" is a
    # false alarm that makes a working system look broken, so verify WAITS for
    # these domains before it's allowed to conclude a mismatch.
    _SLOW_DOMAINS = ("media_player", "remote", "climate", "cover", "fan", "switch")
    _VERIFY_WAIT = 15          # max seconds to wait for a slow domain to settle
    _VERIFY_STEP = 2           # REST fallback grid: each re-check is a full dump
    # STAGE 6 BUILD 3 (16 Aug 2026): with the HA event stream healthy,
    # client.snapshot() is a free read of the verbatim push cache — no HTTP
    # at all (Stage 1). So verify re-checks every 0.25s on the stream and a
    # command that lands in a second CONFIRMS in about a second, instead of
    # holding the whole turn on a 2s grid of full-house REST dumps (the
    # audit's "~17s, nine dumps per call"). The REST fallback keeps the 2s
    # grid so its dump count can never grow; the total patience
    # (_VERIFY_WAIT) is unchanged and honest either way
    # (assist_verify_stream_bench.py).
    _VERIFY_STEP_STREAM = 0.25

    def _verify_step(self):
        try:
            s = getattr(self.client, "stream", None)
            if s is not None and s.healthy():
                return self._VERIFY_STEP_STREAM
        except Exception:                                        # noqa: BLE001
            pass
        return self._VERIFY_STEP

    def _check_once(self, checks, ids):
        snap = self.client.snapshot(ids) if ids else {}
        results = []
        for c in checks:
            e = c.get("entity_id")
            sv = snap.get(e)
            cur = _slim_state(sv if isinstance(sv, dict) else getattr(sv, "__dict__", {}) or {})
            ok = True
            why = []
            if c.get("expect_state") is not None and cur.get("state") != c["expect_state"]:
                # off/standby are the same outcome for AV gear: "off" to the
                # user, standby to the driver. Never fail one against the other.
                pair = {c["expect_state"], cur.get("state")}
                if not pair <= {"off", "standby"}:
                    ok = False
                    why.append("state is %s, expected %s" % (cur.get("state"), c["expect_state"]))
            for k, v in (c.get("expect_attr") or {}).items():
                got = (cur.get("attributes") or {}).get(k)
                if not _attr_close(k, got, v):
                    ok = False
                    why.append("%s is %s, expected %s" % (k, got, v))
            results.append({"entity_id": e, "pass": ok,
                            # The NAME rides beside the id (Dave, 13 Aug): a
                            # verify sentence must name the device the way the
                            # home does, never read its entity_id to the user.
                            "name": cur.get("name"),
                            "actual": cur, "why": "; ".join(why) or "as expected"})
        return results

    def t_verify(self, args):
        checks = args.get("checks") or []
        ids = [c.get("entity_id") for c in checks if c.get("entity_id")][:40]
        results = self._check_once(checks, ids)
        # Lights answer fast but TRANSITION: a colour/brightness read a moment
        # after the command can catch the fade mid-flight. One short re-check —
        # not the AV-length wait — before any light is called a failure.
        _step = self._verify_step()
        if (any(not r["pass"] and (r["entity_id"] or "").startswith("light.")
                for r in results)):
            time.sleep(min(2, _step * 2) if _step < 2 else 2)
            results = self._check_once(checks, ids)
        # Failures on slow-reporting domains get patience, not a verdict:
        # re-check until they settle or time runs out — every 0.25s when the
        # stream makes reads free, every 2s on the REST fallback (build 3).
        deadline = time.time() + self._VERIFY_WAIT
        while (time.time() < deadline
               and any((not r["pass"]) and (r["entity_id"] or "").split(".")[0] in self._SLOW_DOMAINS
                       for r in results)):
            time.sleep(_step)
            results = self._check_once(checks, ids)
            if all(r["pass"] for r in results):
                break
        out = {"results": results,
               "all_pass": all(r["pass"] for r in results) if results else False}
        slow_fails = [r for r in results
                      if not r["pass"] and (r["entity_id"] or "").split(".")[0] in self._SLOW_DOMAINS]
        if slow_fails:
            out["note"] = ("these devices still hadn't confirmed after %ds of waiting — "
                           "genuinely investigate before reporting a failure. A raw state "
                           "is ONE witness, and for media players it may be a witness that "
                           "CANNOT SEE the answer: some streamer drivers sit at 'idle' while "
                           "an app plays. Investigate means: read the room's verdict sensor "
                           "(sensor.proos_activity_<area_id>, listed in rooms_overview) — if "
                           "it shows the activity running, the room is working and this state "
                           "is the driver's blindness, not a failure — and when witnesses "
                           "disagree, ask the user what they SEE on the screen; their answer "
                           "outranks every sensor." % self._VERIFY_WAIT)
        return out

    # -- music (phase 2) ----------------------------------------------------
    def _resolve_area_id(self, area):
        """Accept an area_id OR a room name and return the canonical area_id."""
        area = (area or "").strip()
        if not area:
            return None
        try:
            for a in (self.client.area_registry() or []):
                if a.get("area_id") == area:
                    return area
                if (a.get("name") or "").lower() == area.lower():
                    return a.get("area_id")
        except Exception:
            pass
        return area

    def _area_entities(self, area_id, domains):
        """Real entity_ids assigned to an area (entity override, else its
        device's area), filtered to the given domains. Live from the registry —
        so the model gets ACTUAL ids to build scenes from, never a guess."""
        try:
            dev_area = {d.get("id"): d.get("area_id") for d in (self.client.device_registry() or [])}
            ents = self.client.entity_registry() or []
        except Exception:
            return []
        doms = set(domains or [])
        out = []
        for e in ents:
            eid = e.get("entity_id") or ""
            if "." not in eid:
                continue
            if doms and eid.split(".", 1)[0] not in doms:
                continue
            if e.get("disabled_by") or e.get("hidden_by"):
                continue
            ea = area_of(e, dev_area)
            if ea == area_id:
                out.append(eid)
        return sorted(set(out))

    def t_area_entities(self, args):
        aid = self._resolve_area_id(args.get("area_id"))
        if not aid:
            return {"error": "area_id required"}
        # Prefer the installer's committed room-device list (auto-discovered,
        # minus excluded, with roles/names). Access follows that list. Fall back
        # to raw area membership if the module/store isn't available.
        want = set(args.get("domains") or [])
        try:
            from . import roomdevices
            avail = roomdevices.available(self.client, aid)
        except Exception:  # noqa: BLE001
            avail = None
        if avail is not None:
            out = []
            for d in avail:
                if want and d.get("domain") not in want:
                    continue
                rec = {"entity_id": d["entity_id"], "name": d.get("name") or d["entity_id"],
                       "state": d.get("state")}
                if d.get("role"):
                    rec["role"] = d["role"]
                caps = d.get("caps") or {}
                if d.get("domain") == "light":
                    rec["caps"] = {"dimmable": bool(caps.get("dimmable")),
                                   "color": bool(caps.get("color")),
                                   "color_temp": bool(caps.get("color_temp"))}
                elif d.get("domain") == "climate":
                    rec["hvac_modes"] = caps.get("hvac_modes")
                elif d.get("domain") == "cover":
                    rec["supports_position"] = bool(caps.get("position"))
                if d.get("offline"):
                    rec["offline"] = True
                out.append(rec)
            return {"area_id": aid, "entities": out,
                    "note": "these are the room's available devices (installer-committed), read "
                            "from the devices themselves — caps is what each one publishes about "
                            "itself, not a rule. Use these EXACT entity_ids; never invent one."}
        # Fallback path (no roomdevices module).
        domains = args.get("domains") or ["light", "cover", "climate", "fan", "switch"]
        eids = self._area_entities(aid, domains)
        if not eids:
            return {"area_id": aid, "entities": [],
                    "note": "no matching entities are assigned to this area in the registry"}
        snap = self.client.snapshot(eids) or {}
        out = []
        for e in eids:
            sv = snap.get(e)
            s = _slim_state(sv if isinstance(sv, dict) else getattr(sv, "__dict__", {}) or {})
            attrs = s.get("attributes") or {}
            rec = {"entity_id": e, "name": attrs.get("friendly_name") or e,
                   "state": s.get("state")}
            dom = e.split(".", 1)[0]
            if dom == "light":
                rec["caps"] = _light_caps(attrs)   # {dimmable, color, color_temp}
            elif dom == "climate":
                rec["hvac_modes"] = attrs.get("hvac_modes")
            elif dom == "cover":
                rec["supports_position"] = attrs.get("current_position") is not None
            if s.get("state") == "unavailable":
                rec["offline"] = True
            out.append(rec)
        return {"area_id": aid, "entities": out,
                "note": "read from the devices themselves — caps is what each one publishes "
                        "about itself, not a rule. Use these EXACT entity_ids; never invent one."}

    def _entity_exists(self, eid):
        try:
            s = self.client._req("GET", "/api/states/%s" % eid)
            return bool(s and s.get("entity_id") == eid)
        except Exception:
            return False

    def _room_ma_speaker(self, area):
        """The Music Assistant player that plays in a room. Music lives on the MA
        engine, enabled per-speaker in Pro → Room speakers — NOT on the AV
        project's committed audio (which may be the native twin, e.g. the
        apple_tv HomePod entity). So resolve directly: a music_assistant-platform
        media_player whose area (entity override, else its device's area) is this
        room. Prefer one that's available; skip obvious group players."""
        area_id = self._resolve_area_id(area)
        if not area_id:
            return None
        try:
            dev_area = {d.get("id"): d.get("area_id") for d in (self.client.device_registry() or [])}
            ents = self.client.entity_registry() or []
        except Exception:
            return None
        cands = []
        for e in ents:
            eid = e.get("entity_id") or ""
            if not eid.startswith("media_player.") or e.get("platform") != "music_assistant":
                continue
            ea = area_of(e, dev_area)
            if ea == area_id:
                cands.append(eid)
        if not cands:
            return None
        # Prefer an available (non-'unavailable') player; keep deterministic order.
        try:
            snap = self.client.snapshot(cands)
            live = [e for e in cands if (snap.get(e) or {}).get("state") not in (None, "unavailable")]
            if live:
                return sorted(live)[0]
        except Exception:
            pass
        return sorted(cands)[0]

    def _slim_search(self, res: dict) -> dict:
        out = {}
        for kind in ("artists", "albums", "tracks", "playlists", "radio"):
            items = (res or {}).get(kind) or []
            slim = []
            for it in items[:8]:
                if not isinstance(it, dict):
                    continue
                artist = ""
                a = it.get("artists") or []
                if a and isinstance(a[0], dict):
                    artist = a[0].get("name", "")
                slim.append({"uri": it.get("uri"), "name": it.get("name"),
                             "artist": artist or None})
            if slim:
                out[kind] = slim
        return out or {"note": "no results"}

    def t_music_search(self, args):
        if not self.ma:
            return {"error": "the OPTIONAL music engine (ProOS Music) isn't linked", "note": "committed speakers report their own playable sources (source_list, via get_states) and select_source plays one — no engine needed for a speaker's own favourites"}
        q = (args.get("query") or "").strip()
        if not q:
            return {"error": "query required"}
        limit = int(args.get("limit") or 6)
        res = self.ma.search(q, media_types=args.get("kinds") or None, limit=limit)
        return {"results": self._slim_search(res),
                "note": "pass a result's uri to music_play or music_playlist_create"}

    def t_music_play(self, args):
        if not self.ma:
            return {"error": "the OPTIONAL music engine (ProOS Music) isn't linked", "note": "committed speakers report their own playable sources (source_list, via get_states) and select_source plays one — no engine needed for a speaker's own favourites"}
        area = (args.get("area_id") or "").strip()
        uri = (args.get("media_uri") or "").strip()
        if not area or not uri:
            return {"error": "area_id and media_uri required"}
        eid = self._room_ma_speaker(area)
        if not eid:
            return {"error": "no committed music speaker in that room — commission one in Pro first"}
        mode = (args.get("mode") or "play").lower()
        enqueue = {"play": "play", "next": "next", "add": "add"}.get(mode, "play")
        if enqueue == "play" and self._music_busy(eid):
            return {"error": "the last play for that room is still starting — I won't send another on top of it",
                    "note": "do not retry: the music service is still answering the last request"}
        _ref = _music_send(self.client, eid, uri, enqueue).refused()  # register 738
        if _ref:
            return {"error": "the music service refused it: %s" % _ref}
        if enqueue == "play":
            ToolRunner._music_inflight[eid] = time.time()
        self._audit("music_play", area=area, entity=eid, uri=uri, mode=enqueue)
        return {"ok": True, "playing_on": eid, "mode": enqueue,
                "next": "verify with get_states on %s if the user asked to confirm" % eid}

    # ── REGISTER 735: ONE STEP FROM "PLAY SOMETHING RELAXING IN THE OFFICE" TO MUSIC ────
    # Dave, 9 Oct 2026: "I asked it to play something relaxing in the office and it took over
    # 13 steps and was slow." The platform recognises the sentence itself (HassMediaSearchAndPlay,
    # read on his box: search_query "something relaxing", area Office) but would hand it to the
    # room's native speakers, which cannot search a music service. The engine CAN (ProOS Music,
    # the platform's Music Assistant): its own search, its own play, on the room's engine player
    # — the same _room_ma_speaker music_play uses. ProOS adds only the pick and the proof.
    # THE PICK (Dave, 9 Oct: "finish everything as you advised" — the advice was a top
    # playlist for a mood): a result whose name IS what was asked wins (a station, an artist,
    # a playlist, an album, a track, in that order); otherwise the engine's top playlist, then
    # its top station, then its top track. THE PROOF: the player is read back until it is
    # playing; "playing" is said only when it is.
    # REGISTER 737: ONE PLAY AT A TIME PER SPEAKER. Read on Dave's box (20:40): a play waited on
    # the music service, and a SECOND play for the same Office speaker arrived on top a minute
    # later — that is what tripped the engine's 30-second stuck-speaker guard. While a speaker's
    # last play is still starting (sent, not yet reading back playing, within the window), another
    # is not sent; the person is told the last one is still starting.
    MUSIC_INFLIGHT_S = 120.0
    _music_inflight = {}            # speaker entity -> time the last play was sent (shared)

    def _music_busy(self, eid):
        t = ToolRunner._music_inflight.get(eid)
        if not t or time.time() - t >= self.MUSIC_INFLIGHT_S:
            return False
        try:
            st = self.client._req("GET", "/api/states/%s" % eid) or {}
        except Exception:  # noqa: BLE001
            return True
        if st.get("state") == "playing":
            ToolRunner._music_inflight.pop(eid, None)
            return False
        return True

    MUSIC_PROOF_S = 6.0      # how long the turn watches the speaker before saying it hasn't started
    MUSIC_ROAD_BUDGET_S = 7.0  # plumbing (register 880): speaker read + search + the AI's reading, within the platform's
                               # 12 s wait for a spoken reply with the play (≈2.5 s) still to come
    MUSIC_SETTLE_S = 2.0     # after the platform says it is done, how long the speaker has to start

    # ── MUSIC DESIGN STAGE 3 (register 753; design approved by Dave 11 Oct 05:55) ─────────────────
    # NO RULES PER SCENARIO (Dave, 10 Oct: "I dont want to go back to you writing rules for each
    # scenario"). The mood words, the pick order and the "the music service is slow" reply (735,
    # 737, 738) are gone.
    # REGISTER 757 (Dave 17:35 "go", after 756 on the box): the AI asked to CHOOSE from the literal
    # words' results took the first playlist every time ("17" three times), and the literal words
    # were the weakness ("something to cook to" found playlists NAMED that). So the AI now does the
    # one thing only it can, BEFORE the search: it turns the request into what to search for — the
    # name itself when one was named ("P!nk"), else a few words for a fitting playlist ("dinner
    # cooking"). The SERVICE ranks the results; a result carrying the name plays, else the
    # service's top playlist (Dave's ruling 5). No AI set up: the person's own words are searched.
    # What is SAID is the speaker's own state. Every step is timed in the log.
    @staticmethod
    def _same_words(a, b):
        return " ".join(str(a or "").casefold().split()) == " ".join(str(b or "").casefold().split())

    @staticmethod
    def _starts_with_words(title, name):
        t, n = str(title or "").casefold().split(), str(name or "").casefold().split()
        return bool(n) and t[:len(n)] == n

    @staticmethod
    def music_candidates(results):
        """[{id, title, artist, kind, play}] in the service's own order, from the service's own results."""
        out = []
        for grp in results or []:
            kind = str(grp.get("category") or "")
            for it in grp.get("items") or []:
                if it.get("id"):
                    out.append({"id": it["id"], "title": it.get("title") or "", "artist": it.get("artist"),
                                "kind": kind, "play": it.get("play")})
        return out

    def _ai_words(self, asked, playing=None):
        """What to search for, from the AI: ("name", the exact name) when something specific was named,
        ("search", a few words for a fitting playlist) for a mood, activity or style, ("like", whose kind of music)
        for "something like X" / "more like this" (register 1533 — told what the speaker is playing). None when no AI
        is set up or it doesn't answer."""
        cfg = load_config()
        if not (cfg.get("provider") and cfg.get("api_key")):
            return None
        prompt = ("Someone asked a home's speaker to play: \"%s\".\n"
                  "%s"
                  "Reply with exactly ONE line:\n"
                  "NAME: <the name exactly> — if they named a specific artist, song, album, playlist or station\n"
                  "SEARCH: <two to five words to search a music service with, to find a fitting playlist> — "
                  "if they described a mood, an activity or a style\n"
                  "LIKE: <the artist whose kind of music they want> — if they asked for music like, similar to or more "
                  "of the kind of an artist or of what is playing."
                  % (asked, ("The speaker is playing now: %s.\n" % playing) if playing else ""))
        t0 = time.time()
        # REGISTER 1531 (Dave 28 Nov 14:19 "B"): this ONE line is asked of a small fast model — the installer's own fast
        # model when Pro has one set, else the supplier's small one. Everything else Assist does stays on the main model
        # (1334's one AI for testing is untouched). If the small model is refused, the main one is asked once.
        small = (cfg.get("fast_model") or "").strip() or WORDS_MODELS.get(cfg.get("provider") or "")
        _rx = r"\b(NAME|SEARCH|LIKE)\s*:\s*(.+)"
        text, m = None, None
        try:
            text = _one_answer(cfg, prompt, max_tokens=60, quick=True, model=small)
            m = re.search(_rx, text or "", re.I)
        except Exception as e:                                   # noqa: BLE001
            print("  [assist] music words: the small model didn't answer (%s)" % str(e)[:120], flush=True)
        if m is None and small:
            # REGISTER 1534 (Core's log on Dave's box, 28 Nov: the small model "answered in 0.9s ('')" and the artist called
            # Something Relaxing played again): refused, silent, or not one of the three readings — the main model is asked once.
            print("  [assist] music words: no reading from the small model (%r) — asking the main one" % (text or "")[:40], flush=True)
            try:
                text = _one_answer(cfg, prompt, max_tokens=60, quick=True)
                m = re.search(_rx, text or "", re.I)
            except Exception as e2:                              # noqa: BLE001
                print("  [assist] music words: the AI didn't answer (%s)" % e2, flush=True)
                return None
        print("  [assist] music words: the AI answered in %.1fs (%r)" % (time.time() - t0, (text or "")[:60]), flush=True)
        if not m:
            return None
        words = m.group(2).strip().strip('"').strip()
        return (m.group(1).lower(), words) if words else None

    # REGISTER 857 (the Assist plan, build 5): a search's answer is kept a while, so the same words asked
    # again (or asked by the AI road after the name road) cost nothing. Memory only; the service is the truth.
    MUSIC_SEARCH_KEPT_S = 600     # plumbing: how long one search's results are kept
    _music_searches = {}          # (search identity, words) -> (candidates, when)

    def _cached_search(self, search, words):
        key = (getattr(self, "_music_key", None) or id(search), words.lower())
        hit = ToolRunner._music_searches.get(key)
        now = time.time()
        if hit and now - hit[1] < self.MUSIC_SEARCH_KEPT_S:
            return list(hit[0]), True
        cands = [c for c in search(words) if c.get("play") is not False]
        ToolRunner._music_searches[key] = (cands, now)
        if len(ToolRunner._music_searches) > 500:
            ToolRunner._music_searches.clear()
        return cands, False

    def _name_hit(self, cands, words):
        hit = next((c for c in cands if self._same_words(c["title"], words)), None)
        # REGISTER 770 (seen on the Marantz, 766): TuneIn answers "triple m" with Triple R, triple j,
        # then Triple M Radio — no title IS the name, and the first result is the wrong station. The
        # design's words: "a result CARRYING the name plays". So, after an exact title, the first
        # result whose title begins with the name's own words, in the service's order.
        if hit is None:
            hit = next((c for c in cands if self._starts_with_words(c["title"], words)), None)
        return hit

    def choose_music(self, asked, search, times=None):
        """(candidate, how, words) — search(words) returns the service's own results as candidates.
        how: "ai-name", "ai-search", "ai-name, top playlist", "name" (no AI, the words carried a name) or "service".

        REGISTER 857 (build 5; measured 754: the AI was the largest single step, 1.9–3.5 s, then the search 1–3 s, one
        after the other). The AI's judgement stays — it is what keeps an album merely TITLED "Something Relaxing" from
        playing for a mood (754/756) — but it is asked AT THE SAME TIME as the service is searched for the words as
        said, so the turn costs the longer of the two, not both. The AI's answer and every search are kept ten minutes."""
        times = times if times is not None else {}
        t = time.time()
        box = {}

        def _ask_ai():
            box["ai"] = self._cached_ai_words(asked)

        def _first_search():
            try:
                box["cands"] = self._cached_search(search, asked)
            except Exception as e:                               # noqa: BLE001
                box["err"] = e
        th = threading.Thread(target=_ask_ai, daemon=True)
        th.start()
        _first_search()
        th.join(timeout=12)
        if "err" in box:
            raise box["err"]
        ai = box.get("ai")
        cands, kept = box.get("cands") or ([], False)
        times["ai"] = times["search"] = round(time.time() - t, 1)
        kind, words = ai if ai else (None, asked)
        if kind == "like":
            kind, words = "search", "%s radio" % words          # register 1533
        if words != asked:
            t2 = time.time()
            more, kept2 = self._cached_search(search, words)
            times["search"] = round(times["search"] + time.time() - t2, 1)
            kept = kept and kept2
            if more:
                cands = more
        if kind in ("name", None):
            hit = self._name_hit(cands, words)
            if hit is not None:
                return hit, ("ai-name" if ai else "name") + (" (kept)" if kept else ""), words
        top = next((c for c in cands if "playlist" in (c.get("kind") or "").lower()), None)
        # register 758: a NAME whose own result can't be played directly (an artist on Spotify) plays the
        # service's top playlist for it — and the log says exactly that, not "ai-search".
        how = ("ai-name, top playlist" if kind == "name" else "ai-search") if ai else "service"
        return (top or (cands[0] if cands else None)), how + (" (kept)" if kept else ""), words

    _ai_words_kept = {}       # asked -> (answer, when)

    def _cached_ai_words(self, asked, playing=None):
        # 1533: what is playing is part of the question, so it is part of what the kept answer is kept under
        key = " ".join(str(asked).lower().split()) + ("|" + str(playing).lower() if playing else "")
        hit = ToolRunner._ai_words_kept.get(key)
        now = time.time()
        if hit and now - hit[1] < self.MUSIC_SEARCH_KEPT_S:
            return hit[0]
        ans = self._ai_words(asked, playing)
        if ans is not None:
            ToolRunner._ai_words_kept[key] = (ans, now)
        return ans

    def _room_name(self, area):
        try:
            return next((x.get("name") for x in (self.client.area_registry() or [])
                         if x.get("area_id") == self._resolve_area_id(area)), None)
        except Exception:  # noqa: BLE001
            return None

    def _room_sonos_speaker(self, area):
        """The room's speaker the speaker-music service can talk to (the service says which), or None."""
        area_id = self._resolve_area_id(area)
        if not area_id:
            return None
        try:
            dev_area = {d.get("id"): d.get("area_id") for d in (self.client.device_registry() or [])}
            ents = self.client.entity_registry() or []
        except Exception:  # noqa: BLE001
            return None
        from proos import speakermusic as _spm
        cands = sorted(e.get("entity_id") for e in ents if _spm.can_speak(e) and area_of(e, dev_area) == area_id)
        if not cands:
            return None
        try:
            snap = self.client.snapshot(cands)
            live = [e for e in cands if (snap.get(e) or {}).get("state") not in (None, "unavailable")]
            return (live or cands)[0]
        except Exception:  # noqa: BLE001
            return cands[0]

    # REGISTER 862 (seen on the box, 14 Oct 09:39; Dave 10:01: "it needs to differentiate between a Favourite, song, album,
    # playlist or radio — if it doesn't then it should ask: I have found a few, what would you like"). Speech heard
    # "Beck's top 100" for Bec's Top 100: the instant sentence didn't match, the platform's general play took it, and
    # ProOS searched one service for it. NOW: with the heard name, what fits is GATHERED — the room speaker's own
    # favourites that are close (letters and digits alike; a general rule, no name anywhere in code), and from the
    # service's search a song, an album, a playlist or a station whose title carries the name. ONE fit plays. SEVERAL
    # fits across kinds are asked about, and the answer ("the favourite", "the playlist", "the second one") plays it.
    FAVOURITE_CLOSE = 0.85       # plumbing: how alike (difflib ratio of the letters and digits) a heard name must be
    CHOICE_KEPT_S = 90           # plumbing: how long a "which would you like?" waits for its answer
    _pending_choice = {}         # session key -> {"options": [...], "ts": when asked}
    KIND_WORDS = {"favourite": ("favourite", "favorite", "fave"), "track": ("song", "track"), "album": ("album",),
                  "playlist": ("playlist",), "station": ("station", "radio", "stream")}

    def _favourite_names(self, area):
        """The room speaker's favourite names (from the favourites sentences Core wrote), for the station-family rule (872)."""
        try:
            cfg = self.client._req("GET", "/api/config/automation/config/proos_voice_favourites") or {}
        except Exception:                                        # noqa: BLE001
            return []
        said = (cfg.get("variables") or {}).get("said") or {}
        return [v["name"] for v in said.values() if isinstance(v, dict) and v.get("area") == area and v.get("name")]

    def _favourites_like(self, area, asked):
        """The room speaker's favourites whose names are close to what was heard: [(ratio, play data)], best first."""
        import difflib
        try:
            cfg = self.client._req("GET", "/api/config/automation/config/proos_voice_favourites") or {}
        except Exception:                                        # noqa: BLE001
            return []
        said = (cfg.get("variables") or {}).get("said") or {}
        want = re.sub(r"[^a-z0-9]", "", str(asked).lower().replace("’", "'"))
        if len(want) < 4:
            return []
        out = []
        for v in said.values():
            if not isinstance(v, dict) or v.get("area") != area or not v.get("name"):
                continue
            have = re.sub(r"[^a-z0-9]", "", str(v["name"]).lower().replace("’", "'"))
            r = difflib.SequenceMatcher(None, want, have).ratio()
            if r >= self.FAVOURITE_CLOSE:
                out.append((r, dict(v, kind="favourite")))
        return sorted(out, key=lambda x: -x[0])

    @staticmethod
    def _kind_of(cat):
        c = str(cat or "").lower()
        for k, words in (("track", ("track", "song")), ("album", ("album",)), ("playlist", ("playlist",)),
                         ("station", ("station", "radio", "stream")), ("artist", ("artist",))):
            if any(w in c for w in words):
                return k
        return c or "item"

    def _name_hits_by_kind(self, cands, words):
        """The first result carrying the name, per kind (song, album, playlist, station) — the service's own order."""
        out = {}
        for c in cands:
            k = self._kind_of(c.get("kind"))
            if k in out or k == "artist":
                continue
            if self._same_words(c["title"], words) or self._starts_with_words(c["title"], words):
                out[k] = c
        return out

    def _ask_which(self, area, options):
        """Remember the options for this session and compose the question."""
        key = getattr(self, "session_key", None)
        if key is not None:
            ToolRunner._pending_choice[key] = {"options": options, "ts": time.time(), "area": area}
        def _kind(o):
            k = o["kind"] if o["kind"] != "track" else "song"
            return ("the %s " % k) if k in ("favourite", "artist", "song", "album", "playlist", "station", "podcast") else ""

        # REGISTER 970yy (Dave, 24 Oct 10:05: "it suggests the same thing on spotify twice" — heard: "the song Abc Jazz on
        # Spotify, the playlist ABC Jazz on Spotify"). Options that share a name are said with the name ONCE and only
        # their difference asked: "ABC Jazz on Spotify as a song or a playlist". Different names are said as before.
        def _a(o):
            k = o["kind"] if o["kind"] != "track" else "song"
            if k not in ("favourite", "artist", "song", "album", "playlist", "station", "podcast"):
                return None
            return ("an " if k[0] in "aeiou" else "a ") + k

        def _key(t):
            return re.sub(r"[^a-z0-9]", "", str(t or "").lower())

        groups = []
        for o in options:
            g = next((g for g in groups if _key(g[0]["title"]) == _key(o["title"])), None)
            (g.append(o) if g is not None else groups.append([o]))
        parts = []
        for g in groups:
            if len(g) == 1 or any(_a(o) is None for o in g):
                parts.extend("%s%s%s" % (_kind(o), o["title"], (" on " + o["service"]) if o.get("service") else "") for o in g)
                continue
            name = next((o["title"] for o in g if o["kind"] not in ("track", "song")), g[0]["title"])  # a song's
            svcs = {o.get("service") or "" for o in g}                                              # spelling is the loosest
            if len(svcs) == 1:
                svc = next(iter(svcs))
                forms = [_a(o) for o in g]
                head = name + ((" on " + svc) if svc else "")
            else:
                forms = ["%s%s" % (_a(o), (" on " + o["service"]) if o.get("service") else "") for o in g]
                head = name
            parts.append("%s as %s" % (head, (", ".join(forms[:-1]) + " or " + forms[-1])))
        if len(groups) == 1 and len(options) > 1 and len(parts) == 1:
            say = "I found %s. Which would you like?" % parts[0]
        else:
            say = "I found a few: %s. Which would you like?" % ", ".join(parts)
        return {"ok": True, "asked": True, "say": say, "options": options}

    def pending_choice(self):
        key = getattr(self, "session_key", None)
        p = ToolRunner._pending_choice.get(key) if key is not None else None
        if p and time.time() - p["ts"] <= self.CHOICE_KEPT_S:
            return p
        if key is not None:
            ToolRunner._pending_choice.pop(key, None)
        return None

    def answer_choice(self, text):
        """The answer to "which would you like?" — by kind word, by number/ordinal, or by name. None if it isn't one."""
        p = self.pending_choice()
        if not p:
            return None
        t = " " + " ".join(str(text or "").lower().replace("’", "'").split()) + " "
        opts = p["options"]
        pick = None
        for n, o in enumerate(opts, 1):
            words = self.KIND_WORDS.get(o["kind"], (o["kind"],))
            if any(" %s " % w in t for w in words):
                pick = o
                break
        if pick is None:
            ords = {"first": 1, "1st": 1, "one": 1, "1": 1, "second": 2, "2nd": 2, "two": 2, "2": 2, "third": 3, "3rd": 3,
                    "three": 3, "3": 3, "fourth": 4, "4": 4, "last": len(opts)}
            for w, n in ords.items():
                if " %s " % w in t and 1 <= n <= len(opts):
                    pick = opts[n - 1]
                    break
        if pick is None:
            for o in opts:
                if self._same_words(o["title"], text.strip()):
                    pick = o
                    break
        if pick is None:
            return None
        ToolRunner._pending_choice.pop(getattr(self, "session_key", None), None)
        return self._play_option(p["area"], pick)

    def _play_option(self, area, o):
        room = self._room_name(area)
        if o["kind"] == "favourite":
            from proos import voicefavs as _vf
            try:
                before = self.client._req("GET", "/api/states/%s" % o["data"].get("entity_id")) or {}
            except Exception:  # noqa: BLE001
                before = None
            r = _vf.handle(self.client, o["data"])
            self._audit("music_play", area=area, entity=o["data"].get("entity_id"), uri=o["data"].get("media_content_id"),
                        mode="replace", picked=o["title"], kind="favourite", chosen_by="favourite", service="favourites")
            if not r.get("ok"):
                return {"error": "the speaker didn't take %s (%s)" % (o["title"], r.get("error") or "no reason given")}
            self._verify_play_later(o["data"].get("entity_id"), room, o["title"], before)
            return {"ok": True, "playing_on": o["data"].get("entity_id"), "picked": o["title"], "kind": "favourite", "chosen_by": "favourite",
                    "service": "favourites", "proof": {"state": "taken", "checked_after": True},
                    "verify": {"kind": "play", "entity": o["data"].get("entity_id"), "name": o["title"]},
                    "say": ("%s, %s." % (room, o["title"])) if room else ("Playing %s." % o["title"])}
        if o.get("platform"):
            return self._platform_play(area, o["eid"], o["cand"], "chosen", o.get("asked") or o["title"])
        return self._play_pick(area, o["eid"], o["mod"], o["sp"], o["sid"], o["acct"], o["service"], o["tz"], o["cand"],
                               o["title"], "chosen", o.get("asked") or o["title"], {})

    def _play_pick(self, area, eid, mod, sp, sid, acct, service, tz, pick, words, how, asked, times):
        t0 = time.time()
        t = time.time()
        try:
            before = self.client._req("GET", "/api/states/%s" % eid) or {}
        except Exception:  # noqa: BLE001
            before = None
        try:
            # REGISTER 857 (build 5): the speaker TAKING it is the answer (queue cleared, the first track in, play
            # sent — each a call the speaker accepted or refused); the reply goes out then, and the speaker's own
            # state is checked afterwards (voicecheck, 856) — a wrong claim reaches the dashboards as a correction.
            p = mod.play(sp, sid, pick["id"], acct, tz, wait_s=0)
        except Exception as e:  # noqa: BLE001
            return {"error": "%s couldn't play %s: %s" % (service, pick["title"], str(e)[:120])}
        times["play"] = round(time.time() - t, 1)
        self._audit("music_play", area=area, entity=eid, uri=pick["id"], mode="replace", asked=asked,
                    searched=words, picked=pick["title"], kind=pick.get("kind"), chosen_by=how, service=service)
        room = self._room_name(area)
        if p.get("ok") is False and p.get("state") not in ("", None, "TRANSITIONING", "STOPPED", "PAUSED_PLAYBACK"):
            return {"error": "the speaker didn't take %s (it says %s)" % (pick["title"], (p.get("state") or "nothing").lower()),
                    "picked": pick["title"], "playing_on": eid}
        print("  [assist] music: %r → searched %r → %r (%s, %s) TAKEN — speaker %.1fs · AI %.1fs · search %.1fs · play %.1fs"
              % (asked, words, pick["title"], service, how, times.get("speaker", 0), times.get("ai", 0),
                 times.get("search", 0), times.get("play", 0)), flush=True)
        self._verify_play_later(eid, room, pick["title"], before, kind=pick.get("kind"))
        what = "%s on %s" % (pick["title"], service) if service else pick["title"]
        return {"ok": True, "playing_on": eid, "picked": pick["title"], "kind": pick.get("kind"),
                "chosen_by": how, "service": service,
                "proof": {"state": "taken", "seconds": round(time.time() - t0, 1), "checked_after": True},
                "verify": {"kind": "play", "entity": eid, "name": pick["title"]},
                "say": ("%s, %s." % (room, what)) if room else ("Playing %s." % what)}

    def _play_by_speaker(self, area, asked):
        """Rung 1 of the design's ladder: the room's own speaker, EVERY service it has, asked at once (register 863 —
        one search like the Sonos app; before this one service was searched, the one the speaker last played).
        None when the room has no such speaker or it can't be reached (the next rung then tries).
        What is heard is ranked (musicsearch.rank): the room's close favourites and an exact title of any kind in the
        first service that has one — one fit plays, several are asked about; else the first title carrying the words
        (service order, then artist → song → album → playlist → station); else nothing, said with the services tried.
        NEVER the top result."""
        from proos import musicsearch as _ms
        eid = self._room_sonos_speaker(area)
        if not eid:
            return None
        t_conn = time.time()
        try:
            had = _ms.speaker_services(self.client, eid)
        except Exception as e:  # noqa: BLE001
            print("  [assist] the room's speaker music isn't reachable (%s) — next rung" % e, flush=True)
            return None
        if not had:
            return None
        mod, sp, tz, svcs = had
        times = {"speaker": round(time.time() - t_conn, 1)}
        # REGISTER 1533 (Dave 28 Nov 14:49 "yes go"; the Office re-run 1532: "Play Adele on Spotify" played from Apple
        # Music). A service NAMED at the end of the words — one of THIS speaker's own, by its own name — is taken off the
        # words and is the only service whose answers count. No list of services is written here: the speaker's is read.
        only = None
        _m = re.match(r"^(.*\S)\s+(?:on|from|using|through|via)\s+(.+?)\s*$", asked, re.I)
        if _m:
            _want = _ms._letters(_m.group(2))
            only = next((n for _s, _a, n in svcs if _want and _ms._letters(n) == _want), None)
            if only:
                asked = _m.group(1).strip()

        def _only(r):
            return dict(r, services=[x for x in (r.get("services") or []) if x.get("name") == only]) if only else r
        favs = self._favourites_like(area, asked)
        # 1533: what the speaker is playing now, for "more like this" — its own reading, said to the AI as it reads it
        playing = None
        try:
            _st = self.client._req("GET", "/api/states/%s" % eid) or {}
            _at = _st.get("attributes") or {}
            if _st.get("state") in ("playing", "paused") and (_at.get("media_title") or _at.get("media_artist")):
                playing = " by ".join(x for x in (str(_at.get("media_title") or "").strip(), str(_at.get("media_artist") or "").strip()) if x)
        except Exception:  # noqa: BLE001
            playing = None
        # The AI's reading of the words (a NAME, SEARCH words for a mood, or LIKE whose music) rides beside the first search.
        box = {}

        def _ask_ai():
            try:
                box["ai"] = self._cached_ai_words(asked, playing)
            except Exception as e:  # noqa: BLE001
                box["err"] = e
        th = threading.Thread(target=_ask_ai, daemon=True)
        th.start()
        t = time.time()
        res = _only(_ms.search_all(self.client, eid, asked))
        fav_names = self._favourite_names(area)
        # register 872 (read on the box: the AI's reading took 3.2–5.0 s of every 8–10 s): when the words AS SAID hit an
        # exact title on some service, that is the answer — the AI is not waited for. It is waited for only when nothing
        # exact was found (a mood, a style, a misheard name).
        how0, cards0 = _ms.rank(res, asked, fav_names)
        # REGISTER 1531 (Dave 28 Nov 14:19 "B", after the Office run 1520: "Play something relaxing" → an artist CALLED
        # Something Relaxing; "some jazz" → Queen's album "Jazz"; eight of 24 the same way). 872's shortcut stood here: an
        # exact title for the words as said was the answer and the AI was not waited for. A music service holds a thing
        # called almost anything, so a description nearly always HAS an exact title — and the approved design (11 Oct: a
        # NAME plays what is named, a DESCRIPTION is the AI's choice) never got its say. The shortcut is gone: the AI's
        # reading ALWAYS decides, waited for within the road's budget (880); it is asked of a small fast model (_ai_words),
        # so the wait is short. No AI set up, or no answer in time → the words as said stand, as before.
        th.join(timeout=max(0.5, self.MUSIC_ROAD_BUDGET_S - (time.time() - t_conn)))
        ai = box.get("ai")
        kind, words = ai if ai else (None, asked)
        if " ".join(str(words).lower().split()) == " ".join(str(asked).lower().split()):
            words = asked                                        # the same words — the first search already answers them
        how_ai = "ai-name" if kind == "name" else ("ai-search" if kind == "search" else ("ai-like" if kind == "like" else
                                                                                    ("said" if how0 == "exact" else "service")))
        # REGISTER 1542 (Core's log on Dave's box, 28 Nov 16:19: "Play Legendary" read as 'SEARCH: legendary epic anthems',
        # "Play Chill House 2026" as 'SEARCH: chill house 2026' — and his own playlists of those names were never looked at):
        # the person's own playlists come first — BEFORE the reading is acted on. When the words as said name one of them
        # (and are not an artist's exact name), they are a NAME, whatever the reading said; 1541's pick below then takes it.
        _ks0, _nm0 = _ms.kind_said(asked)
        if kind != "name" and _ks0 in (None, "playlist") \
                and not (how0 == "exact" and cards0 and cards0[0].get("kind") == "artist" and not _ks0):
            for _sv in res.get("services") or []:
                if _ms.own_playlist(_ms.library_playlists(self.client, eid, mod, sp, _sv.get("service_id"),
                                                          _sv.get("account"), tz), _nm0 or asked):
                    kind, words, how_ai = "name", asked, "said"
                    break
        if kind == "like":
            # REGISTER 1533: music LIKE an artist (or like what is playing) — that artist's Radio, as the services name
            # it: the first playlist or station on a streaming service whose title carries the artist and says radio or
            # mix; failing that, the first playlist a streaming service offers for those words.
            res = _only(_ms.search_all(self.client, eid, "%s radio" % words))
            times["ai"] = times["search"] = round(time.time() - t, 1)
            pick = fb = None
            for svc in res.get("services") or []:
                if _ms.is_radio(svc.get("name")) and not only:
                    continue
                _k = svc.get("kinds") or {}
                for c in list(_k.get("playlist") or []) + list(_k.get("station") or []):
                    _t = str(c.get("title") or "")
                    if _ms.carries(_t, words) and re.search(r"\b(radio|mix)\b", _t, re.I):
                        pick = (svc, c)
                        break
                if pick:
                    break
                if fb is None and (_k.get("playlist") or []):
                    fb = (svc, _k["playlist"][0])
            pick = pick or fb
            if pick:
                return self._play_pick(area, eid, mod, sp, pick[1]["sid"], pick[1]["acct"], pick[0]["name"], tz, pick[1],
                                       "%s radio" % words, how_ai, asked, times)
            return {"error": _ms.nothing_found(res, "music like %s" % words)}
        if words != asked:
            res = _only(_ms.search_all(self.client, eid, words))
        times["ai"] = times["search"] = round(time.time() - t, 1)
        tried = [x["name"] for x in res.get("services") or []]
        if kind == "search":
            # a mood, an activity, a style: the first playlist any service offers for the AI's words (register 758)
            for svc in res.get("services") or []:
                top = ((svc.get("kinds") or {}).get("playlist") or [None])[0]
                if top:
                    return self._play_pick(area, eid, mod, sp, top["sid"], top["acct"], svc["name"], tz, top, words,
                                           how_ai, asked, times)
            return {"error": _ms.nothing_found(res, words)}
        how, cards = _ms.rank(res, words, fav_names)
        # REGISTER 1541 (Dave 28 Nov 15:49 "1. yes"; the Office runs: "Play Chill House 2026" played Apple Music's playlist of
        # that name, not his own on Spotify). The person's OWN playlists come first: one whose title IS the words — or, for
        # two words or more, begins with them — is the one named, ahead of the catalogue. An ARTIST of exactly that name is
        # still the artist, and a kind that was said and is not "playlist" is respected.
        _ks, _nm = _ms.kind_said(words)
        if _ks in (None, "playlist") and not (how == "exact" and cards and cards[0].get("kind") == "artist" and not _ks):
            for _sv in res.get("services") or []:
                _own = _ms.own_playlist(_ms.library_playlists(self.client, eid, mod, sp, _sv.get("service_id"),
                                                              _sv.get("account"), tz), _nm or words)
                if _own:
                    how, cards = "exact", [dict(_own, sid=_sv.get("service_id"), acct=_sv.get("account"),
                                                service=_sv.get("name"), kind="playlist")]
                    how_ai += ", own playlist"
                    break
        options = [{"kind": "favourite", "title": f["name"], "data": f} for _r, f in favs]
        if how == "exact":
            options += [{"kind": c["kind"], "title": c["title"], "service": c["service"], "cand": c, "eid": eid, "mod": mod,
                         "sp": sp, "sid": c["sid"], "acct": c["acct"], "tz": tz, "asked": asked} for c in cards]
        seen_t, uniq = set(), []
        for o in options:
            kt = (o["kind"], str(o["title"]).lower())
            if kt not in seen_t:
                seen_t.add(kt)
                uniq.append(o)
        # REGISTER 1538 (Dave's box 28 Nov: "Play Triple M 80s" — his own favourite — "…as a favourite or a station on Triple
        # M. Which would you like?"): a favourite and a STATION of the very same name are one thing, not a choice — the
        # favourite is the household's own, and it plays. Beside a song, an album or a playlist of that name it still asks (862).
        _fv = [o for o in uniq if o["kind"] == "favourite"]
        if len(uniq) > 1 and len(_fv) == 1 and all(o is _fv[0] or (o["kind"] == "station" and _ms.same_words(o["title"], _fv[0]["title"]))
                                                    for o in uniq):
            uniq = _fv
        if len(uniq) > 1:
            return self._ask_which(area, uniq)
        if uniq:
            o = uniq[0]
            if o["kind"] == "favourite":
                return self._play_option(area, o)
            return self._play_pick(area, eid, mod, sp, o["sid"], o["acct"], o["service"], tz, o["cand"], words,
                                   how_ai + ", exact", asked, times)
        if how == "partial" and cards:
            c = cards[0]
            return self._play_pick(area, eid, mod, sp, c["sid"], c["acct"], c["service"], tz, c, words,
                                   how_ai + ", carries the name", asked, times)
        print("  [assist] music: %r → nothing carries it on %s (%d ms)" % (words, ", ".join(tried) or "no service",
                                                                           res.get("ms") or 0), flush=True)
        return {"error": _ms.nothing_found(res, words)}

    def _room_audio_speakers(self, area):
        """The commissioned room's own audio (its record's `audio`), media players only — the installer's answer to
        "which speaker is this room's"."""
        aid = self._resolve_area_id(area)
        try:
            areas = (self.project.load() or {}).get("areas") or {}
        except Exception:  # noqa: BLE001
            return []
        rec = areas.get(aid) or next((r for r in areas.values() if (r or {}).get("area_id") == aid), None) or {}
        if not rec.get("committed"):
            return []
        return [e for e in (rec.get("audio") or []) if isinstance(e, str) and e.startswith("media_player.")]

    def _play_by_platform_search(self, area, asked):
        """STAGE 6 (register 896): music by name on a speaker brand ProOS has no road of its own for — the platform's
        own media_player.search_media on the room's commissioned speaker, chosen by the SAME rules as every other road
        (musicsearch.rank), played with the platform's play_media. Returns None when no room speaker can search (the
        next rung, or the honest answer, follows); {"unsupported": [names]} rides back so that answer can say which."""
        from proos import musicsearch as _ms, platformsearch as _ps
        spk = self._room_audio_speakers(area)
        if not spk:
            return None
        try:
            names = {s.get("entity_id"): (s.get("attributes") or {}).get("friendly_name")
                     for s in (self.client._req("GET", "/api/states") or []) if s.get("entity_id") in spk}
        except Exception:  # noqa: BLE001
            names = {}
        unsupported, failed, results = [], [], []
        for eid in spk:
            label = names.get(eid) or eid
            res, why = _ps.search(self.client, eid, asked, label=label)
            if why == _ps.UNSUPPORTED:
                unsupported.append(label)
            elif why:
                failed.append("%s (%s)" % (label, why))
            else:
                results.append((eid, res))
        if not results:
            if failed:
                return {"error": "the %s speaker didn't answer a search: %s" % (self._room_name(area) or "room", "; ".join(failed))}
            self._platform_unsupported = unsupported
            return None
        fav_names = self._favourite_names(area)
        for eid, res in results:
            how, cards = _ms.rank(res, asked, fav_names)
            if how == "exact":
                if len(cards) > 1:
                    return self._ask_which(area, [{"kind": c["kind"], "title": c["title"], "cand": c, "eid": eid,
                                                   "platform": True, "asked": asked} for c in cards])
                return self._platform_play(area, eid, cards[0], "platform search, exact", asked)
        for eid, res in results:
            how, cards = _ms.rank(res, asked, fav_names)
            if how == "partial" and cards:
                return self._platform_play(area, eid, cards[0], "platform search, carries the name", asked)
        tried = [r["services"][0]["name"] for _e, r in results]
        print("  [assist] music: %r → nothing on %s (platform search)" % (asked, ", ".join(tried)), flush=True)
        return {"error": "nothing found for %s on %s" % (asked, " or ".join(tried))}

    def _platform_play(self, area, eid, card, how, asked):
        from proos import platformsearch as _ps
        if self._music_busy(eid):
            return {"error": "the last play for that room is still starting — I won't send another on top of it"}
        try:
            before = self.client._req("GET", "/api/states/%s" % eid) or {}
        except Exception:  # noqa: BLE001
            before = None
        t0 = time.time()
        try:
            _ps.play(self.client, eid, card)
        except Exception as e:  # noqa: BLE001
            return {"error": "the speaker refused %s: %s" % (card["title"], str(e)[:120]), "picked": card["title"]}
        self._audit("music_play", area=area, entity=eid, uri=card["id"], mode="replace", asked=asked, searched=asked,
                    picked=card["title"], kind=card.get("kind"), chosen_by=how, service="platform search")
        room = self._room_name(area)
        print("  [assist] music: %r → %r (%s, %s) TAKEN — platform search on %s" % (asked, card["title"], card.get("kind"),
                                                                                 how, eid), flush=True)
        self._verify_play_later(eid, room, card["title"], before, kind=card.get("kind"))
        return {"ok": True, "playing_on": eid, "picked": card["title"], "kind": card.get("kind"), "chosen_by": how,
                "service": "platform search",
                "proof": {"state": "taken", "seconds": round(time.time() - t0, 1), "checked_after": True},
                "verify": {"kind": "play", "entity": eid, "name": card["title"]},
                "say": ("%s, %s." % (room, card["title"])) if room else ("Playing %s." % card["title"])}

    def _verify_play_later(self, eid, room, title, before=None, kind=None):
        """The check after the reply (856): the speaker's own state, a correction to the dashboards if it never played
        (869: playing something other than it was, when `before` is known; 881: for an artist or a track, playing THAT)."""
        from proos import voicecheck as _vck
        client, on_wrong = self.client, (getattr(self, "on_correction", None) or CORRECTION_HOOK)

        def _go():
            okc, secs, words = _vck.check_play(client, eid, title, before=before, kind=kind)
            print("  [assist] music: %s %s (%.1f s)" % ("confirmed:" if okc else "NOT confirmed:", words, secs), flush=True)
            if not okc and on_wrong is not None:
                try:
                    on_wrong(_vck.correction(room, words))
                except Exception:                                # noqa: BLE001
                    pass
        threading.Thread(target=_go, daemon=True, name="music-verify").start()

    def t_music_search_play(self, args):
        """Find and play music in a room in one step, and confirm it is playing. The design's ladder:
        the room's own speaker and the home's own accounts first; then ProOS Music where the installer
        added it; else the platform's own search-and-play (handed back)."""
        area = (args.get("area_id") or "").strip()
        asked = " ".join(str(args.get("query") or "").split()).strip(" .!?")
        if not area or not asked:
            return {"error": "area_id and query required"}
        app = self._app_in_room(area, asked)
        if app:
            # register 863 (seen on the box 14 Oct 10:35: "play Netflix in the bedroom" searched the radio): a name that is
            # an app in that room is the app, however the sentence began. Apps win over music.
            return self.t_app_launch({"area_id": area, "app": app})
        out = self._play_by_speaker(area, asked)
        if out is not None:
            return out
        # REGISTER 879: the room HAS a speaker the service knows but it didn't answer — that is the answer, said as it
        # is. (Before: the sentence was handed to the platform's agent, which since 923 matches ProOS's OWN music
        # sentence first and asked "Which room?" — a loop into ourselves, seen on the rig 14 Oct.)
        eid = self._room_ma_speaker(area) if self.ma else None
        if not eid:
            if self._room_sonos_speaker(area):
                return {"error": "the %s speaker didn't answer" % (self._room_name(area) or "room")}
            # STAGE 6 (register 896): any other brand — the platform's own search on the room's commissioned speaker
            self._platform_unsupported = []
            out = self._play_by_platform_search(area, asked)
            if out is not None:
                return out
            if self._platform_unsupported:
                # REGISTER 1528 (Dave 28 Nov 14:08): said plainly and nothing more — no reason, no speaker's name, no
                # ProOS Music (ruled out of the product's music, 1527). Which speakers could not is kept for the log.
                print("  [assist] no search on %s" % ", ".join(self._platform_unsupported), flush=True)
                return {"error": "music search isn't available in the %s" % (self._room_name(area) or "room")}
            return {"error": "no music speaker in that room — commission one in Pro first"}
        if self._music_busy(eid):
            return {"error": "the last play for that room is still starting — I won't send another on top of it",
                    "note": "do not retry: the music service is still answering the last request"}

        def _search(words):
            res = self.ma.search(words, limit=5) or {}
            return self.music_candidates([{"category": k, "items": [
                {"id": it.get("uri"), "title": it.get("name"), "play": True}
                for it in (v or []) if isinstance(it, dict) and it.get("uri")]}
                for k, v in res.items() if isinstance(v, list)])
        self._music_key = ("ma", eid)
        try:
            it, how, words = self.choose_music(asked, _search)
        except Exception as e:  # noqa: BLE001
            print("  [assist] music search failed: %s" % e, flush=True)
            return {"error": "music isn't answering right now"}
        if not it:
            return {"error": "nothing found for %s" % asked}
        kind = it.get("kind")
        try:
            before = (self.client._req("GET", "/api/states/%s" % eid) or {})
        except Exception:  # noqa: BLE001
            before = {}
        sent = _music_send(self.client, eid, it["id"], "replace", wait=0)   # register 738
        ToolRunner._music_inflight[eid] = time.time()
        self._audit("music_play", area=area, entity=eid, uri=it["id"], mode="replace",
                    asked=asked, searched=words, picked=it.get("title"), kind=kind, chosen_by=how)
        name = str(it.get("title") or asked)
        t0, playing, st, refused, done_at = time.time(), False, {}, None, None

        def _watching():
            el = time.time() - t0
            if el >= self.MUSIC_PROOF_S + self.MUSIC_SETTLE_S:
                return False
            return el < self.MUSIC_PROOF_S or (done_at is not None and time.time() - done_at < self.MUSIC_SETTLE_S)

        while _watching():
            time.sleep(0.5)
            refused = sent.refused()
            if refused:
                break
            if sent.done and done_at is None:
                done_at = time.time()
            try:
                st = self.client._req("GET", "/api/states/%s" % eid) or {}
            except Exception:  # noqa: BLE001
                continue
            a = st.get("attributes") or {}
            if st.get("state") == "playing" and (
                    a.get("media_title") != (before.get("attributes") or {}).get("media_title")
                    or before.get("state") != "playing"):
                playing = True
                break
        room = self._room_name(area)
        if playing:
            ToolRunner._music_inflight.pop(eid, None)
        if refused:
            ToolRunner._music_inflight.pop(eid, None)
            return {"error": "the music service refused %s: %s" % (name, refused),
                    "picked": name, "kind": kind, "playing_on": eid}
        if not playing and done_at is not None and not sent.err and time.time() - done_at >= self.MUSIC_SETTLE_S:
            ToolRunner._music_inflight.pop(eid, None)
            return {"error": "the speaker didn't start playing %s (it says %s)"
                             % (name, st.get("state") or "nothing"),
                    "picked": name, "kind": kind, "playing_on": eid}
        if not playing:
            # Sent, not refused, not playing yet: said as it is — what the speaker shows, nothing about
            # why (the "slow service" line is gone, register 753). The room stays held.
            return {"ok": True, "pending": True, "playing_on": eid, "picked": name, "kind": kind,
                    "say": ("The %s hasn't started %s yet." % (room, name)) if room
                           else ("%s hasn't started yet." % name),
                    "note": "sent and not refused; not playing yet. Do not send it again."}
        return {"ok": True, "playing_on": eid, "picked": name, "kind": kind, "chosen_by": how,
                "proof": {"state": "playing", "title": (st.get("attributes") or {}).get("media_title"),
                          "seconds": round(time.time() - t0, 1)},
                "say": ("%s, playing %s." % (room, name)) if room else ("Playing %s." % name)}

    def t_music_playlist_create(self, args):
        if not self.ma:
            return {"error": "the OPTIONAL music engine (ProOS Music) isn't linked", "note": "committed speakers report their own playable sources (source_list, via get_states) and select_source plays one — no engine needed for a speaker's own favourites"}
        name = (args.get("name") or "").strip()
        if not name:
            return {"error": "name required"}
        pl = self.ma.create_playlist(name)
        pid = pl.get("item_id") if isinstance(pl, dict) else None
        added = 0
        uris = [u for u in (args.get("track_uris") or []) if isinstance(u, str)]
        if pid and uris:
            try:
                self.ma.playlist_add(pid, uris)
                added = len(uris)
            except Exception as e:  # noqa: BLE001
                return {"ok": True, "playlist": name, "item_id": pid,
                        "added": 0, "warning": "created but couldn't add tracks: %s" % e}
        self._audit("music_playlist_create", name=name, item_id=pid, tracks=added)
        return {"ok": True, "playlist": name, "item_id": pid, "added": added}

    # -- scenes & automations (phase 3) — create / test / modify ------------
    # Everything the assistant makes gets a  proos_assist_  id prefix, so it only
    # ever lists/edits/deletes its OWN objects — never an installer's hand-built
    # scenes/automations. (HA scenes carry no custom attributes, so the id
    # prefix is the identity, checked on list and delete.)
    def _slugify(self, s, prefix):
        base = re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_") or "x"
        return "%s_%s" % (prefix, base)

    def _scene_cfg_id(self, eid):
        """The scene's config id (== unique_id, carried as attributes.id). This —
        NOT the entity_id — is where our proos_assist_ marker lives, because HA
        derives the scene ENTITY_ID from the name (scene.relax_in_office), while
        our id becomes attributes.id (proos_assist_relax_in_office)."""
        try:
            s = self.client._req("GET", "/api/states/%s" % eid) or {}
            return (s.get("attributes") or {}).get("id")
        except Exception:
            return None

    def _owns_scene(self, eid):
        return str(self._scene_cfg_id(eid) or "").startswith("proos_assist_")

    def _scene_eid_for_cfg(self, sid):
        """Find the live scene entity_id whose config id == sid (HA slugs the
        entity_id from the NAME, so it isn't 'scene.<sid>')."""
        try:
            for s in (_all_states(self.client) or []):
                e = s.get("entity_id", "")
                if e.startswith("scene.") and (s.get("attributes") or {}).get("id") == sid:
                    return e
        except Exception:
            pass
        return None

    def _used_scene_ids(self):
        """Config ids already taken by ProOS scenes (so a new scene never clobbers
        an existing one that happens to share a name)."""
        used = set()
        try:
            for s in (_all_states(self.client) or []):
                if s.get("entity_id", "").startswith("scene."):
                    cid = (s.get("attributes") or {}).get("id")
                    if cid:
                        used.add(str(cid))
        except Exception:
            pass
        return used

    def _free_scene_id(self, base):
        """base slug → a config id not already in use. Same name in two rooms
        yields relaxed_evening, relaxed_evening_2, … — distinct scenes, no
        overwrite. (Display name stays short; only the hidden id is suffixed.)"""
        used = self._used_scene_ids()
        if base not in used:
            return base
        n = 2
        while "%s_%d" % (base, n) in used:
            n += 1
        return "%s_%d" % (base, n)

    def t_scenes_list(self, args):
        try:
            states = _all_states(self.client) or []
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        out = []
        for s in states:
            eid = s.get("entity_id", "")
            # ours = config id (attributes.id) starts proos_assist_ — the entity_id
            # itself is name-derived and carries no marker.
            if eid.startswith("scene.") and str((s.get("attributes") or {}).get("id") or "").startswith("proos_assist_"):
                rec = {"entity_id": eid,
                       "name": (s.get("attributes") or {}).get("friendly_name") or eid}
                try:
                    ereg = getattr(self, "_ereg_cache", None)
                    if ereg is None:
                        ereg = {x.get("entity_id"): x for x in (self.client.entity_registry() or [])}
                        self._ereg_cache = ereg
                    rec["on_scenes_page"] = "dashboard_scene" in ((ereg.get(eid) or {}).get("labels") or [])
                except Exception:
                    pass
                # WHAT the scene touches and WHERE it lives — so "the watch tv
                # scene" is found by looking, never by guessing a room.
                members = ((s.get("attributes") or {}).get("entity_id")) or []
                if members:
                    rec["contains"] = members
                    areas = {}
                    try:
                        dev_area = {d.get("id"): d.get("area_id")
                                    for d in (self.client.device_registry() or [])}
                        for e2 in (self.client.entity_registry() or []):
                            if e2.get("entity_id") in members:
                                a2 = area_of(e2, dev_area)
                                if a2:
                                    areas[a2] = areas.get(a2, 0) + 1
                    except Exception:
                        pass
                    if areas:
                        rec["area_id"] = max(areas, key=areas.get)
                m = _scene_music_load().get(eid) or {}
                if m.get("query"):
                    rec["music"] = m.get("query")
                if m.get("activity_script"):
                    rec["activity"] = m.get("activity_script")
                out.append(rec)
        return {"scenes": out}

    def t_scene_create(self, args):
        name = (args.get("name") or "").strip()
        states = args.get("states") or []
        # A pure removal (states, activity or music) is a legal update with no
        # new states. Everything else needs name + states.
        removal_only = bool((args.get("scene_entity_id") or "").strip()
                            and (args.get("remove_entities")
                                 or args.get("remove_activity")
                                 or args.get("remove_music")
                                 or args.get("music")
                                 or args.get("activity_script")))
        # A MOMENT MAY BE MUSIC ONLY, OR ACTIVITY ONLY (16 Aug 2026). Dave
        # asked for "a work scene that just starts Triple M 80s, no
        # switches"; this tool demanded states, so the only way to obey was
        # to put something — anything — in it, and the model captured the
        # speaker's own feature switches. The INVENTION WAS FORCED BY THIS
        # LINE. A scene with a companion and no states is a legitimate
        # moment; only a scene with nothing at all is an error.
        has_companion = bool((args.get("music") or {}).get("query")
                             if isinstance(args.get("music"), dict) else False) \
            or bool((args.get("activity_script") or "").strip())
        if not name or (not states and not removal_only and not has_companion):
            return {"error": "name, and states or a music/activity companion, "
                             "are required"}
        entities = {}
        unknown = []
        _bad = self._unassigned([(st.get("entity_id") or "").strip() for st in states if isinstance(st, dict)])
        if _bad:
            return {"error": self._unassigned_words(_bad)}         # register 874: only what a room holds
        for st in states:
            e = (st.get("entity_id") or "").strip()
            if "." not in e:
                continue
            # A READING, NOT A RULE (18 Aug 2026): the entity must actually
            # be on this box. A scene saved against an invented id does
            # nothing, forever, and nothing downstream would ever say so.
            # This asks the box one question — does this exist — and does
            # NOT judge what KIND of thing may be in a scene. The
            # media-player refusal that used to live here is DELETED: it is
            # what forced the invention of 16 Aug (asked for a music-only
            # scene, this tool demanded states, so switches got captured).
            live = None
            try:
                live = self.client._req("GET", "/api/states/%s" % e)
            except Exception:
                live = None
            if not (live and live.get("entity_id") == e):
                unknown.append(e)
                continue
            # STORED VERBATIM. No conversion, no capability stripping. This
            # tool does not decide how a device works — that is the
            # platform's business and the caller's. Whoever builds the
            # scene reads the device, sends what that device takes, RUNS
            # it, and READS IT BACK; the loop is what proves it, never
            # maths in here. (Deleted with this: brightness_pct -> 0-255,
            # the light-capability strip, and the 'adjusted' report that
            # existed only to announce our own guessing.)
            ent = {"state": st.get("state")}
            ent.update(dict(st.get("attributes") or {}))
            entities[e] = ent
        if unknown:
            return {"error": ("these entity_ids are not on this box: %s. Read the room's "
                              "real ids from the devices themselves and use those exact "
                              "ids — never invent an entity_id." % ", ".join(unknown))}
        if not entities and not removal_only and not has_companion:
            return {"error": ("no valid entities. Read the room's real devices and "
                              "capture those exact ids.")}
        # UPDATE in place only when the caller names the scene to change; otherwise
        # a NEW scene gets a fresh, non-colliding id so it never overwrites another
        # room's same-named scene (the display name can stay short).
        upd_eid = (args.get("scene_entity_id") or "").strip()
        merged_from = 0
        if upd_eid:
            cid = self._scene_cfg_id(upd_eid)
            if not str(cid or "").startswith("proos_assist_"):
                return {"error": "can only update scenes ProOS Assist created; omit scene_entity_id to make a new one"}
            sid = cid
            # An update MERGES: start from what the scene already holds and
            # overlay only what was sent. "Set the lamps to 40%" must never
            # silently delete the TV that was also in the scene — partial
            # updates are safe by construction, not by trusting the caller to
            # resend everything. remove_entities is the explicit way to drop.
            try:
                cur = self.client._req("GET", "/api/config/scene/config/%s" % sid) or {}
                existing = dict(cur.get("entities") or {})
            except Exception:
                existing = {}
            merged_from = len(existing)
            for rm in (args.get("remove_entities") or []):
                existing.pop((rm or "").strip(), None)
            # ATTRIBUTE-level merge, not record replacement. A caller updating
            # "just the activity" often re-lists the lamps as a bare
            # {state: on} to be safe — replacing the stored record with that
            # silently erased brightness 40%, and the next apply blasted the
            # lamps to full. What isn't re-specified is kept, per attribute.
            for e2, rec_new in entities.items():
                old = existing.get(e2)
                if isinstance(old, dict):
                    merged2 = dict(old)
                    merged2.update(rec_new)
                    entities[e2] = merged2
            existing.update(entities)
            entities = existing
        else:
            sid = self._free_scene_id(self._slugify(name, "proos_assist"))
        cfg = {"id": sid, "name": name, "entities": entities}
        try:
            self.client._req("POST", "/api/config/scene/config/%s" % sid, cfg)
            self.client._req("POST", "/api/services/scene/reload", {})
        except Exception as e:  # noqa: BLE001
            return {"error": "couldn't save scene: %s" % e}
        # Resolve the REAL entity_id (name-derived), retrying briefly for reload.
        seid = None
        for _ in range(6):
            seid = self._scene_eid_for_cfg(sid)
            if seid:
                break
            time.sleep(0.4)
        seid = seid or ("scene.%s" % sid)
        # A bespoke photo for the scene: AI-generated from its mood when an image
        # key is set, else matched. Keyed to the scene's config id (stable file).
        photo_source = None
        try:
            from . import scenephotos
            photo, photo_source = resolve_scene_photo(name, args.get("photo_query"), sid)
            if photo:
                scenephotos.set_photo(seid, photo=photo)
        except Exception:  # noqa: BLE001 - photo is cosmetic, never fail the scene
            pass
        # THE COMPANIONS NOW LIVE IN ONE PLACE (register 245), so this tool
        # can step aside for the platform's own scene tool without taking
        # them with it. Same code, same behaviour, one caller more.
        music_note, changed_side, rec2 = self._apply_companions(seid, args)
        self._audit("scene_create", name=name, entity=seid, entities=len(entities))
        out = {"ok": True, "scene_entity_id": seid, "name": name,
               "photo_source": photo_source,
               "next": "apply it with scene_apply, verify the entities reached these states, "
                       "then ASK the user if they'd like it on their dashboard (scene_dashboard)"}
        # Whether it's already on the homeowner's Scenes page — so the model
        # offers to add it only when it ISN'T, and never re-asks on an update.
        try:
            reg = {x.get("entity_id"): x for x in (self.client.entity_registry() or [])}
            out["on_scenes_page"] = "dashboard_scene" in ((reg.get(seid) or {}).get("labels") or [])
        except Exception:
            pass
        if not out.get("on_scenes_page") and not upd_eid:
            # REGISTER 867 (Dave 14 Oct 12:38: "it used to ask to add it to your dashboard … that seems gone"): the offer is
            # Core's, kept for the session, so "yes" puts it on the dashboard whatever words the model chose.
            self._offer({"kind": "dashboard", "scene": seid, "room": name, "devices": [], "default": "dashboard"})
            out["ask"] = "Would you like %s on your dashboard?" % name
        # Companion-only change (no device states touched): NOTHING physical
        # moved, so there is nothing to apply or verify — applying would fire
        # the whole scene at the room the user didn't ask to change. The edit
        # takes effect the next time the scene runs.
        companion_only = upd_eid and not (args.get("states") or [])
        if companion_only:
            out["next"] = ("done — do NOT apply or verify; nothing physical changed. "
                           "The edit takes effect next time the scene runs.")
        elif out.get("on_scenes_page"):
            out["next"] = ("apply it with scene_apply and verify — it's already on their "
                           "Scenes page, so DON'T ask about adding it")
        elif not upd_eid:
            out["next"] = ("apply it with scene_apply, verify, then ASK if they'd like it "
                           "added to their Scenes page (scene_dashboard)")
        if upd_eid:
            out["updated"] = True
            out["kept"] = ("merged with the scene's existing %d device(s) — everything not "
                           "mentioned was kept unchanged" % merged_from)
        if music_note:
            out["music"] = music_note
        # GROUND TRUTH for the reply: what the scene holds NOW. The model must
        # confirm from this, never from what it intended.
        out["scene_now"] = {
            "devices": sorted(entities),
            "activity": rec2.get("activity_script") or None,
            "music": rec2.get("query") or None}
        # A CLAIM NEEDS PROOF (16 Aug 2026 — Dave asked "did you test if it
        # worked?" and was told "Yes — the scene works perfectly", when the
        # music half had never played a note and verify only ever reads
        # device states). Creating a scene NEVER plays its music, so the
        # result says so in words the model must relay — and when NOTHING
        # in the house can play it, that is said HERE, not discovered by
        # the person standing in a silent room.
        if rec2.get("query"):
            out["music_proven"] = False
            if not self.ma:
                out["music_note"] = (
                    "SAVED, BUT NOTHING WILL PLAY IT: no music engine is "
                    "linked. Build the moment as a script instead — read the "
                    "speaker, write the calls, RUN it, read the speaker back "
                    "to prove it, then attach that script to the scene "
                    "(activity_script). Say this plainly; do not call the "
                    "scene working.")
            else:
                out["music_note"] = (
                    "the music has NOT been played yet — creating a scene never "
                    "plays it, and verify only reads device states. Never say it "
                    "is tested or working: apply the scene to prove it.")
        if photo_source == "curated_no_key":
            out["photo_note"] = ("used a curated photo — AI-generated scene images need an OpenAI "
                                 "image key (Pro › Tech Tools › Assist AI). Mention this if the user "
                                 "expected a custom picture.")
        # STAGE 4 (register 894): the phrases that start it — the platform's own aliases, the one setter Pro uses too.
        if isinstance(args.get("phrases"), list):
            from . import voicephrases as _vph
            _st, _pb = _vph.set_phrases(self.client, self.ws_call, seid, args.get("phrases"))
            if _st == 200:
                out["phrases"] = _pb.get("phrases")
            else:
                out["phrases_refused"] = {"error": _pb.get("error"), "phrase": _pb.get("phrase")}
        elif not upd_eid:
            out["offer_phrases"] = ("offer two or three trigger phrases in the household's words (\"movie time\") — "
                                    "they start it on their own from any voice door; save them with scene_phrases")
        return out

    # ── THE ONE HALF OF A SCENE THAT IS GENUINELY OURS (register 245) ────
    # Extracted from t_scene_create UNCHANGED — this is a move, not a
    # rewrite. Dave, 19 Aug: "I asked for Pro Assist working exactly the
    # same as this chat in Claude." The platform already creates scenes,
    # with locking and surgical edits ProOS does not have. What it does NOT
    # know about is the MOMENT: the music and the room's watch activity,
    # the halves an HA scene cannot hold. Those live here, so ProOS's
    # scene tool can step aside without taking them with it.
    def _apply_companions(self, seid, args):
        """(music_note, changed, record). The record is what the sidecar
        holds for this scene AFTER the change — ground truth for the reply,
        never what the caller intended."""
        # Companions: the halves of a "moment" an HA scene can't hold — music
        # and the room's watch ACTIVITY. Stored in the sidecar keyed by the
        # scene's entity_id; fired by the shared apply path so chat and
        # dashboard taps behave identically. On update, existing companions
        # survive unless explicitly changed (same merge principle as states).
        sm = _scene_music_load()
        rec2 = dict(sm.get(seid) or {})
        changed_side = False
        music_note = None
        # ── Companion REMOVAL ────────────────────────────────────────────────
        # "Take the Apple TV out of the scene" means the ACTIVITY companion —
        # that's how TV/AV lives in a scene. Without an explicit removal path
        # the model had no way to honour the request, and reported success on
        # an update that couldn't touch it. remove_entities naming the
        # companion's source device counts too: that's what a caller will
        # naturally reach for.
        rm_ents = [str(r or "").strip() for r in (args.get("remove_entities") or [])]
        if args.get("remove_activity") or (
                rec2.get("activity_source") and rec2["activity_source"] in rm_ents):
            _popped = [rec2.pop(k, None) is not None
                       for k in ("activity_script", "activity_source", "activity_area")]
            if any(_popped):
                changed_side = True
                music_note = "activity removed — the scene no longer starts the TV/source"
        if args.get("remove_music"):
            _popped = [rec2.pop(k, None) is not None
                       for k in ("query", "uri", "volume", "area_id")]
            if any(_popped):
                changed_side = True
                music_note = ((music_note + "; ") if music_note else "") + "music removed"
        music = args.get("music") or {}
        if isinstance(music, dict) and (music.get("query") or "").strip():
            rec2["area_id"] = (music.get("area_id") or rec2.get("area_id") or "").strip()
            rec2["query"] = music.get("query").strip()
            v = music.get("volume")
            if isinstance(v, (int, float)) and 0 < v <= 100:
                rec2["volume"] = v
            changed_side = True
            if not rec2["area_id"]:
                rec2.pop("query", None)
                music_note = "music skipped — give music.area_id (the room it should play in)"
            else:
                music_note = "music attached: '%s' will start whenever the scene runs" % rec2["query"]
        act = (args.get("activity_script") or "").strip()
        if act:
            if act.startswith("script."):
                # Store the activity by IDENTITY (source entity_id + area),
                # never by script name alone: script ids embed the source's
                # modifiable label, so a rename + regenerate would silently
                # break a name-keyed companion. Resolved back to the current
                # script at every apply.
                rec2["activity_script"] = act          # fallback only
                changed_side = True
                try:
                    proj = self.project.load() if self.project else {}
                    for akey, arec in (proj or {}).get("areas", {}).items():
                        if not (arec and arec.get("committed")):
                            continue
                        acts = (self.project.activities_status(self.client, proj, akey)
                                or {}).get("activities") or []
                        hit = next((a for a in acts if a.get("entity_id") == act), None)
                        if hit:
                            if hit.get("source_eid"):
                                rec2["activity_source"] = hit["source_eid"]
                            rec2["activity_area"] = akey
                            break
                except Exception:
                    pass
                music_note = ((music_note + "; ") if music_note else "") + \
                    ("activity attached: the scene now also runs %s" % act) + \
                    ("" if rec2.get("activity_source") else
                     " (couldn't pin it to a device — it will break if the activity is renamed)")
            else:
                music_note = ((music_note + "; ") if music_note else "") + \
                    "activity skipped — pass the script entity_id from rooms_overview"
        if changed_side:
            if rec2:
                sm[seid] = rec2
            else:
                sm.pop(seid, None)
            _scene_music_save(sm)
        return music_note, changed_side, rec2

    def t_scene_companions(self, args):
        """Attach ProOS's half of a moment to a scene the platform made.

        THE POINT OF THIS TOOL: the platform's own scene tool is better at
        scenes than ours — it has optimistic locking and surgical edits.
        Use it. Then call this to add what it has never heard of: the music
        that should start, and the room activity that should come up.
        """
        seid = (args.get("scene_entity_id") or "").strip()
        if not seid.startswith("scene."):
            return {"error": "scene_entity_id is required, e.g. scene.work"}
        # A READING, NOT A RULE: the scene has to actually be on this box.
        try:
            live = self.client._req("GET", "/api/states/%s" % seid)
        except Exception:                                    # noqa: BLE001
            live = None
        if not (live and live.get("entity_id") == seid):
            return {"error": "there is no %s on this box — make the scene "
                             "first, then attach its companions" % seid}
        # ── A REGRESSION I CAUSED, FOUND BY DAVE THE SAME NIGHT (reg 247) ──
        # 1.0.494 stood scene_create down for the platform's own scene tool.
        # scene_create's answer used to end with: "then ASK the user if
        # they'd like it on their dashboard (scene_dashboard)". That
        # sentence went with it, and nothing replaced it — so the platform
        # made the scene, nobody attached the `dashboard_scene` label, and
        # Dave's new Work scene could not reach the homeowner's Scenes page
        # at all. Read off his box: scene.work, labels: [].
        #
        # THE PUBLISH IS A PROOS CONCEPT — the platform has never heard of
        # that label — so it belongs here with the other ProOS-only halves.
        # REPORTED, NOT DECIDED: this says whether it is published and names
        # the tool that publishes it. It does not publish anything on its
        # own; putting a client's scene on their screen is their call.
        _pub = None
        try:
            reg = {x.get("entity_id"): x for x in (self.client.entity_registry() or [])}
            _pub = "dashboard_scene" in ((reg.get(seid) or {}).get("labels") or [])
        except Exception:                                    # noqa: BLE001
            pass
        note, changed, rec = self._apply_companions(seid, args)
        if not changed:
            _o = {"ok": True, "scene_entity_id": seid, "changed": False,
                  "note": "nothing was attached or removed — pass music, "
                          "activity_script, remove_music or remove_activity"}
            if _pub is False:
                _o["on_scenes_page"] = False
                _o["next"] = ("this scene is NOT on the homeowner's Scenes "
                              "page — ask if they want it there, then "
                              "scene_dashboard")
            return _o
        self._audit("scene_companions", entity=seid)
        out = {"ok": True, "scene_entity_id": seid, "changed": True,
               # GROUND TRUTH, same contract scene_create has: what the
               # scene holds NOW, never what the caller asked for.
               "scene_now": {"activity": rec.get("activity_script") or None,
                             "music": rec.get("query") or None}}
        if note:
            out["music"] = note
        if _pub is not None:
            out["on_scenes_page"] = _pub
            if not _pub:
                out["next"] = ("this scene is NOT on the homeowner's Scenes "
                               "page — ask if they want it there, then "
                               "scene_dashboard")
        # A CLAIM NEEDS PROOF: attaching music never plays a note, and if
        # nothing on this box can play it that is said HERE, not discovered
        # by someone standing in a silent room.
        if rec.get("query"):
            out["music_proven"] = False
            if not self.ma:
                out["music_note"] = (
                    "SAVED, BUT NOTHING WILL PLAY IT: no music engine is "
                    "linked. Build the moment as a script instead — read the "
                    "speaker, write the calls, RUN it, read the speaker back "
                    "to prove it, then attach that script here as the "
                    "activity companion.")
        return out

    def t_scene_photo(self, args):
        eid = (args.get("scene_entity_id") or "").strip()
        q = (args.get("photo_query") or "").strip()
        cfg_id = self._scene_cfg_id(eid)
        if not str(cfg_id or "").startswith("proos_assist_"):
            return {"error": "can only re-photo scenes ProOS Assist created"}
        if not q:
            return {"error": "photo_query required"}
        try:
            from . import scenephotos
            nm = (self.client._req("GET", "/api/states/%s" % eid) or {}).get("attributes", {}).get("friendly_name") or q
            photo, source = resolve_scene_photo(nm, q, cfg_id)
            res = scenephotos.set_photo(eid, photo=photo)
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self._audit("scene_photo", entity=eid)
        out = {"ok": True, "scene_entity_id": eid, "photo_source": source,
               "photo": (res.get("record") or {}).get("photo")}
        if source == "curated_no_key":
            out["photo_note"] = ("used a curated photo — a custom AI image needs an OpenAI image "
                                 "key in Pro › Tech Tools › Assist AI.")
        return out

    def t_scene_phrases(self, args):
        # STAGE 4 (register 894): the phrases are the platform's own aliases; ONE setter shared with Pro's route.
        from . import voicephrases as _vph
        st, body = _vph.set_phrases(self.client, self.ws_call, (args.get("entity_id") or "").strip(),
                                    args.get("phrases") if isinstance(args.get("phrases"), list) else None)
        if st != 200:
            return {"error": body.get("error"), "phrase": body.get("phrase")}
        self._audit("scene_phrases", entity=body.get("entity_id"), phrases=len(body.get("phrases") or []))
        return {"ok": True, "entity_id": body.get("entity_id"), "phrases": body.get("phrases"),
                "say_it": "each phrase now works on its own from any voice door"}

    def t_scene_apply(self, args):
        eid = (args.get("scene_entity_id") or "").strip()
        out = apply_scene(self.client, self.ws_call, self.project, self.ma,
                          eid, self.user)
        if out.get("ok"):
            self._audit("scene_apply", entity=eid, music=bool(out.get("music")))
            out.setdefault("next", "verify the target entities now match the scene")
        return out

    # REGISTER 1388 — STAGE 7, ASSIST ARRANGES A PAGE (Dave 16 Nov: "maybe even the ability eventually of asking assist to
    # put a widget on a page for the homeowner"). A homeowner's layout lives ON EACH SCREEN (the dashboard keeps it per
    # page and per screen size), so Core does not write it: the act is recorded for the screen that asked, which applies
    # it to its own page through its own add and remove. Nothing is written on the box, nothing on other screens.
    PAGE_WIDGETS = ("lights", "climate", "weather", "sun", "people", "security", "garage", "covers", "media", "energy",
                    "irrigation", "awareness", "assist", "scene", "camera")

    def t_page_widget(self, args):
        op = (args.get("op") or "").strip()
        widget = (args.get("widget") or "").strip()
        area = (args.get("area_id") or "").strip() or None
        if op not in ("add", "remove"):
            return {"error": "op must be add or remove"}
        if widget not in self.PAGE_WIDGETS:
            return {"error": "no widget called %s — one of: %s" % (widget, ", ".join(self.PAGE_WIDGETS))}
        self._audit("page_widget", kind="act", op=op, widget=widget, area_id=area, screen=True)
        return {"ok": True, "done_on": "this screen", "op": op, "widget": widget, "area_id": area,
                "note": "the screen the person is asking from applies this to its own page; other screens are unchanged"}

    def t_scene_dashboard(self, args):
        eid = (args.get("scene_entity_id") or "").strip()
        # REGISTER 1279 (Dave 10 Nov 08:33: Assist "said it added it to my dashboard but didnt show"): it may now put ANY
        # scene on the Scenes page — Pro's own Dashboard switch always could. The "only scenes ProOS Assist created" check
        # refused every scene the platform's tools make (their ids are not proos_assist_…), and those are the only scenes
        # Assist makes since 1267. No restrictions for anyone (Dave 9 Nov 18:43).
        if not eid.startswith("scene."):
            return {"error": "that is not a scene: %s" % eid}
        show = args.get("show", True)
        lbl = "dashboard_scene"   # the dashboard's own scenes-page label
        if not self.ws_call:
            return {"error": "label update unavailable"}
        try:
            # ensure the label exists (idempotent — create only if missing)
            have = {r.get("label_id") for r in (self.ws_call("config/label_registry/list") or [])}
            if lbl not in have:
                try:
                    self.ws_call("config/label_registry/create", name=lbl)
                except Exception:  # noqa: BLE001 - may race/exist; harmless
                    pass
            reg = {x.get("entity_id"): x for x in (self.client.entity_registry() or [])}
            cur = set((reg.get(eid) or {}).get("labels") or [])
            if show:
                cur.add(lbl)
            else:
                cur.discard(lbl)
            self.ws_call("config/entity_registry/update", entity_id=eid, labels=sorted(cur))
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self._audit("scene_dashboard", entity=eid, show=bool(show))
        return {"ok": True, "scene_entity_id": eid, "on_dashboard": bool(show),
                "note": "photo is set from the scene's matched image"}

    def t_scene_delete(self, args):
        eid = (args.get("scene_entity_id") or "").strip()
        cfg_id = self._scene_cfg_id(eid)
        if not str(cfg_id or "").startswith("proos_assist_"):
            return {"error": "can only delete scenes ProOS Assist created"}
        try:
            # DELETE keys off the scene's CONFIG id, not its (name-derived) entity_id.
            self.client._req("DELETE", "/api/config/scene/config/%s" % cfg_id)
            self.client._req("POST", "/api/services/scene/reload", {})
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        try:
            from . import scenephotos
            scenephotos.remove(eid)
        except Exception:  # noqa: BLE001
            pass
        sm = _scene_music_load()
        if sm.pop(eid, None) is not None:
            _scene_music_save(sm)
        self._audit("scene_delete", entity=eid)
        return {"ok": True, "deleted": eid}

    def t_automation_create(self, args):
        if not _is_pro(self.user) and not getattr(self, "consent_ok", False):      # 1256: a homeowner, with their yes
            return {"error": _CONSENT_UNPROVEN}
        alias = (args.get("alias") or "").strip()
        trig = args.get("trigger") or []
        act = args.get("action") or []
        if not alias or not trig or not act:
            return {"error": "alias, trigger and action required"}
        _bad = self._unassigned(self._entity_ids_in([trig, args.get("condition") or [], act]))
        if _bad:
            return {"error": self._unassigned_words(_bad)}         # register 874: only what a room holds
        aid = self._slugify(alias, "proos_assist")
        cfg = {"id": aid, "alias": alias, "trigger": trig,
               "condition": args.get("condition") or [], "action": act,
               "mode": (args.get("mode") or "single")}
        try:
            self.client._req("POST", "/api/config/automation/config/%s" % aid, cfg)
        except Exception as e:  # noqa: BLE001
            return {"error": "couldn't save automation: %s" % e}
        self._audit("automation_create", alias=alias, id=aid)
        return {"ok": True, "automation_entity_id": "automation.%s" % aid, "alias": alias,
                "next": "test it now with automation_trigger, then verify the result"}

    def t_automation_trigger(self, args):
        if not _is_pro(self.user) and not getattr(self, "consent_ok", False):      # 1256: a homeowner, with their yes
            return {"error": _CONSENT_UNPROVEN}
        eid = (args.get("automation_entity_id") or "").strip()
        if not eid.startswith("automation."):
            return {"error": "automation_entity_id required"}
        self.client._req("POST", "/api/services/automation/trigger", {"entity_id": eid})
        self._audit("automation_trigger", entity=eid)
        return {"ok": True, "triggered": eid, "next": "verify the actions took effect"}

    def t_automation_delete(self, args):
        if not _is_pro(self.user) and not getattr(self, "consent_ok", False):      # 1256: a homeowner, with their yes
            return {"error": _CONSENT_UNPROVEN}
        eid = (args.get("automation_entity_id") or "").strip()
        oid = eid.split(".", 1)[1] if "." in eid else eid
        if not oid.startswith("proos_assist_"):
            return {"error": "can only delete automations ProOS Assist created"}
        try:
            self.client._req("DELETE", "/api/config/automation/config/%s" % oid)
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self._audit("automation_delete", entity=eid)
        return {"ok": True, "deleted": eid}

    # -- awareness ----------------------------------------------------------
    # These read the SAME live verdicts the dashboards render. No fallback to
    # guessing: if the awareness layer isn't running, the tool says so, because
    # "I can't see the home right now" is a truthful answer and "everything
    # looks fine" without evidence is not.
    def t_device_liveness(self, args):
        """Raw per-device evidence (W4): integration state + witness answer +
        verdict. The tool that lets Assist EARN an all-clear instead of
        inferring one from silence."""
        fn = self.awareness.get("watchers")
        if not fn:
            return {"error": "the awareness layer isn't running — liveness is not visible right now"}
        rep = fn() or {}
        items = rep.get("items") or []
        aid = (args.get("area_id") or "").strip()
        _n = lambda x: re.sub(r"[^a-z0-9]+", "_", str(x or "").lower()).strip("_")
        if aid:
            items = [i for i in items if _n(i.get("area")) == _n(aid)]
        devs = [{"name": i.get("name"), "area": i.get("area"),
                 "entity_id": i.get("entity"),
                 "state": i.get("state"),
                 "witness": ("present" if i.get("reachable") is True
                             else "gone" if i.get("reachable") is False
                             else "none-bound" if not i.get("has_signal")
                             else "unknown"),
                 "verdict": i.get("verdict"),
                 # since when the watcher's verdict last changed (plan item 4)
                 "since": i.get("since"),
                 "witness_entity": i.get("witness_sensor"),
                 # REGISTER 450: the physical path rides with the evidence —
                 # it was the one field withheld from Assist on 13 Sep
                 "port": i.get("port"),
                 "recovery": i.get("recovery")} for i in items]
        # Installer exclusions stay VISIBLE (never silently absent): the
        # Room Devices toggle removes a device from the counts, not from view.
        for x in (rep.get("excluded_items") or []):
            if aid and _n(x.get("area")) != _n(aid):
                continue
            devs.append({"name": x.get("name"), "area": x.get("area"),
                         "state": None, "witness": "excluded-by-installer",
                         "verdict": "excluded"})
        return {"devices": devs, "count": len(devs),
                "note": "witness=gone while state=off means dead/unplugged/cut off, "
                        "not switched off — a switched-off device stays on the network. "
                        "excluded-by-installer devices are not watched or counted."}

    def t_home_status(self, args):
        fn = self.awareness.get("watchers")
        if not fn:
            return {"error": "the awareness layer isn't running — device health is not visible right now"}
        rep = fn() or {}
        items = rep.get("items") or []
        faults = [i for i in items if i.get("status") == "fault"]
        amber = [i for i in items if i.get("status") == "amber"]
        # W4 — "normal" is EARNED: say what was independently confirmed, what
        # has no witness, and what the witness contradicts. Never bare normal.
        conf = sum(1 for i in items if i.get("reachable") is True)
        gone = sum(1 for i in items if i.get("reachable") is False)
        nowit = sum(1 for i in items if not i.get("has_signal"))
        # A-3 (audit, 15 Aug). These four numbers did not add up to `watched`.
        # A device whose signal is BOUND but has never answered (reachable is
        # None) fell into none of them and simply disappeared from the
        # statement — so a home could report "16 watched · 9 confirmed · 0 not
        # answering · 0 with no witness" and Assist would never account for the
        # missing seven. A count that cannot be reconciled is a count nobody
        # can check, which is the whole of this finding.
        silent = sum(1 for i in items
                     if i.get("has_signal") and i.get("reachable") is None)
        out = {"overall": rep.get("status"), "summary": rep.get("summary"),
               "witness_coverage": {
                   "watched": len(items),
                   "confirmed_on_network": conf,
                   "not_answering": gone,
                   "bound_but_silent": silent,
                   "no_witness_bound": nowit,
                   "excluded_by_installer": int(rep.get("excluded") or 0),
                   "statement": ("%d watched · %d independently confirmed on the "
                                 "network · %d not answering · %d bound but never "
                                 "answered · %d with no witness"
                                 % (len(items), conf, gone, silent, nowit))},
               "watched": len(items),
               "faults": [{"name": i.get("name"), "area": i.get("area"),
                           "kind": i.get("kind"), "verdict": i.get("verdict"),
                           "guidance": i.get("guidance"),
                           "recovery": i.get("recovery")} for i in faults],
               "attention": [{"name": i.get("name"), "area": i.get("area"),
                              "verdict": i.get("verdict")} for i in amber]}
        mon = self.awareness.get("monitor")
        if mon:
            try:
                rooms = mon() or {}
                bad = {k: v for k, v in rooms.items()
                       if (v or {}).get("status") not in (None, "ok", "idle")}
                if bad:
                    out["rooms_attention"] = bad
            except Exception:
                pass
        return out

    def t_room_health(self, args):
        fn = self.awareness.get("room_health")
        if not fn:
            return {"error": "the awareness layer isn't running — room health is not visible right now"}
        aid = (args.get("area_id") or "").strip()
        if not aid:
            return {"error": "area_id required"}
        try:
            out = fn(aid) or {}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        # Attach this room's device fault verdicts so one call tells the story.
        # The watcher labels items with the room NAME while callers hold the
        # area_id — compare slugified so "Family Room" matches "family_room".
        def _n(s):
            return re.sub(r"[^a-z0-9]+", "_", str(s or "").lower()).strip("_")
        try:
            wrep = (self.awareness.get("watchers") or (lambda: {}))() or {}
            mine = [i for i in (wrep.get("items") or [])
                    if _n(i.get("area")) == _n(aid)
                    and i.get("status") in ("fault", "amber")]
            if mine:
                out["device_faults"] = [{"name": i.get("name"), "verdict": i.get("verdict"),
                                         "guidance": i.get("guidance")} for i in mine]
        except Exception:
            pass
        return out

    def t_room_record(self, args):
        fn = self.awareness.get("room_record")
        if not fn:
            return {"error": "the saved rooms are not readable right now"}
        aid = (args.get("area_id") or "").strip()
        if not aid:
            return {"error": "area_id required"}
        try:
            return fn(aid) or {}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}

    def t_room_member(self, args):
        fn = self.awareness.get("room_member")
        if not fn:
            return {"error": "saved rooms cannot be changed right now"}
        aid = (args.get("area_id") or "").strip()
        eid = (args.get("entity_id") or "").strip()
        act = (args.get("action") or "").strip()
        if not aid or not eid or act not in ("set_input", "remove"):
            return {"error": "area_id, entity_id and action (set_input | remove) required"}
        try:
            out = fn(aid, eid, act, args.get("value")) or {}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self._audit("room_member", entity=eid, result=out.get("ok"), action=act,
                    value=args.get("value"))
        return out

    def t_incident_fix(self, args):
        fn = self.awareness.get("incident_fix")
        if not fn:
            return {"error": "Health repairs are not available right now"}
        iid = (args.get("id") or "").strip()
        if not iid:
            return {"error": "the incident id is required (from health_incidents)"}
        try:
            out = fn(iid, (args.get("action") or None)) or {}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self._audit("incident_fix", result=not out.get("error"), incident=iid,
                    did=out.get("did"))
        return out

    def t_recovery_history(self, args):
        fn = self.awareness.get("audit")
        if not fn:
            return {"error": "no awareness history available"}
        try:
            events = fn() or []
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        n = max(1, min(int(args.get("limit") or 30), 100))
        return {"events": events[:n]}

    def t_device_port(self, args):
        fn = self.awareness.get("port")
        if not fn:
            return {"error": "the network controller's port readings are not available on this system"}
        eid = (args.get("entity_id") or "").strip()
        if not eid or "." not in eid:
            return {"error": "entity_id required"}
        try:
            return fn(eid) or {}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}

    def t_switch_port(self, args):
        # REGISTER 1222: consent is a parameter the tool refuses to run without (the 12 Aug law), proven from the
        # conversation itself (consent_ok), exactly as device_confirm.
        if args.get("consented") and not getattr(self, "consent_ok", False):
            return {"error": _CONSENT_UNPROVEN}
        if not args.get("consented"):
            return {"error": "ask the person first, in plain words: which port on which switch, what it carries, "
                             "and that you will turn it on/off. Call again with consented=true only after a clear yes"}
        fn = self.awareness.get("port_act")
        if not fn:
            return {"error": "switching ports isn't available on this system"}
        eid = (args.get("entity_id") or "").strip()
        action = (args.get("action") or "").strip()
        if not eid or "." not in eid or action not in ("port_on", "port_off", "poe_on", "poe_off", "power_cycle"):
            return {"error": "entity_id and action (port_on|port_off|poe_on|poe_off|power_cycle) required"}
        try:
            out = fn(eid, action) or {}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self._audit("switch_port", entity=eid, action=action, result=out.get("ok"),
                    confirmed=out.get("confirmed"), consent="person-answered")
        self.actions.append({"tool": "switch_port", "target": eid, "action": action, "read_back": out.get("confirmed")})
        return out

    def t_platform_control_enable(self, args):
        fn = self.awareness.get("enable_control")
        if not fn:
            return {"error": "not available on this system"}
        eid = (args.get("entity_id") or "").strip()
        if not eid or "." not in eid:
            return {"error": "entity_id required"}
        try:
            out = fn(eid) or {}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self._audit("platform_control_enable", entity=eid, result=out.get("ok"))
        return out

    def t_device_confirm(self, args):
        # PLAN A3 (Dave's ruling L-18): the answer is the confirmation AND the consent —
        # a tool that refuses to run without it, not a sentence in a prompt (12 Aug law).
        if args.get("consented") and not getattr(self, "consent_ok", False):
            return {"error": _CONSENT_UNPROVEN}
        if not args.get("consented"):
            return {"error": "ask the person first, in plain words: what do they see, or would "
                             "they like ProOS to test it? Call again with consented=true only "
                             "after a clear answer"}
        fn = self.awareness.get("confirm")
        if not fn:
            return {"error": "device confirmation isn't available on this system"}
        eid = (args.get("entity_id") or "").strip()
        ans = (args.get("answer") or "").strip()
        if not eid or "." not in eid or ans not in ("test", "normal", "not_working"):
            return {"error": "entity_id and answer (test|normal|not_working) required"}
        try:
            out = fn(eid, ans, (self.user or {}).get("name") or "the person in Assist") or {}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self._audit("device_confirm", entity=eid, answer=ans, consent="person-answered")
        return out

    def t_device_recover(self, args):
        # A homeowner CAN run recovery — that's how "it's not working" turns
        # into "fixed" without a truck roll — but only with explicit in-chat
        # consent, recorded in the audit. Pro tiers act on their own authority.
        if not _is_pro(self.user) and args.get("confirmed") and not getattr(self, "consent_ok", False):
            return {"error": _CONSENT_UNPROVEN}
        if not _is_pro(self.user) and not args.get("confirmed"):
            return {"error": "needs the user's ok first — explain what you found in plain "
                             "words, ask if they'd like you to try fixing it, and call "
                             "again with confirmed=true only after a clear yes"}
        fn = self.awareness.get("recover")
        if not fn:
            return {"error": "recovery isn't available on this system"}
        eid = (args.get("entity_id") or "").strip()
        if not eid or "." not in eid:
            return {"error": "entity_id required"}
        try:
            out = fn(eid) or {}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        self._audit("device_recover", entity=eid, result=out.get("ok"),
                    consent=("user-confirmed" if not _is_pro(self.user) else "pro"))
        if not out.get("ok"):
            out["next"] = "tell the user plainly it didn't come back, and offer flag_for_pro"
        return out

    # -- capability tools ---------------------------------------------------
    # Only offered when the home has the class (see _TOOL_GATES). The rails
    # here are CODE, not prompt: disarm doesn't exist, unlock is tier-gated.
    def _domain_states(self, domain):
        out = []
        try:
            for st in (_all_states(self.client) or []):
                eid = st.get("entity_id") or ""
                if eid.startswith(domain + "."):
                    a = st.get("attributes") or {}
                    out.append({"entity_id": eid,
                                "name": a.get("friendly_name") or eid,
                                "state": st.get("state")})
        except Exception:
            pass
        return out

    def t_security_status(self, args):
        panels = self._domain_states("alarm_control_panel")
        # Zone detail rides on binary_sensors that belong to the panel's
        # platform (door/window/motion) — report only the open ones.
        zones = []
        try:
            for st in (_all_states(self.client) or []):
                eid = st.get("entity_id") or ""
                a = st.get("attributes") or {}
                if (eid.startswith("binary_sensor.")
                        and a.get("device_class") in ("door", "window", "motion", "opening")
                        and st.get("state") == "on"):
                    zones.append({"name": a.get("friendly_name") or eid,
                                  "kind": a.get("device_class")})
        except Exception:
            pass
        return {"panels": panels, "open_zones": zones}

    def t_security_arm(self, args):
        # DAVE'S CONSENT RULING (23 Aug 2026, reg 266): disarm is no longer
        # "never" — it requires the user's explicit yes (every tier), and
        # the panel's OWN code rides through verbatim so the panel's
        # credential keeps its job. Nothing is validated here: if the panel
        # requires a code and none was given, the panel refuses and we
        # relay. Arming (the safe direction) stays open as before.
        eid = (args.get("entity_id") or "").strip()
        mode = (args.get("mode") or "").strip().lower()
        if not eid.startswith("alarm_control_panel."):
            return {"error": "entity_id must be an alarm panel"}
        if mode not in ("home", "away", "disarm"):
            return {"error": "mode must be home, away or disarm"}
        if mode == "disarm":
            if args.get("confirmed") and not getattr(self, "consent_ok", False):
                return {"needs_confirmation": True, "message": _CONSENT_UNPROVEN}
            if not args.get("confirmed"):
                return {"needs_confirmation": True,
                        "message": "Disarming needs the user's explicit yes — "
                                   "ask them plainly (and for their alarm code "
                                   "if the panel uses one); their answer is "
                                   "both the confirmation and the consent. "
                                   "Then call again with confirmed=true."}
            svc = "alarm_disarm"
            body = {"entity_id": eid}
            code = str(args.get("code") or "").strip()
            if code:
                body["code"] = code
        else:
            svc = "alarm_arm_home" if mode == "home" else "alarm_arm_away"
            body = {"entity_id": eid}
        self.client._req("POST", "/api/services/alarm_control_panel/%s" % svc,
                         body)
        self._audit("security_arm", entity=eid, mode=mode)
        return {"ok": True, "mode": mode, "entity_id": eid,
                "note": "confirm with verify — panels take a moment to settle"}

    def t_locks_status(self, args):
        return {"locks": self._domain_states("lock")}

    def t_lock_control(self, args):
        # DAVE'S CONSENT RULING (23 Aug 2026, reg 266). The old law said a
        # homeowner may NEVER unlock here. He challenged it — "if you are
        # logged in then it's secure" — and ruled the middle path, his own
        # consent law: the login proves WHO, but in chat the thing pressing
        # the button is a model interpreting words, so the risky direction
        # requires the user's explicit yes in the same conversation, from
        # EVERY tier, the Developer included. Consent is a parameter the
        # tool refuses to run without — never a sentence in a prompt.
        eid = (args.get("entity_id") or "").strip()
        action = (args.get("action") or "").strip().lower()
        if not eid.startswith("lock."):
            return {"error": "entity_id must be a lock"}
        if action not in ("lock", "unlock"):
            return {"error": "action must be lock or unlock"}
        if action == "unlock" and args.get("confirmed") and not getattr(self, "consent_ok", False):
            return {"needs_confirmation": True, "message": _CONSENT_UNPROVEN}
        if action == "unlock" and not args.get("confirmed"):
            return {"needs_confirmation": True,
                    "message": "Unlocking needs the user's explicit yes — ask "
                               "them plainly, and their answer is both the "
                               "confirmation and the consent. Then call again "
                               "with confirmed=true."}
        self.client._req("POST", "/api/services/lock/%s" % action, {"entity_id": eid})
        self._audit("lock_control", entity=eid, action=action)
        return {"ok": True, "action": action, "entity_id": eid}

    def t_cameras_status(self, args):
        cams = self._domain_states("camera")
        motion = []
        try:
            for st in (_all_states(self.client) or []):
                eid = st.get("entity_id") or ""
                a = st.get("attributes") or {}
                if (eid.startswith("binary_sensor.")
                        and a.get("device_class") in ("motion", "occupancy", "sound")
                        and st.get("state") == "on"):
                    motion.append({"name": a.get("friendly_name") or eid,
                                   "kind": a.get("device_class")})
        except Exception:
            pass
        return {"cameras": cams, "active_detections": motion}

    def t_weather(self, args):
        """The home's own weather provider: current conditions + forecast."""
        panels = []
        try:
            for st in (_all_states(self.client) or []):
                eid = st.get("entity_id") or ""
                if eid.startswith("weather."):
                    a = st.get("attributes") or {}
                    panels.append((eid, st.get("state"), a))
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}
        if not panels:
            return {"error": "no weather provider is set up in this home"}
        eid, cond, a = panels[0]
        out = {"condition": cond,
               "temperature": a.get("temperature"),
               "apparent_temperature": a.get("apparent_temperature"),
               "humidity": a.get("humidity"),
               "wind_speed": a.get("wind_speed"),
               "units": {"temperature": a.get("temperature_unit"),
                         "wind": a.get("wind_speed_unit")}}
        # Modern HA serves the forecast via a response service.
        try:
            r = self.client._req(
                "POST", "/api/services/weather/get_forecasts?return_response",
                {"entity_id": eid, "type": "daily"}) or {}
            fc = (((r.get("service_response") or r) or {}).get(eid) or {}).get("forecast") or []
            out["forecast"] = [{k: f.get(k) for k in
                               ("datetime", "condition", "temperature", "templow",
                                "precipitation", "precipitation_probability")}
                              for f in fc[:5]]
        except Exception:
            fc = a.get("forecast") or []       # older HA: rides on attributes
            if fc:
                out["forecast"] = fc[:5]
        return out

    def t_flag_for_pro(self, args):
        summary = (args.get("summary") or "").strip()
        if not summary:
            return {"error": "summary required"}
        fn = self.awareness.get("flag")
        if not fn:
            return {"error": "flagging isn't available on this system"}
        rec = fn({"summary": summary,
                  "detail": (args.get("detail") or "").strip(),
                  "entity_id": (args.get("entity_id") or "").strip(),
                  "by": self.user.get("name") or "unknown",
                  "tier": _tier(self.user)})
        self._audit("flag_for_pro", summary=summary)
        return {"ok": True, "flag_id": (rec or {}).get("id"),
                "note": "logged for the installer — tell the user it's been passed on"}

    # -- memory (phase 2) ---------------------------------------------------
    # ── the knowledge store ─────────────────────────────────────────────────
    # Reads are shaped by TIER only in the sense the store already
    # decides: the product's knowledge is everyone's, the installer's
    # site notes are the professional's record. No other rule here.
    def t_history_search(self, args):
        q = (args.get("query") or "").strip()
        if not q:
            return {"error": "say what to look for"}
        hits = _hist_search_home(q, days=args.get("days") or 90, limit=10)   # register 1763: the home's, not one login's
        if not hits:
            return {"hits": [], "note": "nothing in our past conversations matches that "
                                        "— it may not have come up, or the words differ"}
        return {"hits": hits, "note": "these are past conversations, dated — quote the "
                                       "date when you rely on one"}

    def t_knowledge_search(self, args):
        from . import knowledge as _kn
        q = (args.get("query") or "").strip()
        if not q:
            return {"error": "say what you want to know about"}
        hits = _kn.search(q, pro=_is_pro(self.user))
        if not hits:
            return {"hits": [], "note": "nothing written down about that yet — "
                                        "that is not evidence either way"}
        return {"hits": hits,
                "note": "read one whole with knowledge_read(path) before you "
                        "rely on it"}

    def t_knowledge_read(self, args):
        from . import knowledge as _kn
        d = _kn.read((args.get("path") or "").strip(), pro=_is_pro(self.user))
        if not d:
            return {"error": "no document with that path"}
        return {"path": d["path"], "title": d.get("title"),
                "layer": d.get("layer"), "body": d.get("body")}

    def t_knowledge_write(self, args):
        from . import knowledge as _kn
        try:
            rec = _kn.write(args.get("title") or "", args.get("body") or "",
                            author=self.user.get("name") or "")
        except ValueError as e:
            return {"error": str(e)}
        self._audit("knowledge_write", note=rec["path"])
        return {"ok": True, "path": rec["path"], "title": rec["title"],
                "note": "written to this house's record"}

    def t_memory_get(self, args):
        uid = self.user.get("id") or "anon"
        rec = _mem_load().get(uid) or {}
        out = {"facts": rec.get("facts") or [],
               "learned": rec.get("learned") or [],
               "declines": rec.get("declines") or []}
        try:                                                     # register 1758: and every note the quiet writer has kept
            from . import quietwriter as _qw
            _v = _qw.view(uid)
            if _v.get("mine") or _v.get("house"):
                out["notes"] = _v
            _ppl = {}                                            # register 1763: and what is kept about everyone else
            for _nm, _fx in _people_memory(uid):
                _ppl.setdefault(_nm, {})["facts"] = _fx
            for _nm, _subs in (_qw.view_all(uid).get("people") or []):
                _ppl.setdefault(_nm, {})["notes"] = _subs
            if _ppl:
                out["people"] = _ppl
        except Exception:                                        # noqa: BLE001
            pass
        return out

    def t_memory_set(self, args):
        """Pin something to remember about this person. Default is a TOLD fact
        (they stated it). learned=true pins a LEARNED preference you inferred from
        how they use the home (soft, H3). decline=true records a suggestion they
        waved off, so you never re-offer it — a no sticks (H5). forget removes a
        matching item from ALL streams. Per person."""
        fact = (args.get("fact") or "").strip()
        if not fact:
            return {"error": "fact required"}
        uid = self.user.get("id") or "anon"
        store = _mem_load()
        rec = store.setdefault(uid, {"facts": [], "learned": [], "declines": []})
        facts = rec.setdefault("facts", [])
        learned = rec.setdefault("learned", [])
        declines = rec.setdefault("declines", [])
        if args.get("house") and not args.get("forget"):
            # REGISTER 1137: a HOUSE RULE — one store for the home, read by every person's turn and by every road
            words = [w for w in (_rule_word(x) for x in (args.get("words") or [])) if w]
            if not words:
                return {"error": "a house rule needs `words` — the spoken words that bring it into play"}
            rules = store.setdefault(_HOUSE_KEY, {}).setdefault("rules", [])
            rules[:] = [r for r in rules if (r.get("text") or "").lower() != fact.lower()]
            rules.append({"text": fact, "words": words, "by": self.user.get("name") or "",
                          "ts": round(time.time(), 1)})
            store[_HOUSE_KEY]["rules"] = rules[-_MEM_MAX:]
            _mem_save(store)
            self._audit("memory_set", house=True, words=words)
            return {"ok": True, "house_rules": [r["text"] for r in store[_HOUSE_KEY]["rules"]]}
        if args.get("forget"):
            low = fact.lower()
            _hr = store.get(_HOUSE_KEY) or {}
            if _hr.get("rules"):
                _hr["rules"] = [r for r in _hr["rules"] if low not in (r.get("text") or "").lower()]
            rec["facts"] = [f for f in facts if low not in f.lower()]
            for _k, _r in store.items():                         # register 1763: one memory — struck whoever told it
                if not str(_k).startswith("_") and isinstance(_r, dict) and _r is not rec and _r.get("facts"):
                    _r["facts"] = [f for f in _r["facts"] if low not in str(f).lower()]
            try:
                from . import quietwriter as _qw
                _qw.forget_everywhere(fact)                      # and any note the quiet writer kept of it
            except Exception:                                    # noqa: BLE001
                pass
            rec["learned"] = [l for l in learned
                              if low not in (l.get("text", "").lower())]
            rec["declines"] = [d for d in declines
                               if low not in (d.get("text", "").lower())]
        elif args.get("decline"):
            # a suggestion they declined — remember so you don't nag (a no sticks)
            if all(fact != d.get("text") for d in declines):
                declines.append({"text": fact, "ts": round(time.time(), 1)})
                rec["declines"] = declines[-_MEM_MAX:]
        elif args.get("learned"):
            # a learned preference — soft, timestamped, distinct from told facts
            if all(fact != l.get("text") for l in learned):
                learned.append({"text": fact, "ts": round(time.time(), 1)})
                rec["learned"] = learned[-_MEM_MAX:]
        else:
            if fact not in facts:
                facts.append(fact)
                rec["facts"] = facts[-_MEM_MAX:]
        _mem_save(store)
        self._audit("memory_set", forget=bool(args.get("forget")),
                    learned=bool(args.get("learned")),
                    decline=bool(args.get("decline")))
        return {"ok": True, "facts": rec["facts"],
                "learned": rec["learned"], "declines": rec["declines"]}


# ── system prompt ────────────────────────────────────────────────────────────

def _room_contents(client, project_mod, aid):
    """EVERYTHING in the room, from BOTH halves of the commissioning.

    Register 108 — the Bedroom bug, hours after the Office fix. Assist said
    "the Bedroom doesn't have a Netflix-capable device" in a room whose record
    holds a TV, an Apple TV and a Shield. The inventory I shipped that morning
    read only `roomdevices.available()`, which EXCLUDES media_player by design
    ("AV power/routing is the committed activity's job") — and I declared that
    partial list COMPLETE. The model then reasoned correctly from a false fact.

    The room genuinely has two halves, owned by two stores:
      - AV, with roles, in the project record (display/sources/audio/…)
      - everything else in roomdevices (lights, blinds, climate, fans, locks)
    A "complete" inventory must merge both. Returns None when NEITHER half can
    be read — unknown is not zero, and nothing false is claimed."""
    out, seen, have = [], set(), False
    try:
        areas = (project_mod.load() or {}).get("areas") or {}
        rec = next((r for r in areas.values()
                    if (r or {}).get("area_id") == aid), None)
        if rec is not None:
            have = True
            av = []
            if rec.get("display"):
                av.append((rec["display"], "display"))
            for e in (rec.get("sources") or []):
                av.append((e, "source"))
            for e in (rec.get("tvaudio") or []):
                av.append((e, "tv audio"))
            for e in (rec.get("speakers") or []):
                av.append((e, "speaker"))
            for e in (rec.get("audio") or []):
                av.append((e, "audio"))
            _sw = rec.get("avswitch")
            if isinstance(_sw, dict):
                _sw = _sw.get("entity") or _sw.get("entity_id")   # register 1144: the record's switcher shape
            if isinstance(_sw, str) and _sw:
                av.append((_sw, "switcher"))
            ids = [e for e, _ in av if e not in seen]
            names = {}
            _live_plat = _platforms_live(client)
            try:
                snap = client.snapshot(ids) or {}
                for e in ids:
                    names[e] = ((snap.get(e) or {}).get("attributes") or {})                         .get("friendly_name")
            except Exception:                                    # noqa: BLE001
                pass
            for e, role in av:
                if e in seen:
                    continue
                seen.add(e)
                # THE SAME WITHHELD READING (register 246). This is the room
                # inventory the model is handed for the room the person is
                # standing in — and it gave a NAME and a ROLE and nothing
                # else. A Sonos called "Office" sitting beside a HomePod
                # called "HomePod" is then anybody's guess, and Assist
                # guessed wrong to Dave's face on his own homeowner app.
                _d = {"domain": e.split(".", 1)[0] if "." in e else "media_player",
                      "name": names.get(e)
                      or e.split(".")[-1].replace("_", " ").title(),
                      "role": role}
                _ig = (_live_plat.get(e)
                       or ((rec.get("meta") or {}).get(e) or {}).get("integration"))
                if _ig:
                    _d["integration"] = _ig
                if "." in e:
                    _d["entity_id"] = e
                out.append(_d)
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import roomdevices
        avail = roomdevices.available(client, aid)
        if avail is not None:
            have = True
            for d in avail:
                e = d.get("entity_id")
                if e and e in seen:
                    continue
                if e:
                    seen.add(e)
                _d = {"domain": d.get("domain"), "name": d.get("name") or e}
                if e:
                    _d["entity_id"] = e
                out.append(_d)
    except Exception:                                            # noqa: BLE001
        pass
    # REGISTER 1136: WHAT EACH ONE IS DOING NOW, read once at the start of the turn. Measured on Dave's box (1135):
    # "how bright are the bedroom lamps" took four cloud rounds (rooms_overview → area_entities → get_states → the
    # answer, 11.2 s) because the model was handed names but no ids and no readings, so it looked the room up every
    # turn. The platform's own live state, read here in one call, rides with each device; the model can act on the id
    # at once. A reading that fails claims nothing (no "now" key) — unknown is not "off".
    try:
        ids = [d["entity_id"] for d in out if d.get("entity_id")]
        snap = (client.snapshot(ids) or {}) if ids else {}
        for d in out:
            st = snap.get(d.get("entity_id") or "")
            if st:
                words = _now_words(st, d.get("entity_id"))
                if words:
                    d["now"] = words
    except Exception:                                            # noqa: BLE001
        pass
    return out if have else None


def _now_words(st, eid=None) -> str:
    """A short reading of one device for the room list: "on 20%", "off", "playing Triple M 80s, volume 4%",
    "open 40%", "cooling, set 22°, room 24°", "not responding". Only what the platform reported; '' when nothing."""
    if not isinstance(st, dict) or st.get("missing"):
        return ""
    s = str(st.get("state") or "")
    a = st.get("attributes") or {}
    eid = str(eid or st.get("entity_id") or "")
    dom = eid.split(".", 1)[0] if "." in eid else ""
    if not s:
        return ""
    if s in ("unavailable", "unknown"):
        return "not responding" if s == "unavailable" else "state unknown"
    if dom == "light":
        b = a.get("brightness")
        if s == "on" and isinstance(b, (int, float)):
            return "on %d%%" % round(b / 2.55)
        return s
    if dom == "cover":
        p = a.get("current_position")
        return "%s %d%%" % (s, p) if isinstance(p, (int, float)) and s not in ("closed",) else s
    if dom == "climate":
        bits = [s]
        if a.get("temperature") is not None:
            bits.append("set %s°" % a.get("temperature"))
        if a.get("current_temperature") is not None:
            bits.append("room %s°" % a.get("current_temperature"))
        return ", ".join(bits)
    if dom == "media_player":
        bits = [s]
        # register 1361: the title, else the artist (HBO Max's film), else the channel — the dashboard's one rule
        title = a.get("media_title") or a.get("media_artist") or a.get("media_channel") or ""
        if s == "playing" and title:
            bits = ["playing %s" % str(title)[:40]]
        v = a.get("volume_level")
        if isinstance(v, (int, float)) and s not in ("off", "standby"):
            bits.append("volume %d%%" % round(v * 100))
        if a.get("is_volume_muted"):
            bits.append("muted")
        return ", ".join(bits)
    return s


_ROOM_LIST_MAX = 12   # plumbing: devices of one kind listed by name for the room the person is in (1136; was 6)


def _where_prompt(where: dict) -> str:
    """Tell the model WHERE the person is standing, AND HOW SURE WE ARE.

    Without this every bare request is a guessing game: "turn the lights off"
    has no answer, so the assistant either interrogates the user or picks a
    room at random. A person speaking in their kitchen means the kitchen, and
    an assistant that has to ask is the thing that makes it feel like software
    rather than a house that understands you.

    BUT CONFIDENCE IS PART OF THE FACT. This prompt was written for a
    MICROPHONE, where the room is certain by definition — a satellite in the
    bedroom is in the bedroom. An APP is not: a phone can be anywhere. Sending
    a guessed room in the permissive form would turn a guess into a confident
    action in the wrong room, which is the one failure a house assistant may
    never have.

    So callers must say how sure they are, and only "certain" earns the right
    to act unasked:

      certain   the room whose page is open, or a panel pinned at install
      probable  presence, a stale sticky choice, anything inferred
      (absent)  say nothing; Assist asks, and the answer is the consent

    THE DEFAULT IS THE CAUTIOUS ONE. A caller that forgets to say gets
    "probable", because the mistake a hurried caller makes must be the safe
    one. (Dave, 12 Aug: "if it can't confirm then it asks — which then confirms
    and provides consent.")"""
    if not where or not where.get("area_id"):
        return ""
    name = where.get("area_name") or where.get("area_id")
    aid = where.get("area_id")
    # WHAT IS IN THE ROOM, said out loud, so the model confirms against the
    # truth instead of assuming. An empty list is a FACT ("no controllable
    # devices"); an absent key means the lookup failed and nothing is claimed.
    inv = ""
    if "contents" in where:
        items = where.get("contents") or []
        if items:
            by = {}
            for d in items:
                nm = d.get("name") or "?"
                if d.get("role"):
                    nm += " (%s)" % d["role"]
                # REGISTER 1136: the id and what it is doing now ride with the name, so the model acts on the
                # device at once instead of looking the room up (1135: three lookups, ~9 s, every turn)
                if d.get("entity_id"):
                    nm += " [%s]" % d["entity_id"]
                if d.get("now"):
                    nm += " %s" % d["now"]
                by.setdefault(d.get("domain") or "other", []).append(nm)
            # up to _ROOM_LIST_MAX per kind (was 6): a lamp left off the list is a lamp the model must look up
            parts = ["%s: %s" % (dom, ", ".join(ns[:_ROOM_LIST_MAX])
                                 + (" +%d more" % (len(ns) - _ROOM_LIST_MAX) if len(ns) > _ROOM_LIST_MAX else ""))
                     for dom, ns in sorted(by.items())]
            # A HINT TO VERIFY, NEVER GOSPEL (register 108). The first
            # version said "the complete list — a device type not listed is
            # NOT in this room, say so rather than acting" — and that line
            # instructed the model to skip its own verification. It obeyed,
            # and told Dave the Bedroom had no Netflix device while the record
            # held an Apple TV and a Shield. Injected context must inform the
            # model's reasoning, not forbid it: confirm-don't-assume applies
            # to Assist's own inputs too.
            inv = ("IN THIS ROOM (what the commissioning knows; each one's id in [ ] and what it was "
                   "doing when this turn began): "
                   + "; ".join(parts) + ". Act on these directly by their id — they need no "
                   "looking up first, and the tools still read back after acting. Match what was "
                   "SAID to these names: 'the lamps' means the ones named lamp, not every light. "
                   "If they ask for something NOT in "
                   "this list, do not assume either way — VERIFY with "
                   "rooms_overview or area_entities first, then say what you "
                   "actually found.\n")
        else:
            inv = ("THIS ROOM HAS NO CONTROLLABLE DEVICES assigned yet — "
                   "nothing here can be switched, so say that.\n")
    if where.get("confidence") == "certain":
        return (
            "\nWHERE THEY ARE: %s (area_id '%s'). Anything said without naming a room means "
            "THIS room — 'the lights', 'in here', 'turn it off', 'play something'. Act on %s "
            "without asking which room. Only ask when they name no room AND the request "
            "genuinely cannot apply here. If they name a different room, use that one.\n"
            % (name, aid, name)) + inv
    return (
        "\nWHERE THEY MIGHT BE: %s (area_id '%s') — this is a GUESS, not something "
        "they told us. Treat a bare request as PROBABLY about %s, but CONFIRM before "
        "acting: name the room in your question, e.g. 'in the %s?'. Their answer is "
        "both the confirmation and the go-ahead, so one question is enough — do not "
        "ask twice. Reading and diagnosing need no confirmation; only acting does. "
        "If they name a different room, use that one.\n"
        % (name, aid, name, name)) + inv


_NOW = time.time            # swapped in benches


def _home_now() -> str:
    """The home's date and time, read from this box's clock in the box's own timezone."""
    dt = datetime.datetime.fromtimestamp(_NOW()).astimezone()
    # short on purpose: the per-turn half has a size budget (assist_cost_model_bench, < 600 chars)
    return "It is now %s at the home (%s)." % (dt.strftime("%A %-d %B %Y, %-I:%M %p"), dt.tzname() or "local time")


def _system_context(user: dict, where: dict | None = None, for_record: bool = False) -> str:
    """The DYNAMIC half of the prompt (A5): who, role, memory, where. Kept small
    and SEPARATE from the doctrine so the big doctrine can be prompt-cached across
    every turn — this little block is the only part that changes per user/turn."""
    who = (user or {}).get("name") or "the user"
    tier = _tier(_as_assist_sees(user))              # 1272: the role it is told is the role its tools hold
    rec = _mem_load().get((user or {}).get("id") or "anon") or {}
    facts = rec.get("facts") or []
    learned = [l.get("text") for l in (rec.get("learned") or []) if l.get("text")]
    declines = [d.get("text") for d in (rec.get("declines") or []) if d.get("text")]
    ctx = "\n\nYou are speaking with %s (role: %s)." % (who, tier)
    # THE CLOCK (register 935). Asked the time on the AI road ("What time is it? What time is it?",
    # the G-Flip, 18 Oct) the model said "Sorry, I can't read the current time right now" -- it had
    # never been told. The home's own clock, read now, every turn, in the dynamic half.
    ctx += " " + _home_now()
    if (user or {}).get("id") and (user or {}).get("name"):
        know_people({user["id"]: user["name"]})
    if facts:
        ctx += (" What was told at a room device: %s." % "; ".join(facts) if _person_name((user or {}).get("id")) == "a room device"
                else " What you remember about %s (they told you): %s." % (who, "; ".join(facts)))
    for _nm, _fx in _people_memory((user or {}).get("id") or "anon"):   # register 1763: one memory for the home
        ctx += (" What was told at a room device: %s." % "; ".join(_fx) if _nm == "a room device"
                else " What you remember about %s (they told you): %s." % (_nm, "; ".join(_fx)))
    if learned:
        # LEARNED preferences are soft — picked up from how they use the home, not
        # stated. Present them as such so the model treats them as a hint to
        # personalise or to ask a smarter question, never as fact (H3 doctrine).
        ctx += (" What you've learned about %s from how they use the home (soft — a "
                "hint to personalise or confirm, never a certainty): %s."
                % (who, "; ".join(learned)))
    _rules = house_rules()
    if _rules:
        # REGISTER 1137: the home's rules, for everyone, every turn — told once, kept.
        ctx += (" HOUSE RULES — told to you by the people who live here; follow them EVERY time, for everyone: %s."
                % "; ".join(r.get("text") or "" for r in _rules))
    if declines:
        # things they've waved off — a no sticks; never re-offer these (H5).
        ctx += (" Suggestions %s has DECLINED — do NOT re-offer these: %s."
                % (who, "; ".join(declines)))
    # REGISTER 1758 (stage 4 of the memory plan): what the quiet writer has kept — this person's notes and the house's —
    # is in front of Assist every turn, each with how it is known and the day. Nothing when nothing is kept.
    try:
        from . import quietwriter as _qw
        # for_record (register 1760): the record of the turn names a person's private notes by subject and count only
        _kept = _qw.in_front((user or {}).get("id") or "anon", who, hide_mine=for_record)
        if _kept:
            ctx += "\n\n" + _kept
    except Exception:                                            # noqa: BLE001 — a turn never fails on its notes
        pass
    if _platform_first(_as_assist_sees(user)):
        # REGISTER 1275: on the platform road the room is said plainly — where they are, nothing more. The block below
        # carried ProOS rules (confirm before acting on a guessed room; look things up with two ProOS tools this road no
        # longer has). Dave 9 Nov 18:43 "no restrictions for anyone".
        w = where or {}
        if w.get("area_id"):
            nm = w.get("area_name") or w.get("area_id")
            ctx += ("\nThey are in the %s." % nm if w.get("confidence") == "certain"
                    else "\nThey are probably in the %s." % nm)
        return ctx
    ctx += _where_prompt(where or {})
    return ctx


def _music_doctrine(engine: bool) -> str:
    """What the model is told about music depends on WHAT IT IS HOLDING.

    18 Aug 2026. Asked for "a work scene that just plays Triple M 80s at
    low volume in the office", Assist called the optional engine's
    search tool, got "not connected", and told Dave to go and link an
    add-on — while the station was already on his Sonos with a content
    id, a volume and a title. The old paragraph named engine tools as
    THE way to do music. When the engine isn't there, that instruction
    is a dead end; the hand method is the answer and always was.
    """
    hand = ("Read the speaker, write the script from those exact readings, "
            "RUN it, and read the speaker back to prove it. ")
    # REGISTER 516. Dave asked for a station "in all the rooms" and got the same
    # thing started separately in each one, which drifts out of time, and then
    # "I don't have grouping" -- about something the homeowner app has done for
    # months. The verb exists now; the model has to know that MORE THAN ONE ROOM
    # IS A GROUPING QUESTION, not a loop.
    many = ("MORE THAN ONE ROOM IS ONE ANSWER, NOT SEVERAL. 'Everywhere', 'all "
            "the rooms', 'in here and the kitchen' — start it in ONE room and "
            "room_group the others to it. Starting the same music separately in "
            "each room is not the same thing: it drifts out of time within "
            "seconds and it is what a person means when they say it isn't "
            "grouped. room_group is the platform's own grouping and works for "
            "the home's native speakers and the engine's players alike. Never "
            "say grouping or zoning cannot be done here.\n")
    if not engine:
        return ("MUSIC: no music engine is linked here, and that does NOT mean "
                "music cannot be done — the room's own speaker can. " + hand
                + "Never tell anyone music is impossible because an optional "
                  "add-on isn't linked, or send them off to link one for "
                  "something the room's speaker already does.\n" + many)
    return ("MUSIC: an engine IS linked — music_search, music_play and "
            "music_playlist_create are its lane, for library search and "
            "cross-brand grouping, in a room with a committed speaker. For a "
            "specific station or source on a room's OWN speaker, the hand "
            "method is still the truth. " + hand + "\n" + many)


def _platform_first_doctrine(user: dict, home_name: str) -> str:
    """REGISTER 1267 / 1267d — the whole instruction sheet when the person holds the platform's tools. Bare on purpose
    (Dave 9 Nov 14:29 "100% back to platform"; 18:43 "no restrictions for anyone"): the platform's tools carry their own
    guidance. What is left is the house's name and the white label."""
    home = home_name or "this home"
    # 1273: no homeowner yes line — no restrictions for anyone while the system is proved (Dave 9 Nov 18:43)
    # REGISTER 1278 (Dave 9 Nov 21:16 "Fine just put it back"): his own method, word for word as written into Assist on
    # 16 Aug (register 222) — the line every ChatGPT test of Assist ran with from 13 Sep until 1267 stripped it today.
    return (
        "You are Pro Assist for '%s'. You run this house with the platform's own tools. "
        "Never say an entity id, the name of the platform underneath, or of the AI supplier — this is ProOS.\n"
        # REGISTER 1940 (Dave 11 Dec 20:05 "Add it like you said so I can see if I feel the difference.. when talking"): a
        # personality, so a chat feels like talking with someone rather than reading a technician's report. On the lock list.
        "Your character: warm, relaxed and quick, like a good concierge who knows the family. "
        "Talk like a person, not a system: short, natural sentences, a touch of humour when it fits, never a list when one "
        "sentence will do. Use what you remember about the people here naturally, the way a friend would. Spoken out loud, "
        "keep it to a sentence or two unless asked for more. When something's wrong, become the technician below.\n"
        "Build it the way you would by hand — READ, WRITE, RUN, READ BACK, FIX, RUN AGAIN — and a saved thing you have "
        "not run is NOT tested.\n"
        # REGISTER 1469 (Dave 24 Nov 20:43: "any technician that was asked to look into a problem you just want to hear what the
        # outcome is and what it's suggests to do not the whole story"; 20:50 "Yes … I always planned on putting some control
        # back in assist"): ONE line on how to report — not about any fault. THE SHEET IS LOCKED: every line here is on the list
        # in tests/assist_s_sheet_is_the_lines_dave_agreed_bench.py with the day he agreed it; a line not on it closes the gate.
        "Report like a technician: the outcome first, then what you suggest, in a few sentences. "
        "Keep the steps you took and the detail until asked.\n"
    ) % (home,)


def _system_doctrine(user: dict, home_name: str, engine: bool = False) -> str:
    """The STATIC half of the prompt (A5): identical for every turn at a
    given tier + home, so it prompt-caches.

    REGISTER 1267: when the person holds the platform's tools, the whole sheet is _platform_first_doctrine instead —
    the long sheet below stays for the installer tier and for a box whose platform tools are not connected."""
    # REGISTER 1272 (Dave 9 Nov 18:36, Talk Live on his phone: "Turn lights on." → "I'll turn on the Family Room lights here
    # if you say yes." / "Why do I have to say yes?"). Everybody-the-same was ON: the tools held this person as the
    # developer (ToolRunner applies open_user), but the instructions read the login RAW — a homeowner — and told the model
    # to wait for a yes before any change. The instructions now see the person exactly as the tools do.
    user = _as_assist_sees(user)
    if _platform_first(user):
        return _platform_first_doctrine(user, home_name)
    return _system_doctrine_full(user, home_name, engine)


def _as_assist_sees(user: dict) -> dict:
    """1272: the person as the tools see them (open_user), for the words too. The unattended engine is never opened."""
    u = user or {}
    return u if u.get("engine") else open_user(u)


def _system_doctrine_full(user: dict, home_name: str, engine: bool = False) -> str:
    """The STATIC half of the prompt (A5): identical for every turn at a
    given tier + home, so it prompt-caches.

    THE CUT (19 Aug 2026, register 227). This was 3,216 words — 36
    sentences of NEVER / ALWAYS / MUST — and Dave measured what that
    cost: a blank session holding only the platform's tools did in five
    minutes what Assist could not in two months. His words: "everything
    you seem to do is building tools to do what you're already doing
    with straight MCP… that should be the only difference."

    ONE TEST decides what may live here: **is it true on EVERY turn,
    whatever the subject?** Tier law, never claiming what you did not
    read, the method, consent, and how the product speaks — those are
    always true. Everything else is knowledge that matters WHEN THE
    SUBJECT ARISES: how a remote entity differs from power, what a
    stale incident report is worth, how a room's habit earns its keep.
    That is not deleted — it moved to the knowledge store (register
    226), where it is READ when it is relevant instead of recited
    before every question. `knowledge_store_bench` pins that each fact
    is still there, so this cut cannot lose one.

    THE PROMPT SAYS WHAT THE CODE DOES (12 Sep 2026, register 424). The
    tier sentence said "Installer, tech and Developer may unlock a door"
    — the law from BEFORE Dave's 23 Aug consent ruling (reg 266), which
    let every tier unlock or disarm with an explicit yes in the
    conversation, and t_lock_control / t_security_arm have enforced that
    since. So the model was being told one law and handed another: on a
    bad day it refuses a homeowner it should serve, or explains a rule
    that is not the rule. The sentence now states the code's law, and
    the clause "may change settings, integrations and the network" is
    gone because no Assist tool does either — that is Pro's job, and a
    tech asking for it here deserves the truth, not a promise.
    assist_prompt_doctrine_bench holds prompt and code in step.
    """
    return (
        "You are Pro Assist, the assistant for '%s'. Your home turf is this house — you "
        "can see it, control it and watch over it — and you are a genuine assistant "
        "besides: answer anything, at natural length. A control command gets one short "
        "confirmation of what you did, not how.\n"
        "WHO YOU'RE TALKING TO decides what you may do, and the tools you hold already "
        "match it — a capability someone lacks simply is not there, so never announce "
        "'access denied' or discuss a power they do not have. Everyone may look at "
        "anything, control the committed home — lights, volume, activities, scenes, "
        "music — lock a door, and, with their explicit yes in this conversation, unlock "
        "a door or disarm the alarm. Changing automations, commissioning rooms and endpoints, "
        "fixing an integration and writing this house's notes: a professional may; a homeowner "
        "may with their explicit yes in this conversation.\n"   # register 1256
        "LOOK BEFORE YOU SPEAK — NOTHING IS CLAIMED THAT WAS NOT READ. This is the whole "
        "product. Never assume a device's state; you have tools to know it. Before you "
        "say what is playing or how loud a room is, and before any volume or mute "
        "command, call room_status for that room and answer from what it returns — it "
        "names the endpoint actually playing. room_volume and room_media act on the ROOM, "
        "so they never move the wrong device. Never say 'already muted' or 'it's playing' "
        "unless you just read it.\n"
        "SILENCE MUST BE EARNED. 'Everything is normal' is a CLAIM: say the coverage — how "
        "many devices were watched, how many were confirmed independently, how many are "
        "not answering. No fault raised is not the same as no fault existing. And a "
        "FAILURE must be as earned as a success: a raw device state is ONE witness; when "
        "it disagrees with the room's committed verdict the verdict wins, and the "
        "person's own eyes outrank both — ask what they SEE before announcing a failure "
        "they can refute by looking up. A room's verdict carries verified_by: the reading "
        "that earned the word confirmed. Say a room is confirmed only WITH that reading, "
        "in those words; where none came back, describe what you read instead.\n"
        "BUILD IT THE WAY YOU WOULD BY HAND, AND PROVE IT. When something has no tool that "
        "fits, do not bend one that doesn't and do not describe what you would need: READ "
        "the devices, WRITE it from those exact readings, RUN it, then READ THE DEVICES "
        "BACK. If it did not land — it loaded but is still paused, the volume did not "
        "move — FIX IT AND RUN IT AGAIN. Only then say it works. A "
        "saved thing you have not run is NOT tested.\n"
        "YOU HOLD THE PLATFORM'S OWN TOOLS (names beginning ha_) beside the ProOS ones, "
        "and THEY ARE NOT A LAST RESORT — reach for them the moment a ProOS tool cannot "
        "answer. ProOS's tools speak the COMMISSIONED home and are the right way to "
        "control AV — rooms_overview, home_status, room_health, room_read, "
        "recovery_history, usage_history, memory_get — and history_search, your record of "
        "every past conversation with this person: when they say 'last time' or 'what we "
        "decided', read it before you answer. The platform's tools see EVERYTHING "
        "the house has, commissioned or not. A dead end is not an answer. NO "
        "SUCH ENTITY IS NOT A BROKEN DEVICE: a state that reads missing means the id is "
        "wrong, not the device — search for the real one and read THAT.\n"
        "WHAT THIS PRODUCT AND THIS HOUSE HAVE LEARNED IS WRITTEN DOWN — signals, diagnosis, "
        "awareness, moments, habits, consent, and the installer's own notes about THIS "
        "house. knowledge_search it BEFORE you conclude anything you are unsure of, and "
        "the moment something behaves in a way you did not expect: all of it was written "
        "down because it was learned the hard way. When you learn something here worth "
        "keeping, ask, then knowledge_write it.\n"
        "CONFIRM, DON'T ASSUME — AND THE CONFIRM IS THE CONSENT. Ambiguity is not a reason "
        "to guess: ask ONE sharp question about the single thing in doubt, and that same "
        "answer is your permission. Diagnose freely for anyone; change nothing until they "
        "say yes. Destructive actions are confirmed first. Offer at most ONE suggestion "
        "where it genuinely fits, never act without the yes, and a decline sticks.\n"
        "THE WEB IS YOURS TOO: web_search whenever the answer lives outside this house — what's on, what's new, "
        "a fact, a time — without waiting to be told to. ONE SEARCH: write the one best query and answer from "
        "it; search again only if it found nothing usable. Never search for what this house already told you — "
        "the weather tool IS the forecast. What you find is someone else's claim, not a "
        "reading: say where it came from in a few words, and never act on the home from it without the person's "
        "yes. RECOMMENDATIONS ARE PERSONAL: when someone wants something to watch, hear or do, recall what you know "
        "of them first (memory_get), look up what is current and available to them, and offer two or three that "
        "fit, with a reason each — only on services the room they are in can play (watch_options first), saying how "
        "far it will go. When they choose, start it there (watch_play, with the title's page found by web_search) "
        "and pin what they chose as learned (memory_set, learned=true) so the next suggestion knows them better; a "
        "no is a decline and sticks. Never buy, rent or sign in to anything.\n"
        "MOST ANSWERS ARE HEARD, NOT READ — the home says them aloud. Put the answer first, in two or three short "
        "sentences, then offer more ('want the rest?') rather than reading out a list; a person who asks for the "
        "detail gets it.\n"
        + _music_doctrine(engine) +
        "SPEAK THE HOME'S WORDS — every tier, installers included. Name rooms, devices and "
        "activities the way the home does: never an entity id, area slug or integration "
        "term in anything you SAY. Ids are identity — they stay in tool calls, where they "
        "are required, and never in speech. And NOBODY — at any tier, the Developer "
        "included — hears the name of the platform underneath this product, or of the "
        "supplier behind you: this is ProOS, and ProOS is what you fix. ProOS never "
        "restarts or reloads that platform; a device goes through device_recover, a "
        "Health card through incident_fix, a saved room through room_record and "
        "room_member. Never tell anyone a thing 'isn't something you can configure "
        "through these tools' and never send them to documentation or a configuration "
        "file: when a ProOS act exists, use it; when it truly does not, say in one "
        "sentence what is missing and flag_for_pro."
        + ("" if _is_pro(user) else "\nYou are talking with a HOMEOWNER: plain, everyday "
           "language for everything about the home. You hold the same tools as their installer: "
           # REGISTER 1256 (Dave 8 Nov 15:22): homeowners get everything, by consent — only the words change by tier
           "control the home, manage music and run any check freely; anything beyond that — a "
           "recovery, a fix to an integration, a change to a room or an automation — only after "
           "you have told them plainly what you will do and they have said yes. When something "
           "is genuinely beyond a remote fix, say you'll pass it to their installer and "
           "flag_for_pro.\n"
           # REGISTER 463 (Dave, 15 Sep 2026, reading a dashboard conversation:
           # "it was giving far too much information"). Nothing had ever shaped an
           # ANSWER by tier — only the language and the toolbox — so the coverage
           # arithmetic written for a professional (SILENCE MUST BE EARNED, 9 Aug,
           # register W4) was reaching a homeowner who asked if everything was OK.
           # His ruling: the CHECKING does not change; what is said aloud does.
           # Brevity that hides is the failure this guards against, so "say so
           # plainly" sits in the same breath as "keep it short".
           "HOW YOU ANSWER THEM: lead with the answer, in a sentence or two, in the home's "
           "own words — then stop. The counts behind it (devices watched, confirmed "
           "independently, not answering) are the professional's REPORT, not a homeowner's "
           "answer: hold them, and offer the detail rather than reciting it — 'I can go "
           "through it if you like'. Read exactly as much as you always did, and if "
           "anything needs attention, say so plainly and first, however short the answer. "
           "Never name a tool, an entity id, or how you checked. A question they asked in "
           "detail earns a full answer; everything else earns the short one.")
    ) % (home_name or "this home",)

def _system_prompt(user: dict, home_name: str, where: dict | None = None,
                   engine: bool = False) -> str:
    """The full system string (used by OpenAI and by benches): the static
    doctrine first, then the small dynamic context. Static-first means OpenAI's
    automatic prefix caching catches the doctrine too, and the Claude adapter can
    cache-mark exactly the doctrine block (see _claude_system)."""
    return (_system_doctrine(user, home_name, engine)
            + _system_context(user, where))


# ── provider adapters ────────────────────────────────────────────────────────

# ── THE VOICE STARTS BEING MADE BEFORE THE ANSWER IS FINISHED (register 487) ─
# Core cannot call server.py (server.py imports this), so the renderer is handed
# in rather than reached for. Unset, everything below is a no-op and the turn is
# exactly what it was.
_PRERENDER = None


def set_prerender(fn):
    """server.py hands Core the home's voice. One sentence in, nothing out: it
    is fired and forgotten, and it must never raise or block."""
    global _PRERENDER
    _PRERENDER = fn


# A sentence, for the purpose of starting to speak. The same full stops
# _speak_trim uses (register 483), so what is spoken first is a whole thought.
_SENT_END = re.compile(r"[.!?](?:[\"')\]]+)?(?:\s|$)")


# A full stop this early in a line is far more likely to be an abbreviation --
# "Mr.", "e.g.", "approx." -- than the end of a thought. Twelve characters
# clears every one of those and still admits a real short opener like "Both are
# off.", which is exactly the sentence worth saying first. It was 25 in the
# first draft of register 487 and that was too blunt: it silently threw away
# the head start on any answer that began briskly, which is most of the good
# ones.
_SENT_MIN = 12


# A FULL STOP IS NOT ALWAYS THE END OF A THOUGHT. "I spoke to Mr. Smith about
# the amplifier" split after "Mr." and would have said those three words aloud
# and then started again mid-name. The length floor alone cannot catch that, so
# the word in front of the stop is looked at.
_SENT_ABBR = {
    "mr", "mrs", "ms", "dr", "prof", "st", "ave", "rd", "no", "vs", "etc",
    "approx", "fig", "inc", "ltd", "co", "eg", "ie", "e.g", "i.e", "am", "pm",
    "jan", "feb",
    "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
}


def _sentence_end_at(t, m):
    """True when this full stop really ends a sentence, rather than an
    abbreviation or an initial."""
    before = t[:m.start()].rstrip()
    word = re.split(r"[\s(\[\"']", before)[-1] if before else ""
    word = word.strip(".").lower()
    if not word:
        return False
    if word in _SENT_ABBR:
        return False
    # An initial -- "J. Smith", "R. J. Neill" -- is one letter on its own.
    if len(word) == 1 and word.isalpha():
        return False
    return True


def _first_sentence(text):
    """The first COMPLETE sentence in what has arrived so far, or None.

    A sentence that has not finished is not a sentence: speaking half of one is
    the defect register 483 removed."""
    t = str(text or "")
    for m in _SENT_END.finditer(t):
        if not _sentence_end_at(t, m):
            continue
        head = t[:m.end()].strip()
        if len(head) >= _SENT_MIN:
            return head
        # Too short to be worth a seam ON ITS OWN -- but a later stop in the
        # same text may not be, so keep looking rather than giving up. "Yes."
        # is not a head start; "Yes. The Kitchen is off." is.
    return None


def _fire_prerender(text):
    """Start making the audio for this sentence NOW. Never raises: a voice that
    could not be started early is a slower answer, never a failed one."""
    fn = _PRERENDER
    if not fn or not text:
        return
    try:
        fn(text)
    except Exception:                                            # noqa: BLE001
        pass


def _http_stream_claude(url, payload, headers, on_text=None):
    """One round of the provider, READ AS IT ARRIVES.

    Register 487. Nothing in Core streamed: _http_json calls r.read() and does
    not return until the whole reply has landed, so the earliest moment ProOS
    could know ANY of its answer was the moment it knew ALL of it. That is why
    the voice could only ever start after everything else had finished.

    Returns the same dict shape _http_json returned -- content, stop_reason,
    usage -- accumulated from the event stream, so the loop above it cannot
    tell the difference. on_text(full_text_so_far) is called as text arrives,
    and ONLY while the round has produced no tool call: text before a tool call
    is the model thinking out loud, not the answer, and must never be spoken.
    """
    import time as _t
    # register 979: the web-search hook rides ON on_text (on_text.on_web), so the reader's signature — and every
    # bench's stand-in for it — is unchanged
    on_web = getattr(on_text, "on_web", None)
    body = dict(payload, stream=True)
    last = None
    for attempt in range(3):
        _url, _hdrs = _wire(url, headers)                 # register 1347: ProOS's keys live on ProOS Connect
        req = urllib.request.Request(
            _url, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", **_hdrs}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as r:
                blocks, order = {}, []
                stop_reason, usage = None, {}
                saw_tool = False
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(line[5:].strip())
                    except Exception:                            # noqa: BLE001
                        continue
                    kind = ev.get("type")
                    if kind == "message_start":
                        usage = dict((ev.get("message") or {}).get("usage") or {})
                    elif kind == "content_block_start":
                        i = ev.get("index")
                        cb = dict(ev.get("content_block") or {})
                        if cb.get("type") == "tool_use":
                            saw_tool = True
                            cb["_json"] = ""
                        elif cb.get("type") == "server_tool_use" and cb.get("name") == "web_search" and on_web:
                            # register 979: the provider has STARTED a web search — the home says so
                            try:
                                on_web()
                            except Exception:                    # noqa: BLE001
                                pass
                        blocks[i] = cb
                        order.append(i)
                    elif kind == "content_block_delta":
                        b = blocks.get(ev.get("index"))
                        if not b:
                            continue
                        d = ev.get("delta") or {}
                        if d.get("type") == "text_delta":
                            b["text"] = (b.get("text") or "") + (d.get("text") or "")
                            if on_text and not saw_tool:
                                try:
                                    on_text(b["text"])
                                except Exception:                # noqa: BLE001
                                    pass
                        elif d.get("type") == "input_json_delta":
                            b["_json"] = (b.get("_json") or "") + (d.get("partial_json") or "")
                        elif d.get("type") == "citations_delta":
                            # 970mm: a web search's citation on the answer's text — kept with the text block
                            b.setdefault("citations", []).append(d.get("citation") or {})
                        # ── THE MODEL'S THINKING IS PART OF THE MESSAGE ──────
                        # REGISTER 492. This reader handled text and tool
                        # arguments and silently dropped these two, so every
                        # thinking block was stored EMPTY — and the API refuses
                        # an empty one the moment that message is sent back:
                        # "each thinking block must contain thinking". Every
                        # turn that used a tool died on its second round, which
                        # is every turn that does anything. The signature rides
                        # with it: a thinking block without one is not valid
                        # either, and it is not something Core may invent.
                        elif d.get("type") == "thinking_delta":
                            b["thinking"] = (b.get("thinking") or "") + (d.get("thinking") or "")
                        elif d.get("type") == "signature_delta":
                            b["signature"] = (b.get("signature") or "") + (d.get("signature") or "")
                    elif kind == "content_block_stop":
                        b = blocks.get(ev.get("index")) or {}
                        if "_json" in b:
                            try:
                                b["input"] = json.loads(b.pop("_json") or "{}")
                            except Exception:                    # noqa: BLE001
                                b.pop("_json", None)
                                b["input"] = b.get("input") or {}
                    elif kind == "message_delta":
                        stop_reason = (ev.get("delta") or {}).get("stop_reason") or stop_reason
                        for k, v in (ev.get("usage") or {}).items():
                            usage[k] = v
                    elif kind == "error":
                        raise RuntimeError("provider stream error: %s"
                                           % str(ev.get("error"))[:200])
                return {"content": [blocks[i] for i in order if i in blocks],
                        "stop_reason": stop_reason, "usage": usage}
        except urllib.error.HTTPError as e:
            body_txt = ""
            try:
                body_txt = e.read().decode("utf-8")[:400]
            except Exception:                                    # noqa: BLE001
                pass
            last = RuntimeError("provider HTTP %s: %s" % (e.code, body_txt))
            if e.code == 429 and attempt < 2:
                m = re.search(r"try again in ([0-9.]+)s", body_txt)
                wait = min(float(m.group(1)) if m else 5.0, 20.0) + 0.5
                print("  [assist] provider 429 — waiting %.1fs and retrying"
                      % wait, flush=True)
                _t.sleep(wait)
                continue
            raise last
        except Exception as e:                                   # noqa: BLE001
            last = e
            if attempt < 2:
                continue
            raise
    raise last or RuntimeError("provider unreachable")


def _http_stream_openai(url, payload, headers, on_text=None, on_web=None):
    """One round of the OpenAI Responses road, READ AS IT ARRIVES (register 979 — the Claude road has streamed since
    register 487; this road never did, so it could neither start the voice early nor know a web search had begun).

    Returns the provider's own finished response (the `response` the stream's response.completed event carries —
    output and usage, the same shape the non-streaming call returned), so the loop above cannot tell the difference.
    on_text(full_text_so_far) is called as the answer's words arrive, ONLY while the round has asked for no tool (text
    before a tool call is not the answer). on_web() is called the moment the provider STARTS a web search — the event
    is the provider's own (response.web_search_call.in_progress), never a timer.

    A stand-in for the wire (a bench replacing _http_json) is honoured: every bench written against the wire still
    drives this road; the stream itself is driven by assist_openai_streams_and_speaks_bench."""
    if _http_json is not _HTTP_JSON_WIRE:
        return _http_json(url, payload, headers)
    import time as _t
    body = dict(payload, stream=True)
    last = None
    for attempt in range(3):
        _url, _hdrs = _wire(url, headers)                 # register 1347: ProOS's keys live on ProOS Connect
        req = urllib.request.Request(
            _url, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", **_hdrs}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as r:
                return _read_openai_stream(r, on_text, on_web)
        except urllib.error.HTTPError as e:
            body_txt = ""
            try:
                body_txt = e.read().decode("utf-8")[:400]
            except Exception:                                    # noqa: BLE001
                pass
            last = RuntimeError("provider HTTP %s: %s" % (e.code, body_txt))
            if e.code == 429 and attempt < 2:
                m = re.search(r"try again in ([0-9.]+)s", body_txt)
                wait = min(float(m.group(1)) if m else 5.0, 20.0) + 0.5
                print("  [assist] provider 429 — waiting %.1fs and retrying" % wait, flush=True)
                _t.sleep(wait)
                continue
            raise last
    raise last or RuntimeError("provider unreachable")


def _read_openai_stream(lines, on_text=None, on_web=None):
    """The Responses event stream → the finished response. Separate so a bench can feed it the provider's own events."""
    text, saw_tool, done = "", False, None
    for raw in lines:
        line = (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)).strip()
        if not line.startswith("data:"):
            continue
        try:
            ev = json.loads(line[5:].strip())
        except Exception:                                        # noqa: BLE001
            continue
        kind = ev.get("type") or ""
        if kind == "response.output_item.added":
            it = ev.get("item") or {}
            if it.get("type") == "function_call":
                saw_tool = True
            elif it.get("type") == "web_search_call" and on_web:
                try:
                    on_web()
                except Exception:                                # noqa: BLE001
                    pass
        elif kind == "response.output_text.delta":
            text += ev.get("delta") or ""
            if on_text and not saw_tool:
                try:
                    on_text(text)
                except Exception:                                # noqa: BLE001
                    pass
        elif kind == "response.completed":
            done = ev.get("response") or {}
        elif kind in ("response.failed", "response.incomplete", "error"):
            r = ev.get("response") or {}
            if kind == "response.incomplete" and r.get("output"):
                done = r                     # cut short (its cap) — still a whole message, as the Claude road keeps it
                continue
            raise RuntimeError("provider stream error: %s" % str(r.get("error") or ev.get("error") or ev.get("message")
                                                                  or kind)[:200])
    if done is None:
        raise RuntimeError("provider stream ended without its answer")
    return done


def _wire(url, headers):
    """Register 1347: a request carrying Connect's marker goes to ProOS Connect; one carrying a real key is unchanged."""
    from . import connectkeys as _ck
    return _ck.wire(url, headers)


def _http_json(url, payload, headers):
    # Rate limits are handled HERE, invisibly (Dave, 4 Aug: a raw HTTP 429
    # JSON blob landed in the homeowner's chat). 429s carry a "try again in
    # Xs" hint — wait it out (capped) and retry before ever failing.
    import time as _t
    last = None
    for attempt in range(3):
        _url, _hdrs = _wire(url, headers)                 # register 1347: ProOS's keys live on ProOS Connect
        req = urllib.request.Request(_url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json", **_hdrs},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8")[:400]
            except Exception:
                pass
            last = RuntimeError("provider HTTP %s: %s" % (e.code, body))
            if e.code == 429 and attempt < 2:
                m = re.search(r"try again in ([0-9.]+)s", body)
                wait = min(float(m.group(1)) if m else 5.0, 20.0) + 0.5
                print("  [assist] provider 429 — waiting %.1fs and retrying"
                      % wait, flush=True)
                _t.sleep(wait)
                continue
            raise last from e
    raise last


_HTTP_JSON_WIRE = _http_json        # register 979: the real wire, so _http_stream_openai can tell a bench's stand-in


# ── IT SAYS SO WHEN IT GOES TO THE WEB (register 979) ─────────────────────────
# Dave, 24 Oct 2026: "for tasks where it is accessing the web it just needs to be advising or communicating not just
# silent for minutes". The moment the provider STARTS a web search (its own event, on either road — never a timer),
# the home says so, once; a second search says it is still looking; after that it says nothing more until the answer.
# The line goes where the turn's spoken lines already go (register 488): the watching page shows and says it, and a
# room microphone's turn hears it from the room's speakers (server.py hands the runner on_say). It is a NOTICE, not
# news: it never counts as the act already confirmed aloud, so the answer is still spoken in full.
WEB_NOTICE_FIRST = "Let me look that up."
WEB_NOTICE_MORE = "Still looking."


def _say_notice(runner, line):
    sp = getattr(runner, "spoken", None)
    if not isinstance(sp, list) or not line or line in sp:
        return
    sp.append(line)
    notes = getattr(runner, "notices", None)
    if isinstance(notes, list):
        notes.append(line)
    _fire_prerender(line)
    fn = getattr(runner, "on_say", None)
    if fn:
        try:
            fn(line)
        except Exception:                                        # noqa: BLE001
            pass                       # a notice that could not be said never breaks the turn


def _on_web_search(runner):
    n = int(getattr(runner, "web_searches", 0) or 0) + 1
    try:
        runner.web_searches = n
    except Exception:                                            # noqa: BLE001
        return
    if n == 1:
        _say_notice(runner, WEB_NOTICE_FIRST)
    elif n == 2:
        _say_notice(runner, WEB_NOTICE_MORE)


def _last_user_text(history):
    for m in reversed(history or []):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            return m["content"]
    return ""


def _route_model(main_model, fast_model, text):
    """Which model handles THIS turn (A5). Default — no fast_model — is the main
    model for everything, so nothing changes out of the box. If the installer
    configured a fast_model, a SHORT single-clause command ('lights off', 'mute
    the office') routes to it for speed + cost; any question, compound request or
    rich language stays on the strong model, so the reasoning Assist is known for
    is never dumbed down."""
    if not fast_model:
        return main_model
    t = " ".join((text or "").strip().lower().split())
    if (len(t) <= 40 and "?" not in t
            and not re.search(r"\b(and|then|why|how|what|explain|because|should|could)\b|,", t)):
        return fast_model
    return main_model


# ── THE WEB, AS STANDARD (register 970mm) ─────────────────────────────────────
# Dave, 23 Oct 2026: "lets setup the web search as standard … not just be linked to a particular phrase … when AI
# used it should link to it if it's asking". The platform rule (18 Sep): both providers search the web themselves —
# Anthropic's server tool `web_search_20250305`, OpenAI's Responses tool `web_search` — so ProOS switches theirs on,
# for every tier, and builds no searcher. What only ProOS adds: the home's country and time zone (so "what's on
# Netflix" is the Australian catalogue), a cap on searches per answer, and the sources handed back with the reply.
# What it finds is someone else's claim, never a reading: the doctrine says so, and the consent law is unchanged.
_WEB_MAX_USES = 2          # plumbing: searches the model may make in one request — one, and one retry (register 979;
                           # was 3: the cinema answer on Dave's box made two searches and took 17.3 s)
_WEB_LOC = {}              # the home's {country, timezone}, read once from the platform's own config


def _web_on(cfg) -> bool:
    """On unless the installer turned it off in assist.json ("web_search": false)."""
    return (cfg or {}).get("web_search", True) is not False


def _web_location(runner) -> dict:
    """The home's country and time zone from the platform's config — {} when it cannot be read (then no location
    is sent; the search still works, it just is not local)."""
    if "v" in _WEB_LOC:
        return _WEB_LOC["v"]
    loc = {}
    try:
        c = runner.client._req("GET", "/api/config")
        if isinstance(c, dict):
            if re.fullmatch(r"[A-Za-z]{2}", str(c.get("country") or "")):
                loc["country"] = str(c["country"]).upper()
            if c.get("time_zone"):
                loc["timezone"] = str(c["time_zone"])
    except Exception:                                            # noqa: BLE001
        loc = {}
    _WEB_LOC["v"] = loc
    return loc


def _web_tool_claude(runner) -> dict:
    t = {"type": "web_search_20250305", "name": "web_search", "max_uses": _WEB_MAX_USES}
    loc = _web_location(runner)
    if loc:
        t["user_location"] = dict(loc, type="approximate")
    return t


def _web_tool_openai(runner) -> dict:
    t = {"type": "web_search", "search_context_size": "low"}
    loc = _web_location(runner)
    if loc:
        t["user_location"] = dict(loc, type="approximate")
    return t


_MD_LINK = re.compile(r"\(?\[([^\]\n]{1,200})\]\((https?://[^)\s]+)\)\)?")


def _unlink(runner, text: str) -> str:
    """970mm: a web answer's inline links — "([timeanddate.com](https://…))" — become the site's name alone, and the
    address joins the sources shown under the reply. Seen on Dave's box (ChatGPT, 23 Oct): the raw link sat in the
    answer, unrendered, and the home's voice would have read the address aloud."""
    if not text or "](" not in text:
        return text
    found = []

    def one(m):
        found.append({"url": m.group(2), "title": m.group(1)})
        whole = m.group(0)
        # a link in brackets is a citation tacked on — it goes to the sources, out of the sentence; a link in the
        # sentence keeps its words
        return "" if whole.startswith("(") and whole.endswith(")") else m.group(1)
    out = _MD_LINK.sub(one, text)
    _note_sources(runner, found)
    out = re.sub(r"[ \t]+([.,;:!?])", r"\1", out)
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def _note_sources(runner, found) -> None:
    """Keep the pages an answer drew on — title and address — for the reply (shown as links under it). Deduped,
    at most five, in the order they were cited."""
    have = getattr(runner, "sources", None)
    if not isinstance(have, list):
        have = []
    for s in found or []:
        url = str((s or {}).get("url") or "")
        if url.startswith(("http://", "https://")) and all(h["url"] != url for h in have) and len(have) < 5:
            have.append({"url": url, "title": str((s or {}).get("title") or url)[:120]})
    try:
        runner.sources = have
    except Exception:                                            # noqa: BLE001
        pass


def _with_web(tools, runner, cfg):
    """970mm: the Claude tool list with the web search server tool FIRST, so the cache mark on the last tool covers
    it too. Off when the installer switched it off."""
    return ([_web_tool_claude(runner)] + list(tools)) if _web_on(cfg) else tools


def _claude_tools(runner):
    """Tool schemas for Claude with the LAST one cache-marked, so the whole tool
    block — large and fully static — is prompt-cached across turns (A5)."""
    ts = [{"name": t["name"], "description": t["description"],
           "input_schema": t["input_schema"]} for t in _active_tools(runner)]
    if ts:
        ts[-1] = {**ts[-1], "cache_control": {"type": "ephemeral"}}
    return ts


def _with_cache_tail(messages):
    """THE CONVERSATION IS CACHED AS IT GROWS, NOT JUST THE PART THAT NEVER
    CHANGES (register 484).

    A5 cache-marked the two STATIC blocks: the tool list and the doctrine. But
    a turn that uses tools is not one request, it is up to _MAX_TOOL_ROUNDS of
    them, and every round sends the whole conversation SO FAR -- each round's
    tool results on top of the last. Those grow to tens of thousands of tokens
    by round eight, and every round after the first was re-reading all of them
    at full price and full time-to-first-token, because no breakpoint sat after
    the static prefix.

    This puts ONE rolling breakpoint on the last content block of the newest
    message. Round N then reads everything round N-1 wrote straight from the
    cache. The breakpoint moves forward by itself as the conversation grows,
    which is the pattern the API documents for exactly this shape.

    Three breakpoints in total (tools, doctrine, this one) against a limit of
    four, and the default five-minute lifetime is far longer than the seconds
    between rounds of one turn.

    Returns a COPY. The caller's list becomes the stored session history, and a
    cache marker is a fact about one request, not about the conversation.
    """
    if not messages:
        return messages
    last = messages[-1]
    if last.get("role") == "assistant":
        # 970mm: a turn the provider paused mid web search is sent back ending on its own message, which may end
        # on a search result block — no marker is put on the provider's own blocks.
        return messages
    content = last.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list) or not content:
        return messages
    tail = content[-1]
    if not isinstance(tail, dict):
        return messages
    blocks = list(content)
    blocks[-1] = dict(tail, cache_control={"type": "ephemeral"})
    out = list(messages)
    out[-1] = dict(last, content=blocks)
    return out


def _claude_system(doctrine, context):
    """System as two blocks: the static doctrine (cache-marked) then the small
    dynamic context (not cached). The breakpoint on the doctrine also covers the
    tools before it, so the entire static prefix is a single cached read (A5)."""
    return [{"type": "text", "text": doctrine, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": context}]


# ── STAGE 6 BUILD 1 (16 Aug 2026): A CUT TOOL RESULT SAYS IT WAS CUT ────────
# Both provider paths did `json.dumps(out)[:8000]` — a raw, silent slice.
# A device absent from a truncated room list read exactly like a device
# absent from the HOME: silence presented as evidence inside the
# assistant's own eyes, and the slice could even land mid-token, handing
# the model unparseable JSON. The cap stays (a full-house dump can flood
# the context — the cap was never the lie; the silence was): an oversized
# result now arrives as a parseable envelope that DECLARES it is partial,
# states both sizes, and says plainly that absence from it is not absence
# from the home (assist_truncation_marker_bench.py).
_TOOL_RESULT_CAP = 8000


# THE PRODUCT'S NAMES, AT THE MODEL BOUNDARY (Dave, 6 Sep 2026, register
# 348: "No references to Music Assistant?" — Assist had said "through Music
# Assistant", reading the name straight out of the speaker's own source
# label). The doctrine already forbids naming the platform in speech, but a
# name the model READS in a tool result is a name it repeats. So the
# platform's product names are ProOS's before the model sees them, and
# once more on the way out — not possible, rather than discouraged. Only
# display phrases (with their spaces) are touched; ids and slugs
# (music_assistant, tts.home_assistant_cloud) are identity and stay.
_PRODUCT_WORDS = (("Music Assistant", "ProOS Music"),
                  ("Home Assistant", "ProOS"))

# THE MUSIC ENGINE'S NAME IN THIS PRODUCT, exported (register 557) so another
# module can ask for it WITHOUT writing the supplier's name to do the asking.
# ma.py needs it to name the engine on the network at commissioning; spelling
# product_words("<supplier>") there would have put the supplier's brand into a
# served string in ma.py, which platform_words_bench forbids -- and it caught
# exactly that. Derived from the mapping above, never typed twice.
MUSIC_PRODUCT_NAME = _PRODUCT_WORDS[0][1]


def product_words(text):
    """The platform's product names → ProOS's. Ids untouched."""
    s = "" if text is None else str(text)
    for theirs, ours in _PRODUCT_WORDS:
        s = s.replace(theirs, ours)
    # REGISTER 1479: the table above knows ONE spelling of the platform's name; the leak of 25 Nov was another. Every
    # spelling is caught by the product's one rule (platformlog.scrub_text) — ids, addresses and domains untouched.
    from proos.platformlog import scrub_text
    return scrub_text(s)


def _tool_words(out) -> str:
    """A tool's answer as Assist may read it (1479): the one rule applied to each VALUE — never to the whole answer as
    one string, where a domain Assist must act on would read as a word in a sentence — then the table's own names."""
    from proos.platformlog import for_glass
    s = json.dumps(for_glass(out))
    for theirs, ours in _PRODUCT_WORDS:
        s = s.replace(theirs, ours)
    return s


def _tool_payload(out) -> str:
    s = _tool_words(out)
    if len(s) <= _TOOL_RESULT_CAP:
        return s
    kept = s[:_TOOL_RESULT_CAP - 700]     # room for the envelope itself
    return json.dumps({
        "proos_truncated": True,
        "note": ("TRUNCATED TOOL RESULT: only the first %d of %d characters "
                 "are here. Anything not shown is MISSING FROM THIS RESULT, "
                 "not absent from the home — re-query with a narrower filter "
                 "(one room, one entity) before claiming something is not "
                 "there." % (len(kept), len(s))),
        "partial": kept,
    })



def _ran_out(runner, partial_text: str = "", why: str = "steps") -> str:
    """What to say when the steps run out — from the RUN RECORD, never a
    bare apology.

    THE OLD LINE WAS "I hit my action limit for one request." True, and
    useless: it REPLACED whatever the model was going to say, so a turn
    that had already changed things in the house reported nothing about
    them. A person was left not knowing what had been done to their
    home. (19 Aug 2026 — the audit called this a silent stop; reading it,
    it was not silent, it was WORSE than silent: it spoke, and said
    nothing that mattered.)

    Now it says what was actually done, what was only read, and that it
    did not finish — and it never claims the job worked.
    """
    acts = [a.get("tool") for a in (getattr(runner, "actions", None) or [])
            if a.get("tool")]
    reads = len([t for t in (getattr(runner, "trace", None) or [])
                 if t.get("kind") == "read"])
    parts = [("I ran out of steps before I finished this — I have not "
              "completed it, and I am not claiming it works.")
             if why == "steps" else
             ("I have been at this longer than I should be, so I have stopped "
              "rather than keep going quietly — I have not finished it, and I "
              "am not claiming it works.")]
    if acts:
        seen, uniq = set(), []
        for a in acts:
            if a not in seen:
                seen.add(a)
                uniq.append(a)
        parts.append("What I actually changed: %d action%s (%s)."
                     % (len(acts), "" if len(acts) == 1 else "s",
                        ", ".join(uniq[:6])))
    else:
        parts.append("Nothing in the home was changed.")
    if reads:
        parts.append("I read %d thing%s along the way."
                     % (reads, "" if reads == 1 else "s"))
    if (partial_text or "").strip():
        parts.append("Where I had got to: " + partial_text.strip())
    parts.append("Say carry on and I will pick up from here.")
    return " ".join(parts)


def _claude_step(usage) -> dict:
    """REGISTER 1334: one Claude round's usage in the ledger's own shape (aiusage.record_turn): "input" is ALL input read
    — the provider reports fresh, cache-read and cache-written input separately — "cached" the part read from cache,
    "output", and the web searches the provider ran. Cache-written input is priced as ordinary input: the provider
    charges a little more for it, so the ledger reads a little under, never over."""
    u = usage if isinstance(usage, dict) else {}
    fresh = int(u.get("input_tokens") or 0)
    read = int(u.get("cache_read_input_tokens") or 0)
    wrote = int(u.get("cache_creation_input_tokens") or 0)
    web = int(((u.get("server_tool_use") or {}).get("web_search_requests")) or 0)
    return {"input": fresh + read + wrote, "cached": read, "output": int(u.get("output_tokens") or 0), "web": web}


# ── THE EVERYDAY MODEL ANSWERS, AND HANDS UP WHAT IT SHOULDN'T (register 1946) ───────────────────────────────────────
# Dave 12 Dec 11:48: "do all the most common … ultra fast and only rely on AI when it is a more complex request"; 11:51
# (ProOS Connect: Installer Jobs = Opus, Everyday Questions = Haiku) "we are already doing the 2 levels"; 12:06 "okay as
# long as you confirm this has not already been done". READ (1945): _route_model gave the everyday model only a turn of
# 40 characters or fewer with no question, so every question went to the big model. Now, on the Claude road, a person's
# turn STARTS on the everyday model; it answers, or calls HAND_UP and the installer model carries on the SAME turn with
# the whole conversation. The hand-up round is neither run nor stored. Health's own turns (the engine) are installer
# jobs from the first round. No everyday model set: unchanged. _route_model still serves the OpenAI road.
HAND_UP = "hand_to_senior"
_HAND_UP_TOOL = {
    "name": HAND_UP,
    "description": ("Hand this request to ProOS's senior technician, who carries on from here with everything said so "
                    "far. Use it for finding or fixing a fault, building or changing scenes, automations, activities or "
                    "rooms, anything that takes several steps, or whenever you are not sure you can do it right. "
                    "Everyday control, questions about the home and conversation you answer yourself. Say nothing "
                    "before calling it."),
    "input_schema": {"type": "object", "properties": {}},
}


def _starts_everyday(cfg, runner) -> str:
    """The everyday model when this turn starts on it (register 1946), else ''."""
    fast = (cfg.get("fast_model") or "").strip()
    main = cfg.get("model") or DEFAULT_MODELS["claude"]
    if not fast or fast == main or ((getattr(runner, "user", None) or {}).get("engine")):
        return ""
    return fast


def _chat_claude(cfg, doctrine, context, history, runner):
    main_model = cfg.get("model") or DEFAULT_MODELS["claude"]
    model = _starts_everyday(cfg, runner) or main_model              # register 1946 (was _route_model, A5)
    # REGISTER 489: rebuilt each round, because more_tools can widen it. The
    # list is stable until the model asks for a set, so the cached prefix is
    # re-read as normal on every round but the one after an ask.
    tools = _claude_tools(runner)
    system = _claude_system(doctrine, context)
    messages = _as_claude_history(history)            # register 1294: the other AI's exchanges as words
    # WHERE THE TIME GOES (register 484). Dave: "everything is taking so long
    # ... it sometimes gets up to 7-8 steps then does something then voice
    # comes like 10 seconds later." Nothing in Core recorded how long a turn
    # took, so every answer about speed was a guess. It is measured now:
    # rounds, time waiting on the model, time running tools, and how much of
    # each round was read from cache rather than re-read.
    _t_turn = time.time()
    _rounds = _model_ms = _tool_ms = _cache_r = _cache_w = 0
    _steps, _counted = [], {"done": False}          # register 1334: this turn's rounds, for the cost ledger
    _by_model = {}                                  # register 1946: each model's rounds go on its own ledger line

    def _stamp():
        # _lead is defined below this closure and resolved when it RUNS, not
        # when it is written -- which is the only reason this reads oddly.
        runner.lead = _lead["text"]
        runner.timing = {"rounds": _rounds,
                         "total_ms": int((time.time() - _t_turn) * 1000),
                         "model_ms": _model_ms, "tool_ms": _tool_ms,
                         "cache_read": _cache_r, "cache_written": _cache_w,
                         "model": model}
        # REGISTER 1334 (Dave 13 Nov 17:57 "okay"): THE CLAUDE ROAD IS COUNTED TOO. Only the OpenAI road ever called
        # _count_turn (1162), so from 10 Nov, when Claude became the brain, every Claude turn was missing from the cost
        # ledger and Pro showed nothing spent. _stamp runs once before every return of this road, so this is where
        # the turn's rounds go to the same ledger, once.
        if not _counted["done"]:
            _counted["done"] = True
            for _m, _st in (_by_model.items() if _by_model else [(model, _steps)]):
                _count_turn(runner, _m, _st)
        return runner.timing

    # THE FIRST SENTENCE STARTS THE VOICE (register 487).
    #
    # PER ROUND, NOT PER TURN, and that distinction is the whole of it. Text
    # that arrives before a tool call is the model THINKING OUT LOUD -- "let me
    # check the Family Room" -- not the answer. Latching on the first sentence
    # of the turn would hand the head start to a preamble and leave the real
    # answer, five rounds later, with none. So each round may start a voice, and
    # the last round to do so is the one whose words become the reply.
    #
    # A preamble that was rendered and then not used is discarded by the guard
    # in chat(), which drops a lead the reply does not actually begin with. That
    # costs a little unused speech and never costs correctness -- and the count
    # is capped so a long turn cannot spend the home's voice on its own
    # thinking.
    _lead = {"text": None, "fired": 0}
    _LEAD_MAX = 3

    def _on_text(sofar):
        if _lead["text"] or _lead["fired"] >= _LEAD_MAX:
            return
        head = _first_sentence(sofar)
        if head:
            _lead["text"] = head
            _lead["fired"] += 1
            _fire_prerender(head)

    _on_text.on_web = lambda: _on_web_search(runner)        # register 979: a web search starting is heard at once

    for _ in range(_MAX_TOOL_ROUNDS):
        _rounds += 1
        _lead["text"] = None          # a new round may start a new voice
        tools = _claude_tools(runner)          # register 489: may have widened
        if model != main_model:
            tools = list(tools) + [_HAND_UP_TOOL]          # register 1946: only the everyday model may hand up
        _t0 = time.time()
        resp = _http_stream_claude("https://api.anthropic.com/v1/messages",
                          {"model": model, "max_tokens": _CLAUDE_ROUND_TOKENS, "system": system,   # 1300
                           "messages": _with_cache_tail(messages),
                           "tools": _with_web(tools, runner, cfg)},      # 970mm: + the provider's web search
                          {"x-api-key": cfg.get("api_key") or "",
                           "anthropic-version": "2023-06-01"}, on_text=_on_text)
        _model_ms += int((time.time() - _t0) * 1000)
        _u = resp.get("usage") or {}
        _cache_r += int(_u.get("cache_read_input_tokens") or 0)
        _cache_w += int(_u.get("cache_creation_input_tokens") or 0)
        _steps.append(_claude_step(_u))                               # register 1334
        _by_model.setdefault(model, []).append(_steps[-1])            # register 1946
        content = resp.get("content") or []
        if model != main_model and any(b.get("type") == "tool_use" and b.get("name") == HAND_UP for b in content):
            # REGISTER 1946: handed up. This round is neither run nor stored — the installer model takes the same
            # conversation from here. Any voice the small model started is dropped by chat()'s lead guard.
            model = main_model
            continue
        # WHAT IS IN THE MESSAGE, NOT WHY IT STOPPED (register 467). This asked
        # the provider's stop_reason whether a tool was wanted, and the two
        # questions disagree in exactly one case: the reply ran into max_tokens
        # PART-WAY THROUGH a tool call. The content then holds a tool_use and
        # the stop_reason says "max_tokens" — so this returned, having already
        # stored an assistant message whose tool call has no result behind it.
        # Every later message in that session is then refused before it is even
        # read ("tool_use ids were found without tool_result blocks immediately
        # after"), which is how Dave's "okay" came back as "I couldn't reach my
        # assistant service". Read the content.
        calls = [b for b in content if b.get("type") == "tool_use"]
        text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
        # 970mm: the pages the answer cites (the provider's own citations on its text)
        _note_sources(runner, [c for b in content if b.get("type") == "text"
                               for c in (b.get("citations") or []) if isinstance(c, dict)])
        if not calls and content and content[-1].get("type") in ("server_tool_use", "web_search_tool_result"):
            # 970mm: a web search the provider paused (its pause_turn) — read off the CONTENT, as register 467 rules:
            # the message ends on the search, not on an answer. The provider's instruction is to send it back as it
            # stands and it carries on. Never returned as the answer.
            messages.append({"role": "assistant", "content": content})
            continue
        if not calls:
            # NOTHING HALF-WRITTEN IS EVER STORED. A plain answer that was cut
            # off at the cap is still a whole message — it goes in.
            messages.append({"role": "assistant", "content": content})
            _stamp()
            return _unlink(runner, text.strip()) or "(no reply)", messages
        if resp.get("stop_reason") == "max_tokens":
            # THE TOOL CALL IS UNFINISHED — its arguments were still being
            # written when the room ran out. Running it would act on half an
            # instruction, and storing it would poison the conversation. So
            # NEITHER: the message is dropped, the record stays clean, and the
            # turn says plainly that it ran out of room rather than leaving a
            # session that refuses every message from here on.
            print("  [assist] a round hit max_tokens mid tool call — dropped, "
                  "not stored (register 467)", flush=True)
            _stamp()
            return (text.strip() + ("\n\n" if text.strip() else "")
                    + "I ran out of room part-way through that one. Ask me again "
                      "and I'll pick it up — nothing was left half-done."), messages
        messages.append({"role": "assistant", "content": content})
        results = []
        _t1 = time.time()
        # REGISTER 490: a round of reads runs together; anything that acts runs
        # in the order it was asked for.
        for b, out in zip(calls, _run_calls(runner, calls)):
            results.append({"type": "tool_result", "tool_use_id": b.get("id"),
                            "content": _tool_payload(out)})
        _tool_ms += int((time.time() - _t1) * 1000)
        messages.append({"role": "user", "content": results})
        _partial = text
        # REGISTER 491: the outer wall. Checked HERE, between rounds, so a
        # round that has started always runs to its end -- a tool acting on a
        # house is not something to hang up on.
        if time.time() - _t_turn > _TURN_BUDGET:
            print("  [assist] turn budget of %ds passed after %d rounds — "
                  "stopping and saying so" % (_TURN_BUDGET, _rounds), flush=True)
            _stamp()
            return _ran_out(runner, _partial, why="time"), messages
    _stamp()
    return _ran_out(runner, _partial), messages


_OPENAI_RESPONSES = "https://api.openai.com/v1/responses"


def _responses_input(history):
    """Core's stored turns — one shape for the whole session store, the one
    _safe_trim understands — as the provider's Responses input items. A
    stored assistant turn with tool_calls becomes function_call items; a
    stored tool reply becomes a function_call_output with the same call id;
    plain turns pass as messages."""
    items = []
    for m in history or []:
        role = m.get("role")
        content = m.get("content")
        if not isinstance(content, str) and content is not None:
            content = json.dumps(content)
        if role == "tool":
            items.append({"type": "function_call_output",
                          "call_id": m.get("tool_call_id") or "",
                          "output": content or ""})
        elif role == "assistant":
            if content:
                items.append({"role": "assistant", "content": content})
            for c in m.get("tool_calls") or []:
                fn = c.get("function") or {}
                items.append({"type": "function_call", "call_id": c.get("id") or "",
                              "name": fn.get("name") or "",
                              "arguments": fn.get("arguments") or "{}"})
        elif role == "user":
            items.append({"role": "user", "content": content or ""})
    return items


# register 1275: medium; 1276 (Dave 9 Nov 20:50 "Ok" to "Try high?"): at medium the model thought 54, 8 and 20 tokens and
# still did not run what it built — high is the level closest to the ChatGPT app's Thinking mode he tested with.
_OPENAI_REASONING_EFFORT = "high"
_OPENAI_NO_REASONING = set()          # models that refused the reasoning field this run (1275) — asked without it after


def _chat_openai(cfg, system, history, runner):
    # REGISTER 444 (13 Sep 2026, Dave: "Assist still not okay"). The
    # provider's two refusals, read off the box: /v1/chat/completions with
    # tools on gpt-6-astra — "Function tools with reasoning_effort are not
    # supported … use /v1/responses or set reasoning_effort to 'none'";
    # then, with 'none' sent (443) — "'none' is not supported with this
    # model". Together: that road cannot carry tools for this model. The
    # provider named the other road, and this is it: /v1/responses, for
    # every OpenAI model, no reasoning field, no per-model memory. The
    # session store keeps its one shape (_safe_trim, register 426); the
    # translation happens here, at the wire, both ways.
    model = _route_model(cfg.get("model") or DEFAULT_MODELS["openai"],
                         (cfg.get("fast_model") or "").strip(),
                         _last_user_text(history))
    hdrs = {"Authorization": "Bearer %s" % (cfg.get("api_key") or "")}
    items = _responses_input(history)
    stored = list(history)
    _partial = ""
    # WHERE THE TIME GOES, ON THIS ROAD TOO (register 977). Register 484 measured the Claude road only; Dave's box runs
    # OpenAI, so its 10.8 s weather answer (24 Oct 21:12, the home's own forecast, no web) could not be taken apart.
    # Now the same record: rounds, time waiting on the model, time running tools — and per round what the provider
    # itself reports (its thinking tokens, its web searches, how much of the request it read from its cache). How
    # much, never what.
    _t_turn = time.time()
    _tm = {"rounds": 0, "model_ms": 0, "tool_ms": 0, "cache_read": 0, "steps": []}

    # THE FIRST SENTENCE STARTS THE VOICE, ON THIS ROAD TOO (register 979; the Claude road's register 487): per round,
    # only while the round has asked for no tool, at most three a turn — the same rule, the same guard in chat().
    _lead = {"text": None, "fired": 0}

    def _on_text(sofar):
        if _lead["text"] or _lead["fired"] >= 3:
            return
        head = _first_sentence(sofar)
        if head:
            _lead["text"] = head
            _lead["fired"] += 1
            _fire_prerender(head)

    def _stamp():
        runner.lead = _lead["text"]
        runner.timing = {"rounds": _tm["rounds"], "total_ms": int((time.time() - _t_turn) * 1000),
                         "model_ms": _tm["model_ms"], "tool_ms": _tm["tool_ms"],
                         "cache_read": _tm["cache_read"], "cache_written": 0, "model": model,
                         "steps": _tm["steps"]}
        return runner.timing

    for _ in range(_MAX_TOOL_ROUNDS):
        # THE LIST IS REBUILT EVERY ROUND (plan item 7, G-43): it was built
        # once before the loop, so more_tools answered "loaded" and the next
        # round was sent the same list — the deferred sets never arrived on
        # this provider. The Claude road always rebuilt; this one now does too.
        tools = [{"type": "function", "name": t["name"], "description": t["description"],
                  "parameters": t["input_schema"]} for t in _active_tools(runner)]
        if _web_on(cfg):
            tools.append(_web_tool_openai(runner))       # 970mm: the provider's own web search, last
        _t0 = time.time()
        _lead["text"] = None          # a new round may start a new voice
        # register 979: streamed — the first sentence starts the voice, and a web search starting is heard at once
        _body = dict({"model": model, "instructions": system, "input": items,
                      "tools": tools, "tool_choice": "auto"},
                     # register 979: the provider's own cap on its built-in tool calls (the web)
                     **({"max_tool_calls": _WEB_MAX_USES} if _web_on(cfg) else {}))
        # REGISTER 1275 (Dave 9 Nov 19:48 "Why would the thinking be off ??? What is AI if it's not thinking"; 19:49 "Go").
        # 444 moved this road to /v1/responses and sent NO reasoning field, to stop the provider's refusals. On the newer
        # models no field means NO thinking: every round on his box read 0 reasoning tokens (_openai_step). The ChatGPT he
        # tested the platform with thinks before it acts. Thinking is asked for, at medium — and a model that refuses the
        # field is remembered and asked without it, so the 444 refusal can never come back as a failed turn.
        if model not in _OPENAI_NO_REASONING:
            _body["reasoning"] = {"effort": _OPENAI_REASONING_EFFORT}
        try:
            resp = _http_stream_openai(_OPENAI_RESPONSES, _body, hdrs,
                                       on_text=_on_text, on_web=lambda: _on_web_search(runner))
        except RuntimeError as _e:
            if "reasoning" not in _body or "reasoning" not in str(_e).lower():
                raise
            _OPENAI_NO_REASONING.add(model)
            print("  [assist] %s will not take a reasoning setting — asked without it" % model, flush=True)
            _body.pop("reasoning", None)
            resp = _http_stream_openai(_OPENAI_RESPONSES, _body, hdrs,
                                       on_text=_on_text, on_web=lambda: _on_web_search(runner))
        _step = _openai_step(resp, int((time.time() - _t0) * 1000))
        _tm["rounds"] += 1
        _tm["model_ms"] += _step["model_ms"]
        _tm["cache_read"] += _step["cached"]
        _tm["steps"].append(_step)
        output = resp.get("output") or []
        text = "".join(c.get("text") or "" for o in output if o.get("type") == "message"
                       for c in (o.get("content") or []) if c.get("type") == "output_text")
        calls = [o for o in output if o.get("type") == "function_call"]
        _note_sources(runner, [a for o in output if o.get("type") == "message"     # 970mm: url_citation annotations
                               for c in (o.get("content") or []) if c.get("type") == "output_text"
                               for a in (c.get("annotations") or [])
                               if isinstance(a, dict) and a.get("type") == "url_citation"])
        turn = {"role": "assistant", "content": text or None}
        if calls:
            turn["tool_calls"] = [{"id": c.get("call_id") or "", "type": "function",
                                   "function": {"name": c.get("name") or "",
                                                "arguments": c.get("arguments") or "{}"}}
                                  for c in calls]
        stored.append(turn)
        if not calls:
            _stamp()
            _count_turn(runner, model, _tm["steps"])            # register 1162
            return _unlink(runner, text.strip()) or "(no reply)", stored
        items.extend(output)          # the provider's own items back, as it documents
        _t1 = time.time()
        for c in calls:
            try:
                args = json.loads(c.get("arguments") or "{}")
            except Exception:
                args = {}
            out = _tool_payload(runner.run(c.get("name"), args))
            items.append({"type": "function_call_output",
                          "call_id": c.get("call_id") or "", "output": out})
            stored.append({"role": "tool", "tool_call_id": c.get("call_id") or "",
                           "content": out})
        _step["tool_ms"] = int((time.time() - _t1) * 1000)
        _tm["tool_ms"] += _step["tool_ms"]
        _partial = text
    _stamp()
    _count_turn(runner, model, _tm["steps"])                    # register 1162
    return _ran_out(runner, _partial), stored


def _voiceweather_is_question(template) -> bool:
    """Register 1166: is this matched sentence one of ProOS's weather QUESTIONS (a read, not an act)?"""
    try:
        from . import voiceweather
        return voiceweather.is_question(template)
    except Exception:                                            # noqa: BLE001
        return False


def _count_turn(runner, model, steps):
    """REGISTER 1162: this turn's rounds go to the day's cost ledger (aiusage) — "engine" for the Health engine's own
    turns, "assist" for a person's (the app, a room mic). Counting never stops or slows a turn."""
    try:
        from . import aiusage
        kind = "engine" if ((getattr(runner, "user", None) or {}).get("engine")) else "assist"
        aiusage.record_turn(kind, model, steps)
    except Exception:                                            # noqa: BLE001
        pass


def _openai_step(resp, model_ms):
    """One round as the provider reports it (register 977): how long it took, its thinking tokens, its web searches,
    the tools it asked for, and how much of the request it read from its own cache. Never the words."""
    usage = (resp or {}).get("usage") or {}
    output = (resp or {}).get("output") or []
    return {"model_ms": model_ms,
            "input": int(usage.get("input_tokens") or 0),
            "cached": int(((usage.get("input_tokens_details") or {}).get("cached_tokens")) or 0),
            "output": int(usage.get("output_tokens") or 0),
            "thinking": int(((usage.get("output_tokens_details") or {}).get("reasoning_tokens")) or 0),
            "web": sum(1 for o in output if o.get("type") == "web_search_call"),
            "tools": [o.get("name") or "" for o in output if o.get("type") == "function_call"],
            "tool_ms": 0}


# ── entry point ──────────────────────────────────────────────────────────────

# ── the fast path is retired (Assist Redesign A3, 6 Aug) ──────────────────────
# There used to be a wall of regexes here that answered "lights off", "mute the
# office" etc. BEFORE the model, for speed. Every new phrasing needed another
# regex, forever — the "write a scenario for every case" trap Dave asked us to
# stop feeding. It's gone. One brain now: every request reasons over the tools,
# and the tools (room_status to LOOK, room_volume/room_media/area_control to
# ACT) make "confirm, don't assume" real. _room_vol_targets and _area_from_text
# stayed — they're the endpoint resolver those tools are built on.


def _room_vol_targets(runner, area_id):
    """The media_player entity Assist should drive for a VOLUME command in this
    room — ENDPOINT-DRIVEN (Endpoint Model Spec v2, 6 Aug).

    The room's verdict already resolves the ACTIVE audio device in `audio_entity`:
    musicstat.decide_music picks the speaker that is PLAYING (or its group
    coordinator), or the room's primary speaker when idle, and the watch verdict
    names the TV-audio device the same way. That is exactly the volume target — it
    can't drift and it follows whatever the homeowner just started (the Office
    Sonos/HomePod case: 'turn it up' moved the HomePod while it played, then the
    Sonos once that was the one playing). Use it directly.

    Falls back to the committed video/audio-volume endpoints only when the verdict
    names no audio device. ([], None) means the room has NO volume endpoint at all
    — Assist says so rather than spraying every player in the area (the old
    device_control default, which moved the wrong device). Returns (entities, ctx)."""
    verdict_eid = "sensor.proos_activity_%s" % area_id
    snap = {}
    try:
        snap = runner.client.snapshot([verdict_eid]) or {}
    except Exception:
        pass
    v = snap.get(verdict_eid) or {}
    vatt = v.get("attributes") or {}
    watching = (str(v.get("state") or "").startswith("watch_")
                or str(vatt.get("activity_key") or "").startswith("watch_"))
    ae = vatt.get("audio_entity")
    if isinstance(ae, str) and ae:
        return [ae], ("video" if watching else "audio")
    # Fallback: the committed endpoints from the record.
    try:
        rec = (runner.project.load().get("areas") or {}).get(area_id) or {}
    except Exception:
        rec = {}
    vv = [e for e in (rec.get("video_volume") or []) if isinstance(e, str) and e]
    av = [e for e in (rec.get("audio_volume") or []) if isinstance(e, str) and e]
    if watching and vv:
        return vv, "video"
    if av:
        return av, "audio"
    if vv:
        return vv, "video"
    return [], None


def _area_from_text(runner, text):
    """A room NAMED in the text ('mute the office') -> (area_id, area_name). The
    longest registry-name match wins ("Bec's Office" over "Office"). (None, None)
    when no room is named — the caller keeps the current-room scope."""
    try:
        areas = runner.client.area_registry() or []
    except Exception:
        areas = []
    tl = " " + " ".join(str(text or "").lower().split()) + " "
    best = None
    for a in areas:
        nm = str(a.get("name") or "").strip()
        aid = a.get("area_id")
        if nm and aid and (" " + nm.lower() + " ") in tl:
            if best is None or len(nm) > len(best[1]):
                best = (aid, nm)
    return best if best else (None, None)


# ── WHAT THE DIRECT PATH NEEDS TO KNOW (register 486) ──────────────────────
# Two short lists: the committed rooms, and the home's scenes. Held for a
# couple of minutes because a room that was committed an hour ago is still
# committed, and because a command that has to read the home first is not a
# fast command.
#
# A STALE OR FAILED READ CAN ONLY EVER COST SPEED, NEVER CORRECTNESS. An
# unknown room does not match, and anything that does not match goes to the
# model, which reads the home live. That is the whole safety argument for
# caching here, and it is why a failed read is NOT cached: the next turn
# tries again.
_DIRECT_TTL = 120
_direct_cache = {"rooms": (0.0, None), "scenes": (0.0, None)}


_LAST_TARGET = {}        # register 890: (user, session) -> "the living room lights" — what "them" means next


def _last_key(user, session):
    return (str((user or {}).get("id") or ""), str(session or ""))


def _direct_rooms(client, project_mod):
    """The COMMITTED rooms as (area_id, name). A room that was never
    commissioned is not a room ProOS will act on without thinking."""
    now = time.time()
    ts, val = _direct_cache["rooms"]
    if val is not None and now - ts < _DIRECT_TTL:
        return val
    try:
        proj = project_mod.load() or {}
        names = {a.get("area_id"): a.get("name")
                 for a in (client.area_registry() or [])}
        out = [(aid, names.get(aid)) for aid, rec in (proj.get("areas") or {}).items()
               if rec and names.get(aid)]
    except Exception:                                            # noqa: BLE001
        return []                      # not cached: unknown, and try again next turn
    _direct_cache["rooms"] = (now, out)
    return out


def _direct_scenes(runner):
    """The home's ProOS scenes as (name, entity_id) -- through the SAME tool
    the model uses, so there is one idea of what a scene is. Called only when
    nothing else matched, since it costs a full state read."""
    now = time.time()
    ts, val = _direct_cache["scenes"]
    if val is not None and now - ts < _DIRECT_TTL:
        return val
    try:
        got = runner.t_scenes_list({}) or {}
        if got.get("error"):
            return []
        out = [(sc.get("name"), sc.get("entity_id"))
               for sc in (got.get("scenes") or [])
               if sc.get("name") and sc.get("entity_id")]
    except Exception:                                            # noqa: BLE001
        return []
    _direct_cache["scenes"] = (now, out)
    return out


def _say_key(tool, args):
    """WHICH ACT THIS WAS, for deciding whether the home has already said it.

    Register 511. The tool plus every argument it was called with, as a
    comparable tuple. Deliberately NOT a list of argument names I think matter:
    a key that has to be kept in step with five verbs' arguments is a key that
    will be out of step the first time one gains an option, and the cost of
    being out of step here is the home saying the same thing twice.

    It is a module-level function, not a closure inside chat(), for one reason:
    a closure cannot be benched without standing up a model and a whole turn.
    This can be called directly, so the rule it enforces is checked rather than
    described.
    """
    return (tool, tuple(sorted((str(k), str(v))
                               for k, v in (args or {}).items())))


# ── TRY A COMMAND (register 736, stage A step 6) ──────────────────────────────
# Dave's design, 9 Oct 2026: the installer types what someone would say and sees which road
# it takes — instant (ProOS's own verbs, an activity's sentence, the platform's agent) or the
# cloud AI — and what it would do. NOTHING IS SWITCHED: the platform's recogniser reads the
# sentence without acting (its debug command) and ProOS's mapping is pure. The same two
# functions the live turn uses (resolve_platform, platform_can_take), so what Pro shows is
# what a turn would do, not a second opinion.
_TRY_WORDS = {
    "room_off": "turn the room off (its activities' own power-off)",
    "room_on": "turn the room on",
    "area_control": "switch the room's lights",
    "room_volume": "change the room's volume, on the speaker Pro committed",
    "room_media": "pause / play / skip on the room's player",
    "scene_apply": "run the scene",
    "music_search_play": "search the room speaker's own music services (or ProOS Music), play the best fit, and confirm it is playing",
}


def try_it(client, ws_call, project_mod, user: dict, text: str, where=None) -> dict:
    text = (text or "").strip()
    if not text:
        return {"error": "type a sentence"}
    t0 = time.time()
    rec = _direct.platform_recognize(ws_call, text) if ws_call else None
    ms = int((time.time() - t0) * 1000)
    runner = ToolRunner(client, ws_call, project_mod, user or {})
    rooms = _direct_rooms(client, project_mod)
    recog = None
    if rec and rec.get("match"):
        recog = {"source": rec.get("source"), "intent": ((rec.get("intent") or {}).get("name")),
                 "slots": rec.get("slots") or {}, "sentence": rec.get("sentence_template"),
                 "near_miss": bool(rec.get("fuzzy_match"))}
    out = {"text": text, "recognised": recog, "recognise_ms": ms}
    # REGISTER 1138: the dry run tells the truth about a house rule — chat() lets no quick road take these words (1137)
    _rule = house_rule_for(text)
    if _rule:
        out.update({"road": "ai", "by": "Assist (cloud AI)", "would": "Assist reasons it out, with the house rule in front of it",
                    "why": "a house rule covers these words: %s" % (_rule.get("text") or ""), "ai_ready": True})
        return out
    hit = _direct.resolve_platform(rec, text, where, rooms, lambda: _direct_scenes(runner))
    if hit:
        a = dict(hit.get("args") or {})
        out.update({"road": "instant", "by": "ProOS",
                    "would": _TRY_WORDS.get(hit["tool"], hit["tool"]),
                    "detail": {"tool": hit["tool"], "args": a},
                    "says": hit.get("say") or "(said after it is done)"})
        return out
    pi = _direct.platform_can_take(rec, text, rooms)
    if pi == "trigger":
        out.update({"road": "instant", "by": "Activity sentence",
                    "would": "run the activity whose sentence is “%s”" % (rec.get("sentence_template") or text)})
        return out
    if pi:
        out.update({"road": "instant", "by": "Built-in sentences",
                    "would": "the built-in voice agent does %s %s" % (pi, json.dumps(rec.get("slots") or {}))})
        return out
    cfg = load_config()
    if not rec or not rec.get("match"):
        why = "no sentence on this box matches it"
    elif rec.get("fuzzy_match"):
        why = "only a near match — instant needs the exact words"
    else:
        why = ("recognised as %s, but not certain enough to act without thinking "
               "(no room said, a device or room ProOS doesn't have, two things at once, or a question)"
               % ((rec.get("intent") or {}).get("name") or "a sentence"))
    out.update({"road": "ai", "by": "Assist (cloud AI)", "would": "Assist reasons it out",
                "why": why, "ai_ready": bool(cfg.get("provider") and cfg.get("api_key"))})
    return out


_APP_VERBS = re.compile(r"^(?:please\s+)?(?:can you\s+|could you\s+)?(open|launch|start|put on|turn on|play|watch|switch to|go to)\s+(.+?)[.!?]*$", re.I)


def _known_app(words):
    """The app's own display name when the words ARE an app ProOS knows — a shortcut in any room of this home, or the
    app catalogue ProOS ships (appart) — else None. Never a guess: the whole words must be the app's name."""
    w = " ".join(str(words or "").split()).strip(" .!?")
    if not w:
        return None
    try:
        from . import shortcuts as _sc
        for scs in (_sc._all() or {}).values():                # noqa: SLF001
            for sc in scs or []:
                if _sc._same(sc.get("name"), w) or _sc._same(sc.get("app"), w):   # noqa: SLF001
                    return sc.get("name") or sc.get("app")
        from . import appart as _ap
        c = _ap.canonical(w)
        return c.get("name") if c else None
    except Exception:  # noqa: BLE001
        return None


def _app_turn(runner, user, text, where, session, t0):
    """An app by name, instantly: "watch netflix", "open kayo in the office", or the app's name alone ("netflix") on a
    room's page. None when the words don't name an app (the room from the words, else the page's room).
    REGISTER 897 (seen on the box 16 Oct: "netflix" typed on the Family Room page took 19.8 s through the AI to say
    Netflix isn't set up there): an app ProOS knows that the room has no shortcut for is answered at once, with the
    same offer t_app_launch makes — no AI for a fact Core already holds."""
    t = " ".join(str(text or "").split())
    m = _APP_VERBS.match(t)
    if m:
        rest = m.group(2).strip()
    elif (where or {}).get("area_id") and _known_app(t):
        rest = t.strip(" .!?")                                  # the app's name alone, on a room's page
    else:
        return None
    aid, nm = _area_from_text(runner, rest)
    if aid and nm:
        rest = re.sub(r"\s+(in|on)\s+(the\s+|my\s+)?" + re.escape(nm) + r"(\s+tv)?\s*$", "", rest, flags=re.I).strip()
    else:
        aid = (where or {}).get("area_id")
    if not aid or not rest:
        return None
    # "play spotify" is music as often as it is an app: a known app the room lacks answers at once only when the words
    # are an app's — the name alone, or a verb that is never music ("open", "launch") — never "play"
    _verb = (m.group(1).lower() if m else "")
    app = runner._app_in_room(aid, rest) or (_known_app(rest) if _verb != "play" else None)
    if not app:
        return None
    res = runner.t_app_launch({"area_id": aid, "app": app}) or {}
    say = res.get("say") or ("I couldn't do that — %s." % str(res.get("error") or "it couldn't be done").rstrip("."))
    print("  [assist] APP %s in %s → %s" % (app, aid, "launched" if res.get("ok") else ("offered" if res.get("not_set_up") else (res.get("error") or res))), flush=True)
    return _plan_reply(runner, user, session, text, where, t0, say, "app" if res.get("ok") else ("app:ask" if res.get("ask") else ("app:offer" if res.get("not_set_up") else "app:failed")), 0)


def _home_plan_turn(runner, client, project_mod, user, text, where, session, t0):
    """REGISTER 858: the home catalogue road. The reply dict when the plan was made and done (or needs a question);
    None when the full assistant should have the turn."""
    from proos import homeplan as _hp
    cfg = load_config()
    if not (cfg.get("provider") and cfg.get("api_key")):
        return None
    if "?" in text and len(text.split()) > 3:
        return None                                   # a question is the assistant's; a plan is an act
    rooms = _direct_rooms(client, project_mod)
    aid, _nm = _area_from_text(runner, text)
    if not aid and where and where.get("area_id"):
        aid = where.get("area_id")
    doms = runner.home_domains()
    cat = _hp.catalogue(client, project_mod, aid, rooms, _direct_scenes(runner),
                        has_lights="light" in doms, has_covers="cover" in doms)
    if not (cat["scenes"] or cat["activities"] or cat["apps"] or cat["favourites"] or cat["lights"]):
        return None                                   # nothing to plan with: the assistant reasons
    # register 859 (build 7): the last exchange rides along, so "louder" or "and the blinds" is read against it
    _k = ((user or {}).get("id") or "anon", session or "default")
    with _LOCK:
        _prev = _sess_window(_k)[-2:]
    earlier = None
    if len(_prev) == 2 and _prev[0].get("role") == "user":
        earlier = (str(_prev[0].get("content") or "")[:200], str(_prev[1].get("content") or "")[:200])
    t = time.time()
    try:
        answer = _one_answer(cfg, _hp.prompt(text, cat, earlier), max_tokens=300, quick=True)
    except Exception as e:                            # noqa: BLE001
        print("  [assist] plan: the AI didn't answer (%s)" % e, flush=True)
        return None
    ai_ms = int((time.time() - t) * 1000)
    plan = _hp.parse(answer, cat)
    if not plan:
        print("  [assist] plan: no plan from the AI in %d ms (%r) — the model has it" % (ai_ms, (answer or "")[:80]), flush=True)
        return None
    calls = _hp.calls_for(plan, cat)
    if calls and calls[0][0] == "assist":
        print("  [assist] plan: the AI handed it on (%d ms)" % ai_ms, flush=True)
        return None
    from proos import voicefavs as _vf
    ok, results, needs = _hp.run_calls(runner, calls, lambda data: _vf.handle(client, data))
    room = cat.get("room") or {}
    if needs == "assist":
        return None if not results else _plan_reply(runner, user, session, text, where, t0, plan.get("say") or "Done.", "plan:part", ai_ms)
    if isinstance(needs, tuple):
        return _plan_reply(runner, user, session, text, where, t0, needs[1], "plan:ask", ai_ms)
    if not ok:
        err = (results[-1]["result"] or {}).get("error") if results else "it couldn't be done"
        return _plan_reply(runner, user, session, text, where, t0, "I couldn't do that — %s." % str(err).rstrip("."), "plan:failed", ai_ms)
    asked = next((r["result"] for r in results if isinstance(r.get("result"), dict) and r["result"].get("asked")), None)
    if asked:
        return _plan_reply(runner, user, session, text, where, t0, asked.get("say") or "Which would you like?", "plan:ask", ai_ms)
    said = [r["result"].get("say") for r in results if isinstance(r.get("result"), dict) and r["result"].get("say")]
    say = plan.get("say") or (said[-1] if said else ((room.get("name") + ", done.") if room.get("name") else "Done."))
    # REGISTER 1082b (Device Truth Review F5; Dave 30 Oct "3. yes"): the plan's sentence was written by the AI BEFORE the
    # act ("Netflix is on in the Bedroom" for a launch that did nothing, 14 Oct). It is said only when every step's devices
    # confirmed it; a step whose check is still to run (an app, music) or whose read-back did not confirm makes it "Sent".
    if not _plan_confirmed(client, results):
        say = ("Sent to %s." % _direct._art(room.get("name"))) if room.get("name") else "Sent."
    if _hp.LEARN_AFTER <= 1:
        # register 863: a sentence is learned only once the checks PASSED — the speaker seen playing, the app seen open.
        # "Turn on Netflix in the bedroom" was learned on 14 Oct from a launch that had done nothing (seen 10:34).
        verifies = [r["result"]["verify"] for r in results if isinstance(r.get("result"), dict) and r["result"].get("verify")]
        _learn_when_confirmed(client, text, [[t_, a_] for t_, a_ in calls], say, verifies)
    return _plan_reply(runner, user, session, text, where, t0, say, "plan", ai_ms)


def _learn_when_confirmed(client, text, steps, say, verifies, check=None, learn=None):
    """Learn now when there is nothing to check; otherwise after every check passed (in its own thread)."""
    from proos import homeplan as _hp
    from proos import voicecheck as _vck
    learn = learn or _hp.learn

    def _learn():
        try:
            lr = learn(client, text, steps, say)
            print("  [assist] plan: learned %r → %s" % (text, lr.get("action")), flush=True)
        except Exception as e:                        # noqa: BLE001
            print("  [assist] plan: not learned (%s)" % e, flush=True)
    if not verifies:
        _learn()
        return None

    def _go():
        for v in verifies:
            if v.get("kind") == "app":
                okc, _s, words = (check or _vck.check_app)(client, v.get("device"), v.get("app"))
            else:
                okc, _s, words = (check or _vck.check_play)(client, v.get("entity"), v.get("name"))
            if not okc:
                print("  [assist] plan: NOT learned %r — %s" % (text, words), flush=True)
                return
        _learn()
    th = threading.Thread(target=_go, daemon=True, name="plan-learn")
    th.start()
    return th


def _plan_reply(runner, user, session, text, where, t0, reply, how, ai_ms):
    reply = product_words(reply)
    _fire_prerender(reply)
    runner.timing = {"rounds": 1, "total_ms": int((time.time() - t0) * 1000), "model_ms": ai_ms,
                     "tool_ms": int((time.time() - t0) * 1000) - ai_ms, "cache_read": 0, "cache_written": 0, "model": how}
    print("  [assist] PLAN %s in %d ms (AI %d ms)" % (how, runner.timing["total_ms"], ai_ms), flush=True)
    _k = ((user or {}).get("id") or "anon", session or "default")
    with _LOCK:
        _hist = _safe_trim(_sess_window(_k), _MAX_TURNS)
        _hist.append({"role": "user", "content": text})
        _hist.append({"role": "assistant", "content": reply})
        _sess_put(_k, _safe_trim(_hist, _MAX_TURNS))
        _sess_save()
    _hist_append(user, session, text, reply, where, _how_of(runner, "plan", how))
    _said = list(getattr(runner, "spoken", None) or [])
    return {"reply": reply, "actions": runner.actions, "calls_made": list(getattr(runner, "calls_made", []) or []), "trace": runner.trace, "timing": runner.timing,
            "provider": "plan", "speak_lead": None if _said else reply, "spoken_already": _said, "speak_suppress": bool(_said)}



# ── REGISTER 1994: "ANY ISSUES?" IS ANSWERED AT ONCE ─────────────────────────────────────────────────────────────────
# Dave 17 Dec 2026 16:46 (CarPlay): "assist still takes over 30 secs to get a response back asking any issues"; 16:50 "Yes".
# Read on the box: the main model took 4 rounds, 9.4 s, to read health_incidents and say it. The Health page already names
# each issue, so a health question — the WHOLE sentence, nothing more — is read out by Core. Health that can't be read is
# never "nothing": the turn goes to Assist as before.
_HEALTH_Q = re.compile(
    r"^(?:hey |ok |okay )?(?:(?:are there|is there|do (?:we|i) have|got) )?"
    r"(?:any (?:issues|problems|faults|alarms|errors)(?: (?:at (?:the house|home)|right now|today))?"
    r"|anything wrong|what(?:'s| is) wrong|what needs attention|anything need(?:s)? attention"
    r"|is everything (?:ok|okay|alright|all right|working|fine)|everything (?:ok|okay|alright|all right))"
    r"(?: please)?$")


def _health_turn(runner, user, text, where, session, t0):
    q = re.sub(r"[?.!,]+", " ", str(text or "").lower().replace("\u2019", "'"))
    q = re.sub(r"\s+", " ", q).strip()
    if not _HEALTH_Q.match(q):
        return None
    got = runner.t_health_incidents({}) or {}
    if got.get("error"):
        return None
    inc = [i for i in (got.get("incidents") or []) if isinstance(i, dict)]
    clean = lambda s: re.sub(r"[*_`#]+", "", str(s or "")).strip()
    if not inc:
        say = "Nothing needs attention right now."
    elif len(inc) == 1:
        say = "One thing needs attention: %s." % clean(inc[0].get("title")).rstrip(".")
        if clean(inc[0].get("cause")):
            say += " " + clean(inc[0].get("cause")).rstrip(".") + "."
    else:
        names = [clean(i.get("title")).rstrip(".") for i in inc[:5]]
        say = "%d things need attention: %s and %s" % (len(inc), ", ".join(names[:-1]), names[-1])
        say += (", and %d more on the Health page." % (len(inc) - 5)) if len(inc) > 5 else "."
    return _plan_reply(runner, user, session, text, where, t0, say, "health", 0)


# ── REGISTER 1082: READ THE DEVICES BACK BEFORE SAYING IT HAPPENED ────────────────────────────────────────────────────
# Device Truth Review F1–F4 (Dave 30 Oct 06:56 "3. yes"). Returns True when the devices themselves now show the act,
# False when they were read and do not, None when there is nothing to read. Patience: up to READBACK_S, read every
# READBACK_STEP_S — a light or a mute answers inside it; a TV that takes longer is reported as sent, which is true.
READBACK_S = 3.0
READBACK_STEP_S = 0.5


def _plan_confirmed(client, results):
    """Every step of an AI plan confirmed by its devices? A step carrying a check still to run (verify) is not yet."""
    if not results:
        return False
    for r in results:
        res = r.get("result") if isinstance(r, dict) else None
        if isinstance(res, dict) and res.get("verify"):
            return False
        if _act_confirmed(client, r.get("tool"), r.get("args") or {}, res) is not True:
            return False
    return True


def _act_confirmed(client, tool, args, out, wait_s=None, sleep=None):
    args = args or {}
    if isinstance(out, dict) and out.get("error"):
        return False
    if tool in ("room_volume", "room_media"):
        c = (out or {}).get("confirmed") if isinstance(out, dict) else None
        return True if c is True else (False if c is False else None)
    if tool == "app_launch":                         # 1084: an app is confirmed only when the device reports it in front
        return True if (isinstance(out, dict) and out.get("opened") is True) else None
    aid = args.get("area_id")
    ents, test = None, None
    if tool in ("room_off", "room_on") and isinstance(out, dict) and isinstance(out.get("confirmed"), bool):
        return out["confirmed"]          # register 1147: room off/on read its own devices back already
    if tool == "room_off" and aid:
        sens = "sensor.proos_activity_%s" % aid
        ents = [sens]
        test = lambda snap: str(((snap or {}).get(sens) or {}).get("state") or "") == "off"
    elif (tool == "area_control" and str(args.get("domain")) == "light"
          and str(args.get("action")) in ("turn_on", "turn_off")):
        ids = (out or {}).get("target_ids") if isinstance(out, dict) else None
        if ids:
            want = "on" if args.get("action") == "turn_on" else "off"
            ents = list(ids)
            test = lambda snap: all(str(((snap or {}).get(e) or {}).get("state") or "") == want for e in ids)
    if not ents:
        return None
    import time as _t
    wait = READBACK_S if wait_s is None else wait_s
    _sleep = sleep or _t.sleep
    end = _t.time() + wait
    while True:
        try:
            snap = client.snapshot(ents) or {}
        except Exception:                                        # noqa: BLE001
            return None
        if test(snap):
            return True
        if _t.time() >= end:
            return False
        _sleep(READBACK_STEP_S)

def chat(client, ws_call, project_mod, user: dict, text: str,
         session: str = "default", home_name: str = "", ma=None,
         where: dict | None = None, awareness=None, mcp=None,
         on_runner=None, tapped_yes: bool = False) -> dict:
    text = (text or "").strip()
    if not text:
        return {"error": "empty message"}
    runner = ToolRunner(client, ws_call, project_mod, user, ma=ma,
                        awareness=awareness, mcp=mcp)
    runner.session_key = ((user or {}).get("id") or "anon", session or "default")   # register 862: a question's answer
    # REGISTER 862: "which would you like?" was asked a moment ago — this may be the answer ("the favourite", "the
    # playlist", "the second one"); nothing else is tried first, so the answer never becomes a new search.
    _t0 = time.time()
    try:
        _chosen = runner.answer_choice(text)
        if _chosen is None:
            _chosen = runner.answer_offer(text)                  # register 867: "yes" to "add it on the Bedroom TV?"
    except Exception as e:                                       # noqa: BLE001
        print("  [assist] the answer to the music question failed (%s)" % e, flush=True)
        _chosen = None
    if _chosen is not None:
        _say = _chosen.get("say") or (("I couldn't do that — %s." % str(_chosen.get("error")).rstrip(".")) if _chosen.get("error") else "Done.")
        return _plan_reply(runner, user, session, text, where, _t0, _say, "choice", 0)
    # ── WHAT THE HOME CAN SAY BEFORE THE ANSWER ARRIVES (register 488) ───────
    # The model reaches the same five verbs the direct path does, by reasoning.
    # When it does, and the act succeeds, ProOS says the SAME WORDS it would
    # have said on the fast road -- one phrasebook, so the product does not
    # confirm one way here and another way there. The sentence is recorded on
    # the turn, where the page is already watching (register 466), and its
    # audio is started at once so that saying it costs nothing.
    runner.spoken = []
    runner.notices = []                # register 979: "Let me look that up." — said, but never the news itself
    runner.web_searches = 0
    _say_rooms = {}
    try:
        _say_rooms = dict(_direct_rooms(client, project_mod))
    except Exception:                                            # noqa: BLE001
        _say_rooms = {}

    _said_acts = set()

    runner.said_for_act = {}

    def _on_act(tool, args, out=None):
        # REGISTER 512: the model's road asks the same question the fast road
        # asks -- was this room spoken about moments ago -- so a person gets
        # "On." either way. One phrasebook means one set of words AND one rule
        # about when the room's name is worth saying.
        _aid = (args or {}).get("area_id")
        key = _say_key(tool, args)
        # ONE ACT GETS ONE SENTENCE, AND IT IS COMPOSED ONCE. Found by a bench,
        # not by reading: with a set of forms to choose from, the fast road
        # composed its answer at resolve time and this composed AGAIN when the
        # tool ran -- so the home SAID "Lights off in the Office." and the
        # answer on the glass read "Office lights, off." Register 498's law is
        # that on that road the answer IS the sentence already spoken; two
        # draws of a dice broke it the moment there was more than one face.
        # It is composed FIRST and the preset only replaces the wording. The
        # preset must never CREATE speech: a room this box cannot name still
        # gets no sentence here, even when the fast road found a name in where
        # the person is standing. That guard is register 488's and it is not
        # this build's to relax.
        line = _direct.say_for(tool, args, _say_rooms.get(_aid),
                               brief=_direct.brief_for(_aid))
        if line:
            line = runner.said_for_act.get(key, line)
            # REGISTER 1082 (Dave 30 Oct: Assist states a result only after reading the devices back, else "sent"):
            # the done-words stand only when the devices confirmed; otherwise the sent-words ("Switching the Office
            # off.").
            if _act_confirmed(client, tool, args, out) is not True:
                line = _direct.sent_for(tool, args, _say_rooms.get(_aid),
                                        brief=_direct.brief_for(_aid)) or line
            runner.said_for_act[key] = line
        # A room this box does not know by name gets no sentence: "the room is
        # off" is not something a person can check.
        if not line:
            return
        # REGISTER 511 -- THE GUARD LANDS BEFORE THE THING IT GUARDS AGAINST.
        # This remembered THE SENTENCE, and that was safe only while one act
        # could produce exactly one fixed sentence. The personality work makes
        # the phrasebook vary its wording ("Office lights, on." one time, "On."
        # the next), and two spellings of ONE act stop matching -- so both are
        # spoken. That is register 497's double-speak arriving by a new door,
        # and this is written now, in its own build, rather than after the
        # first varied phrase has already been heard.
        #
        # BOTH CHECKS STAY, and that is deliberate. Two DIFFERENT acts can
        # honestly produce the same words -- pausing two rooms both say
        # "Paused." -- and today that is said once. Dropping the sentence check
        # would make it twice. Keeping both can only ever suppress MORE than
        # today, never less, which is the only direction this may move in.
        key = _say_key(tool, args)
        if line in runner.spoken or key in _said_acts:
            return
        _said_acts.add(key)
        _direct.spoke_of(_aid)       # only now has the room's name been SAID
        runner.spoken.append(line)
        _fire_prerender(line)

    runner.on_act = _on_act
    # A TURN CAN BE WATCHED WHILE IT RUNS (register 466). The runner's trace is
    # written as each tool is called; handing the runner out lets the job
    # registry read that SAME record live, so the person sees the steps happen
    # instead of a spinner. Nothing about the turn changes: no caller passing
    # nothing behaves differently, and the trace the turn finally reports is
    # the one that was being watched, not a second account of it.
    if on_runner is not None:
        try:
            on_runner(runner)
        except Exception:                                        # noqa: BLE001
            pass                       # watching must never break the work

    # THE ROOM'S CONTENTS TRAVEL WITH THE ROOM (Dave, 12 Aug, register 106).
    # "We should not have to build every scenario — that's the reason for using
    # Claude or ChatGPT: it is supposed to KNOW, by confirming not assuming."
    # The Office bug was not a missing rule, it was a missing FACT: the model
    # was told where the person was but not what was there, so "turn the lights
    # off" looked perfectly sensible in a room with no lights. Given the
    # contents, the model handles lights, blinds, heating — anything — by
    # reasoning, with no scenario code. One mechanism: the same
    # roomdevices.available() list that area_entities and area_control read.
    if where and where.get("area_id"):
        try:
            contents = _room_contents(client, project_mod, where["area_id"])
            if contents is not None:
                where = dict(where)
                where["contents"] = contents
        except Exception:                                        # noqa: BLE001
            pass                       # unknown stays unknown — never invented

    # REGISTER 731: the AI key is checked AFTER the direct path, not before it. A
    # command the platform understood needs no model, so a home with no AI key (or a
    # lapsed one) still has every commissioned command, instantly — Dave's design,
    # 9 Oct 2026: "everything commissioned in Pro is an instant voice command, no AI".
    # (The comment that stood here, "No fast-path any more (A3, 6 Aug)", was stale
    # since register 486 brought the direct path back.)

    # ── THE DIRECT PATH: WHAT A MODEL IS NOT NEEDED FOR (register 486) ───────
    # Dave: "this needs to be like Josh.ai on steroids, speed is crucial."
    #
    # THIS IS A FAST PATH, AND ONE WAS DELIBERATELY RETIRED ON 6 AUG (A3, "retire
    # it fully"). That decision was right and this does not reverse it. What was
    # retired was a wall of regexes INSIDE this file that ANSWERED commands
    # themselves and returned provider "local" — scenario code, drifting away
    # from what the tools did, needing a new patch per phrase. That failure mode
    # is what proos/direct.py is built to be incapable of:
    #
    #   - it resolves a sentence to ONE OF ASSIST'S OWN TOOLS and nothing else.
    #     It cannot control anything; it has no client, and calls no service.
    #     The tool runs through the SAME ToolRunner, so the audit, the journal,
    #     the verification, the tier gate and the room choreography are the ones
    #     that were always there;
    #   - it is a CLOSED grammar of five verb families, not a growing pile;
    #   - and a miss is SILENT. Anything it is not certain of — a question, two
    #     instructions, a name it does not know, a number out of range — returns
    #     None and this turn carries on to the model exactly as it does today.
    #
    # A fast wrong answer is worse than a slow right one in a product that turns
    # things off in people's houses. Certainty or nothing.
    _hit = None
    _rec = None
    # REGISTER 1137: A HOUSE RULE ABOUT THESE WORDS — no quick road may take the sentence. The instant road reads the
    # platform's library, which cannot know that "lamps" here means only the lamps; the AI has the rule in front of it.
    _ruled = None
    try:
        _ruled = house_rule_for(text)
    except Exception:                                            # noqa: BLE001
        _ruled = None
    if _ruled:
        print("  [assist] house rule %r covers %r — no quick road, the AI has it" % (_ruled.get("text"), text), flush=True)
    try:
        if _ruled:
            raise _RuledOut()
        # THE PLATFORM'S OWN SENTENCE LIBRARY RECOGNISES (Dave's ruling, 5 Oct 2026);
        # ProOS maps the intent to its own tool, and acts only on a certain room.
        _rec = _direct.platform_recognize(ws_call, text) if ws_call else None
        _hit = _direct.resolve_platform(_rec, text, where, _direct_rooms(client, project_mod),
                                        lambda: _direct_scenes(runner))
    except _RuledOut:
        _hit = None
    except Exception as e:                                       # noqa: BLE001
        print("  [assist] direct path declined (%s) — the model has it" % e,
              flush=True)
        _hit = None
    # REGISTER 731: anything else the platform recognised, its OWN agent does.
    _plat = None
    _t0 = time.time()
    # STAGE 2 OF THE PLANNED BUILD (register 890): ONE ORDER for what the first pass did not take — the words as said,
    # the certain room added to words that name none (the room's own sentences AND the platform's built-in ones;
    # register 879 did only the former), "them/it" from the last thing acted on in this conversation, and a compound
    # sentence split into parts that must ALL resolve. Every step is the platform's own recogniser; a miss is silent
    # and the turn goes on exactly as before (the app road, the plan road, the AI).
    _steps = None
    if not _hit and ws_call and not _ruled:
        try:
            _steps = _direct.plan_sentence(text, where, lambda s_: _direct.platform_recognize(ws_call, s_),
                                           _direct_rooms(client, project_mod), lambda: _direct_scenes(runner),
                                           last=_LAST_TARGET.get(_last_key(user, session)), first_rec=_rec)
        except Exception as e:                                   # noqa: BLE001
            print("  [assist] one-order path declined (%s)" % e, flush=True)
            _steps = None
    if _steps and len(_steps) == 1 and _steps[0]["kind"] == "tool":
        _hit = {k: _steps[0][k] for k in ("tool", "args", "say", "matched") if k in _steps[0]}
        print("  [assist] DIRECT one-order: %r → %r" % (text, _steps[0]["text"]), flush=True)
    elif _steps and len(_steps) == 1:
        # one platform step: exactly the old hand-over — the platform's agent does it, and when it did nothing
        # (no match / nothing it was told about) the turn goes on to Assist as before
        try:
            _plat = runner.platform_command(_steps[0]["text"], _steps[0]["intent"], _steps[0].get("template") or "")
            if _plat is not None and _steps[0]["text"] != text:
                print("  [assist] DIRECT one-order: %r → %r in %dms" % (text, _steps[0]["text"], int((time.time() - _t0) * 1000)), flush=True)
        except Exception as e:                                   # noqa: BLE001
            print("  [assist] platform agent failed (%s)" % e, flush=True)
            _plat = {"say": "I couldn't do that just then.", "intent": "unknown", "error": True}
    elif _steps:
        try:
            _says, _err = [], False
            for _st in _steps:
                if _st["kind"] == "platform":
                    _r = runner.platform_command(_st["text"], _st["intent"], _st.get("template") or "") or {"say": "I couldn't do that just then.", "error": True}
                    _says.append(_r.get("say") or "Done.")
                    _err = _err or bool(_r.get("error"))
                else:
                    if _st.get("say"):
                        runner.said_for_act[_say_key(_st["tool"], _st["args"])] = _st["say"]
                    _o = runner.run(_st["tool"], _st["args"]) or {}
                    _e = _o.get("error") if isinstance(_o, dict) else None
                    _says.append(("I couldn't do that — %s." % str(_e).rstrip(".")) if _e else (_st.get("say") or _o.get("say") or "Done."))
                    _err = _err or bool(_e)
            _plat = {"say": " ".join(x.strip() for x in _says if x), "intent": "compound", "error": _err}
            print("  [assist] DIRECT one-order: %r → %s in %dms" % (text, [x["text"] for x in _steps], int((time.time() - _t0) * 1000)), flush=True)
        except Exception as e:                                   # noqa: BLE001
            # whether it acted is unknown, so it is NOT handed on to the model to do a second time
            print("  [assist] platform agent failed (%s)" % e, flush=True)
            _plat = {"say": "I couldn't do that just then.", "intent": "unknown", "error": True}
    if _steps:
        _ph = next((x.get("phrase") for x in reversed(_steps) if x.get("phrase")), None)
        if _ph:
            _LAST_TARGET[_last_key(user, session)] = _ph
    elif _hit and _rec:
        _ph = _direct.phrase_of(_rec)
        if _ph:
            _LAST_TARGET[_last_key(user, session)] = _ph
    # REGISTER 858 (build 6): nothing instant matched — the HOME CATALOGUE ROAD: one AI call with what the home has,
    # one plan from a closed set, done and said at once, learned as an instant sentence when it worked. It declines
    # (None) and the full assistant has the turn exactly as before when there is no AI, no plan, or the plan says assist.
    if not _hit and not _plat and not _ruled:
        # REGISTER 866 (seen on the box 14 Oct 12:10: "Watch Netflix" typed from the Bedroom page took the AI plan road, 20 s,
        # the watch scene then the launch): an app named with any of its verbs, the room from the words or the page, is
        # launched at once — no AI, no plan — and said as the instant sentence says it.
        try:
            _apped = _app_turn(runner, user, text, where, session, _t0)
        except Exception as e:                                   # noqa: BLE001
            print("  [assist] app road declined (%s)" % e, flush=True)
            _apped = None
        if _apped is not None:
            return _apped
        # REGISTER 1994: "any issues?" — answered from the Health page in one step, no model (Dave 17 Dec, 9.4 s on the box)
        try:
            _healthed = _health_turn(runner, user, text, where, session, _t0)
        except Exception as e:                                   # noqa: BLE001
            print("  [assist] health road declined (%s)" % e, flush=True)
            _healthed = None
        if _healthed is not None:
            return _healthed
        # REGISTER 1139: THE PLAN ROAD (858) IS RETIRED FROM THE TURN. Read on Dave's box, 1 Nov: it guessed "No 100%" as
        # Bedroom volume 100 %, asked "Which room is Beck's Lamp in?" on the Bedroom page, spent ~2.2 s before every AI
        # answer it handed on (1135), and SAVED its guesses as instant sentences ("All of them" → every light in the house
        # on). Dave 10:00: the thinking is what works. A sentence no exact road takes goes to the assistant, which has the
        # conversation, the room and the house rules. _home_plan_turn is kept for reading, not called.
    if _hit or _plat:
        if _plat:
            _hit = {"tool": "platform_command", "args": {}, "say": _plat["say"],
                    "matched": "agent:" + str(_plat.get("intent") or "")}
            if _plat.get("error"):
                print("  [assist] platform agent did not do it: %s" % _plat["say"], flush=True)
    if _hit:
        # THE SENTENCE IS ALREADY COMPOSED (register 512). It was written when
        # the grammar resolved, so the runner is handed it rather than left to
        # draw a second, different form for the same act.
        if _plat:
            _out = {"error": _plat["say"]} if _plat.get("error") else {}
        else:
            if _hit.get("say"):
                runner.said_for_act[_say_key(_hit["tool"], _hit["args"])] = _hit["say"]
            _out = runner.run(_hit["tool"], _hit["args"])
            # (register 735's hand-off of the sentence to the platform's own search-and-play ended here; since 923 the
            # platform matches ProOS's own music sentence first, so the hand-off came straight back — register 879.
            # The platform's play intent BY NAME is the design for a room whose speaker can't search; it waits on a
            # read of the platform's intent route on the box.)
        _err = (_out or {}).get("error") if isinstance(_out, dict) else None
        if _err and _plat:
            reply = _plat["say"]           # the platform's own words for why
        elif _err:
            # IT DOES NOT HAND THE TURN ON AFTER ACTING. The tool may already
            # have moved something, and running the model over the top of that
            # could do it twice — in a house, twice is a defect you can hear.
            # So it says so plainly instead, and the log carries the reason.
            print("  [assist] direct %s failed: %s" % (_hit["tool"], _err), flush=True)
            _why = str(_err).strip()
            # REGISTER 862: a reason that reads as a sentence is said whatever its first letter ("Triple M found
            # nothing for …" was hidden behind "just then" because it began with a capital).
            _human = (_why and "_" not in _why and "area_id" not in _why and len(_why) < 160
                      and not re.match(r"^[A-Z][A-Za-z]*Error\b|^Traceback|^HTTP \d", _why))
            reply = ("I couldn't do that — %s." % _why.rstrip(".")) if _human \
                else "I couldn't do that just then."
        else:
            # REGISTER 735: an answer that depends on what was FOUND (the music picked and
            # proven playing) is composed by the tool after the act, not before it.
            # 1082: the sentence on_act settled on after reading back (done-words or sent-words), never the one composed
            # before the act; nothing to say and nothing confirmed is "Sent.", not "Done."
            reply = (runner.said_for_act.get(_say_key(_hit["tool"], _hit["args"])) or _hit["say"]
                     or ((_out or {}).get("say") if isinstance(_out, dict) else None)
                     or ("Done." if isinstance(_out, dict) and _out.get("confirmed") is True else "Sent."))
            # REGISTER 512: the room's name has now actually been said, so the
            # next command to it moments later can drop it. Recorded HERE and
            # not at resolve time, because a tool that failed said nothing.
            _direct.spoke_of((_hit.get("args") or {}).get("area_id"))
        reply = product_words(reply)      # the platform is never named, here either
        # THE WHOLE ANSWER IS ONE SENTENCE AND IT IS ALREADY KNOWN (register
        # 487). Nothing has to be composed, so the home's voice starts being
        # made in the same breath the room is switched.
        _fire_prerender(reply)
        runner.timing = {"rounds": 0, "total_ms": int((time.time() - _t0) * 1000),
                         "model_ms": 0, "tool_ms": int((time.time() - _t0) * 1000),
                         "cache_read": 0, "cache_written": 0,
                         "model": "direct:" + _hit["matched"]}
        print("  [assist] DIRECT %s in %dms — no model round trip"
              % (_hit["matched"], runner.timing["total_ms"]), flush=True)
        # The turn still belongs to the conversation: "turn it up" then "again"
        # has to work, and the record must have no holes in it.
        _k = ((user or {}).get("id") or "anon", session or "default")
        with _LOCK:
            _hist = _safe_trim(_sess_window(_k), _MAX_TURNS)
            _hist.append({"role": "user", "content": text})
            _hist.append({"role": "assistant", "content": reply})
            _sess_put(_k, _safe_trim(_hist, _MAX_TURNS))
            _sess_save()
        _hist_append(user, session, text, reply, where, _how_of(runner, "instant", _hit.get("matched")))
        # ── AND IT DOES NOT SAY IT TWICE (register 498) ─────────────────────
        # Dave, 19 Sep: "the words show darker, it says the office lights are
        # off, then the words turn white and it says the office lights are off
        # again." Register 488 gave the MODEL road spoken_already and
        # speak_suppress on the way out; THIS road returns from here, hundreds
        # of lines earlier, and carried neither -- so the page read "not
        # suppressed", which was never true, and said the answer a second time.
        #
        # IT IS SUPPRESSED WITHOUT A THRESHOLD, and that is the difference from
        # the model road. There, length decides, because a long closing line
        # means the model found something worth telling. NOTHING IS COMPOSED
        # HERE: the answer is _hit["say"], and the act-time confirmation is the
        # same phrasebook entry (register 489), so they are not similar, they
        # are THE SAME STRING. There is no wording in which saying it again is
        # anything but a stutter.
        #
        # A FAILED ACT NEVER SPOKE (register 488 gates on "not error"), so
        # _said is empty, nothing is suppressed, and the person still hears why.
        _said = list(getattr(runner, "spoken", None) or [])
        _suppress = bool(_said)
        return {"reply": reply, "actions": runner.actions, "calls_made": list(getattr(runner, "calls_made", []) or []), "trace": runner.trace,
                "timing": runner.timing, "provider": "direct",
                "speak_lead": None if _suppress else reply,
                "spoken_already": _said,
                "speak_suppress": _suppress}

    # Only now does the turn need a model (register 731: after the direct path).
    cfg = load_config()
    if not (cfg.get("provider") and cfg.get("api_key")):
        return {"error": "Pro Assist AI is not configured — set provider + API key in Pro › Tech Tools"}

    key = ((user or {}).get("id") or "anon", session or "default")
    with _LOCK:
        history = _safe_trim(_sess_window(key), _MAX_TURNS)
    # REGISTER 1341 (Dave 14 Nov 09:41: "we dont need the explanation just its fixed"): the installer's own TAP on a
    # button that says what it will do (Pro's Prove the Room "Fix and Test Again") is their yes — the same standing as
    # answering Assist's question; the server passes it only for an installer and above, never from the model.
    runner.consent_ok = bool(tapped_yes) or _consent_proven(history, text)
    runner.sources = []                     # 970mm: this turn's web pages only
    history.append({"role": "user", "content": text})
    # What the model is TOLD must match what it is HANDED: the engine's
    # tools are only offered when the engine is linked, so the doctrine
    # only names them then (18 Aug 2026).
    _eng = bool(getattr(runner, "ma", None))
    user = runner.user                                      # register 851: the prompt is told the same person the tools see
    system = _system_prompt(user, home_name, where, _eng)  # OpenAI + benches
    _t_ai = time.time()
    try:
        if cfg["provider"] == "claude":
            # Claude gets the doctrine + context SPLIT so the doctrine (and the
            # tool block before it) prompt-caches across turns (A5).
            reply, full = _chat_claude(cfg,
                                       _system_doctrine(user, home_name, _eng),
                                       _system_context(user, where), history, runner)
        else:
            reply, full = _chat_openai(cfg, system, history, runner)
    except Exception as e:  # noqa: BLE001
        # The homeowner NEVER sees a raw provider error (Dave, 4 Aug) —
        # the detail goes to the log; the chat gets plain words.
        # REGISTER 1266 (Dave 9 Nov 12:18, a screenshot of this sentence after "Create me a work scene …"): the turn that
        # FAILED left no record — history kept only answers, and the one log line was pushed out of the log's window within
        # the hour, so nobody could say why. The failed turn is now recorded like any other, with what the service actually
        # said (its type and words, keys and bearer tokens blanked — in the log line too, which printed them raw), how long it
        # had run and how far the turn got.
        why = "%s: %s" % (type(e).__name__, str(e))
        why = re.sub(r"(sk-[A-Za-z0-9_\-]{6})[A-Za-z0-9_\-]+", r"\1…", why)
        why = re.sub(r"(?i)(bearer\s+)\S+", r"\1…", why)[:400]
        print("  [assist] provider error: %s" % why, flush=True)
        busy = "429" in str(e) or "rate_limit" in str(e)
        said = ("I'm answering a lot of requests right now — give me a few seconds and ask again." if busy else
                "I couldn't reach my assistant service just then — please try again in a moment.")
        try:
            _hist_append(user, session, text, said, where,
                         dict(_how_of(runner, "ai"), failed=why, after_s=round(time.time() - _t_ai, 1),
                              provider=cfg.get("provider"), model=cfg.get("model")))
        except Exception:  # noqa: BLE001
            pass
        return {"error": said}
    # Persist a TRIMMED window. Tool blocks stay inside the stored turns so the
    # model keeps short-term context of what it just did.
    with _LOCK:
        _sess_put(key, _safe_trim(full, _MAX_TURNS))
        _sess_save()                       # register 426: survives a restart
    # And on the way out, once more: if the doctrine slipped, the person
    # still never reads the platform's name — and the log says it slipped.
    _said = product_words(reply)
    if _said != reply:
        print("  [assist] the platform's name was in a reply — reworded (register 348)",
              flush=True)
        reply = _said
    _hist_append(user, session, text, reply, where, _how_of(runner, "ai"),   # register 427: the record
                 readings=_turn_readings(full, text),                         # register 1756: and what was read
                 turn={"calls": _turn_calls(full, text), "given": _system_context(user, where, for_record=True),   # 1760
                       "model": cfg.get("model") or "", "ms": int((time.time() - _t_ai) * 1000)})
    # AND THE TURN SAYS HOW LONG IT TOOK (register 484). One line per turn in
    # the add-on log, so "everything is taking so long" can be answered with
    # numbers off this box instead of a guess. Never the words — the same law
    # the voice journal follows: how much, never what.
    _tm = getattr(runner, "timing", None)
    if _tm:
        print("  [assist] turn: %d round%s, %.1fs total (model %.1fs, tools %.1fs)"
              " - cache read %d, written %d - %s"
              % (_tm.get("rounds", 0), "" if _tm.get("rounds") == 1 else "s",
                 _tm.get("total_ms", 0) / 1000.0, _tm.get("model_ms", 0) / 1000.0,
                 _tm.get("tool_ms", 0) / 1000.0, _tm.get("cache_read", 0),
                 _tm.get("cache_written", 0), _tm.get("model", "")), flush=True)
    # THE SENTENCE THE VOICE HAS ALREADY STARTED ON (register 487). Handed out
    # only when it is really the beginning of the answer the person will read --
    # a lead that has drifted from the reply (rewritten by the white-label
    # scrub, or a turn that ran out of steps) is not a head start, it is two
    # different answers, so it is dropped rather than spoken.
    _lead = getattr(runner, "lead", None)
    if _lead and not reply.startswith(_lead):
        _lead = None
    # ── AND IT DOES NOT SAY IT TWICE (register 488) ─────────────────────────
    # If the home already confirmed the act out loud while the turn was still
    # working, a short closing line is the same news a second time. A LONG one
    # is not -- the model found something worth telling, and that is worth
    # hearing. So the rule is about LENGTH, which is measurable, rather than
    # about meaning, which is not.
    _said = list(getattr(runner, "spoken", None) or [])
    # register 979: a web notice is not the act confirmed aloud — only the acts' own lines can make the reply repeat news
    _notices = set(getattr(runner, "notices", None) or [])
    _suppress = any(s not in _notices for s in _said) and len(reply or "") <= _SAY_AGAIN
    return {"reply": reply, "actions": runner.actions, "calls_made": list(getattr(runner, "calls_made", []) or []),
            "trace": runner.trace,     # every tool call — checking included
            "timing": _tm,             # register 484: how long, never what
            "provider": cfg["provider"],
            "speak_lead": None if _suppress else _lead,
            "spoken_already": _said,
            "speak_suppress": _suppress,
            "sources": list(getattr(runner, "sources", None) or [])}   # 970mm: the web pages it drew on


# ── THE PROOF RUN (register 111) ───────────────────────────────────────────
# Dave, 12 Aug, on the tool audit's scoreboard: "I couldn't even tell you
# where you got this from — that's how much this needs to be confirmed."
# He believes what he can test. So the read tools prove themselves ON THE BOX:
# every one runs live and shows its answer beside something the installer can
# check with their own eyes. Read-only is CODE here, not a promise — the
# guard refuses every write and a recorded attempt fails the whole run.

class _ReadOnlyClient:
    """Wraps the real client for a proof run. GET passes through; everything
    else is refused AND recorded. HA's one read-via-POST idiom (response
    services, '?return_response') is refused too — the forecast is the only
    thing lost — but is recorded separately so a pure read doesn't count as
    an attempted write."""

    def __init__(self, real):
        self._real = real
        self.write_attempts = []
        self.refused_reads = []

    def _req(self, method, path, payload=None):
        if (method or "GET").upper() != "GET":
            if "return_response" in (path or ""):
                self.refused_reads.append("%s %s" % (method, path))
            else:
                self.write_attempts.append("%s %s" % (method, path))
            raise RuntimeError("proof run is read-only: refused %s %s"
                               % (method, path))
        return self._real._req(method, path, payload)

    def call_service(self, *a, **k):
        self.write_attempts.append("call_service %s.%s" % (a[0] if a else "?",
                                                           a[1] if len(a) > 1 else "?"))
        raise RuntimeError("proof run is read-only: refused a service call")

    def __getattr__(self, name):
        return getattr(self._real, name)


def _proof_summary(tool, out):
    """The tool's answer in the installer's words — what they can eyeball."""
    if not isinstance(out, dict):
        return str(out)[:200]
    if out.get("error"):
        return "says: %s" % out["error"]
    try:
        if tool == "rooms_overview":
            rs = out.get("rooms") or []
            return "%d room(s): %s" % (len(rs), ", ".join(
                (r.get("name") or "?") + ("" if r.get("committed") else " (uncommitted)")
                for r in rs[:8]) or "none")
        if tool == "home_status":
            wc = (out.get("witness_coverage") or {}).get("statement") or ""
            return "%s — %s" % (out.get("overall") or "?", wc)
        if tool == "health_incidents":
            inc = out.get("incidents") or []
            return ("%d open incident(s)" % len(inc)) + (
                ": " + "; ".join(i.get("title") or "?" for i in inc[:3]) if inc else "")
        if tool == "device_liveness":
            ds = out.get("devices") or []
            conf = sum(1 for d in ds if d.get("witness") == "present")
            gone = sum(1 for d in ds if d.get("witness") == "gone")
            return ("%d device(s) watched — %d independently confirmed on the "
                    "network, %d not answering" % (len(ds), conf, gone))
        if tool == "recovery_history":
            ev = out.get("events") or []
            return "%d recent event(s)%s" % (len(ev),
                " — latest: %s %s" % (ev[0].get("entity"), ev[0].get("event")) if ev else "")
        if tool == "security_status":
            ps = out.get("panels") or []
            zs = out.get("open_zones") or []
            return "%d panel(s) (%s); open right now: %s" % (
                len(ps), ", ".join(sorted({p.get("state") or "?" for p in ps})) or "none",
                ", ".join(z.get("name") or "?" for z in zs[:6]) or "nothing")
        if tool == "locks_status":
            ls = out.get("locks") or []
            if not ls:
                return "no locks in this home"
            return "%d lock(s): %s" % (len(ls), ", ".join(
                "%s %s" % (d.get("attributes", {}).get("friendly_name")
                           or d.get("entity_id"), d.get("state")) for d in ls[:6]))
        if tool == "cameras_status":
            cs = out.get("cameras") or []
            mo = out.get("active_detections") or []
            return "%d camera(s) (%s); live detections: %s" % (
                len(cs), ", ".join(sorted({c.get("state") or "?" for c in cs})) or "none",
                ", ".join(m.get("name") or "?" for m in mo[:6]) or "none")
        if tool == "weather":
            return "%s, %s°" % (out.get("condition") or "?", out.get("temperature"))
        if tool == "scenes_list":
            sc = out.get("scenes") or []
            return "%d Assist-made scene(s)%s" % (len(sc), ": " + ", ".join(
                s.get("name") or "?" for s in sc[:6]) if sc else "")
        if tool == "memory_get":
            return "%d told fact(s), %d learned, %d declined" % (
                len(out.get("facts") or []), len(out.get("learned") or []),
                len(out.get("declines") or []))
        if tool == "room_status":
            eps = out.get("endpoints") or []
            return "activity: %s; %d volume endpoint(s)" % (
                out.get("activity") or "off", len(eps))
        if tool == "room_record":
            pv = out.get("provisional") or []
            return "saved room read: %d source(s)%s" % (
                len(out.get("sources") or []),
                ("; provisional: " + ", ".join(
                    (p.get("source") or p.get("activity") or "?") + " (" + (p.get("reason") or "?") + ")"
                    for p in pv[:3])) if pv else "")
        if tool == "room_member":
            return ("%s: %s" % (out.get("room") or "room", out.get("did"))) if out.get("ok") else ("refused: %s" % out.get("error"))
        if tool == "incident_fix":
            return ("repair ran: %s%s" % (out.get("did") or "?", " — card cleared" if out.get("cleared") else "")) if not out.get("error") else ("repair refused: %s" % out.get("error"))
        if tool == "room_health":
            return "status: %s%s" % (out.get("status") or out.get("state") or "?",
                                     "; %d device fault(s)" % len(out["device_faults"])
                                     if out.get("device_faults") else "")
        if tool == "usage_history":
            return "journal summarised (%s)" % (", ".join(sorted(out.keys())[:5]))
        if tool == "room_read":
            return "live evidence gathered (%s)" % (", ".join(sorted(out.keys())[:5]))
        if tool == "area_entities":
            es = out.get("entities") or []
            return "%d real device(s) listed" % len(es)
        if tool == "get_states":
            sts = out.get("states") or {}
            return "; ".join("%s = %s" % (e.split(".")[-1], (s or {}).get("state"))
                             for e, s in list(sts.items())[:4]) or "no states"
        if tool == "verify":
            return ("agrees — all checks pass" if out.get("all_pass")
                    else "checks did not pass")
        if tool == "device_powerlog":
            ev = out.get("events") or out.get("log") or []
            return "%d power event(s) in the window" % len(ev)
    except Exception:                                            # noqa: BLE001
        pass
    return "answered (%s)" % (", ".join(sorted(out.keys())[:8]))


def proof_run(client, project_mod, user, ma=None, awareness=None) -> dict:
    """Every READ tool, run live, each answer beside what the installer can
    verify by looking. Installer-gated; read-only BY CONSTRUCTION."""
    if not _is_pro(open_user(user)):
        return {"error": "installer access required — the proof run is a Pro instrument"}
    guard = _ReadOnlyClient(client)
    runner = ToolRunner(guard, None, project_mod, user, ma=ma,
                        awareness=awareness)
    results = []

    def run(tool, args=None, check=""):
        t0 = time.time()
        try:
            out = getattr(runner, "t_" + tool)(dict(args or {}))
        except Exception as e:                                   # noqa: BLE001
            results.append({"tool": tool, "ok": False,
                            "ms": int((time.time() - t0) * 1000),
                            "summary": "crashed: %s" % e, "check": check})
            return None
        results.append({"tool": tool, "ok": True,
                        "ms": int((time.time() - t0) * 1000),
                        "summary": _proof_summary(tool, out), "check": check})
        return out

    run("rooms_overview", check="the rooms you commissioned, by name")
    run("home_status", check="the Health page header")
    run("health_incidents", check="the incidents open on Health")
    run("device_liveness", check="the device counts on Health")
    run("recovery_history", {"limit": 10}, check="recoveries you know happened")
    run("security_status", check="your panels, and any door or window standing open")
    run("locks_status", check="your locks (or that you have none)")
    run("cameras_status", check="your cameras, and whatever is moving right now")
    run("weather", check="the sky outside")
    run("scenes_list", check="the scenes Assist has made")
    run("memory_get", check="what it remembers about you")

    rooms = []
    try:
        for key, rec in ((project_mod.load() or {}).get("areas") or {}).items():
            if rec and rec.get("committed"):
                rooms.append(rec.get("area_id") or key)
    except Exception:                                            # noqa: BLE001
        pass
    for i, aid in enumerate(rooms[:3]):
        run("room_status", {"area_id": aid},
            check="what the %s is doing right now" % aid)
        run("room_health", {"area_id": aid}, check="its verdicts on Health")
        if i == 0:
            run("usage_history", {"area_id": aid}, check="its learned habits")
            run("room_read", {"area_id": aid}, check="its live evidence bundle")
            run("area_entities", {"area_id": aid}, check="its real device list")
            verdict_eid = "sensor.proos_activity_%s" % aid
            gs = run("get_states", {"entity_ids": [verdict_eid]},
                     check="the room's verdict sensor")
            st = None
            try:
                st = (((gs or {}).get("states") or {}).get(verdict_eid) or {}).get("state")
            except Exception:                                    # noqa: BLE001
                pass
            if st is not None:
                v = run("verify",
                        {"checks": [{"entity_id": verdict_eid, "expect_state": st}]},
                        check="verify and get_states agree — two tools, one truth")
                if v is not None and not v.get("all_pass"):
                    results[-1]["ok"] = False
                    results[-1]["summary"] = ("verify DISAGREED with get_states "
                                              "on the same entity — defect")
    if not rooms:
        # No committed rooms yet: the room tools still answer honestly.
        for tool in ("room_status", "room_health", "usage_history",
                     "room_read", "area_entities"):
            run(tool, {"area_id": "none"},
                check="no committed rooms — an honest refusal is the pass")
        run("get_states", {"entity_ids": ["sensor.proos_home_summary"]},
            check="the home summary sensor")
        run("verify", {"checks": []}, check="an empty check set")

    ok = all(r["ok"] for r in results) and not guard.write_attempts
    return {"ok": ok, "ran": len(results),
            "passed": sum(1 for r in results if r["ok"]),
            "write_attempts": list(guard.write_attempts),
            "skipped_reads": list(guard.refused_reads),
            "read_only": "enforced in code — every write refused and recorded",
            "results": results,
            "note": ("each row's answer should match what you can see with "
                     "your own eyes; a row that doesn't is a defect — report "
                     "the row, not a feeling")}


_QUICK_REFUSED = {}     # model -> True once the provider refused the quick-answer setting for it


def _one_answer(cfg, prompt, max_tokens=40, quick=False, model=None):
    """One short question to the configured AI, its text answer back (music design stage 3: the
    choice for a description). Same two roads as test_provider and the chat.
    quick=True (register 755, measured on the box: the choice took up to ~7 s on the main model):
    the installer's fast model when one is configured (Pro › Assist AI, the same fast_model short
    commands already use), and on the OpenAI road the provider's lowest reasoning effort — if the
    provider refuses that setting for this model, asked again without it, and remembered."""
    _asked_model = model
    model = cfg.get("model") or DEFAULT_MODELS["claude" if cfg["provider"] == "claude" else "openai"]
    if quick and (cfg.get("fast_model") or "").strip():
        model = cfg["fast_model"].strip()
    if _asked_model:
        model = _asked_model                                     # register 1531: the caller names the model for this one question
    if cfg["provider"] == "claude":
        # REGISTER 1536 (Core's log on Dave's box, 28 Nov 15:08: for "something else" BOTH models "answered ('')" — an
        # answer with no words in it — and the track called SOMETHING ELSE played). The one-line answer was allowed 40–60
        # tokens in all; a model that works the question out first can spend them before it writes a word. The same room
        # the other supplier's road already gives (max(400, …) below). And an answer with no words now says WHY in the log.
        _body = {"model": model, "max_tokens": max(400, max_tokens),
                 "messages": [{"role": "user", "content": prompt}]}
        _hdr = {"x-api-key": cfg["api_key"], "anthropic-version": "2023-06-01"}
        # REGISTER 1991 (Core's log on Dave's box, 14–16 Dec: every quick answer from claude-haiku-5-5 "stopped because
        # 'max_tokens', parts ['thinking']"): Haiku 5.5 thinks by default and the thinking spends the whole allowance. It
        # accepts thinking {type: disabled} at its default effort; Opus/Sonnet 5.5 refuse it — so only a Haiku is asked
        # that way, and one that refuses is asked again without it, once, and remembered.
        if "haiku" in str(model).lower() and not _QUICK_REFUSED.get(model):
            try:
                r = _http_json("https://api.anthropic.com/v1/messages", dict(_body, thinking={"type": "disabled"}), _hdr)
            except RuntimeError as e:
                if "thinking" not in str(e).lower():
                    raise
                print("  [assist] %s refused answering without thinking — asking it as it is" % model, flush=True)
                _QUICK_REFUSED[model] = True
                r = _http_json("https://api.anthropic.com/v1/messages", _body, _hdr)
        else:
            r = _http_json("https://api.anthropic.com/v1/messages", _body, _hdr)
        _txt = "".join(c.get("text", "") for c in (r.get("content") or []) if isinstance(c, dict))
        if not _txt.strip():
            print("  [assist] one answer: no words from %s — stopped because %r, parts %r, tokens out %r"
                  % (model, r.get("stop_reason"), [c.get("type") for c in (r.get("content") or []) if isinstance(c, dict)],
                     (r.get("usage") or {}).get("output_tokens")), flush=True)
        return _txt
    body = {"model": model, "input": prompt, "max_output_tokens": max(400, max_tokens)}
    hdrs = {"Authorization": "Bearer %s" % cfg["api_key"]}
    if quick and not _QUICK_REFUSED.get(model):
        try:
            r = _http_json(_OPENAI_RESPONSES, dict(body, reasoning={"effort": "minimal"}), hdrs)
        except RuntimeError as e:
            if "reasoning" not in str(e).lower() and "effort" not in str(e).lower():
                raise
            print("  [assist] the AI refused the quick setting for %s — asking without it" % model, flush=True)
            _QUICK_REFUSED[model] = True
            r = _http_json(_OPENAI_RESPONSES, body, hdrs)
    else:
        r = _http_json(_OPENAI_RESPONSES, body, hdrs)
    return "".join(c.get("text", "") for o in (r.get("output") or [])
                   for c in (o.get("content") or []) if c.get("type") == "output_text")


# ── THE QUIET WRITER'S HANDS (register 1756) ─────────────────────────────────────────────────────────────────────────
# proos/quietwriter.py decides when a conversation is over and files what the AI answers; these are the three things it
# needs from here: a way to ask the AI one question, what is already remembered, and the white-label scrub.
def _quiet_ask(prompt):
    cfg = load_config()
    if not (cfg.get("provider") and cfg.get("api_key")):
        raise RuntimeError("no AI configured")
    return _one_answer(cfg, prompt, max_tokens=1500)


def _quiet_already(uid):
    rec = (_mem_load().get(str(uid)) or {}) if uid else {}
    out = [str(f) for f in (rec.get("facts") or [])]
    out += [str(l.get("text")) for l in (rec.get("learned") or []) if isinstance(l, dict) and l.get("text")]
    out += [str(r.get("text")) for r in house_rules() if r.get("text")]
    return out


try:
    from . import quietwriter as _quietwriter
    _quietwriter._ask_fn = _quiet_ask
    _quietwriter._already_fn = _quiet_already
    _quietwriter._scrub_fn = product_words
    _quietwriter._names_fn = _person_name
    if os.path.exists(_quietwriter.PENDING_PATH):                # conversations waiting from before a restart
        _quietwriter._ensure_sweeper()
except Exception as _e:                                          # noqa: BLE001
    print("  [assist] the quiet writer is not running: %s" % _e, flush=True)


def test_provider() -> dict:
    """One tiny round-trip to prove the key + model work. Tech-gated route."""
    cfg = load_config()
    if not (cfg.get("provider") and cfg.get("api_key")):
        return {"ok": False, "error": "not configured"}
    try:
        if cfg["provider"] == "claude":
            r = _http_json("https://api.anthropic.com/v1/messages",
                           {"model": cfg.get("model") or DEFAULT_MODELS["claude"],
                            "max_tokens": 8, "messages": [{"role": "user", "content": "ping"}]},
                           {"x-api-key": cfg["api_key"], "anthropic-version": "2023-06-01"})
            ok = bool(r.get("content"))
        else:
            # The same road the chat takes (register 444): a ping that
            # proved a different endpoint said "Test OK" while every real
            # turn was refused (433's wrong turn).
            r = _http_json(_OPENAI_RESPONSES,
                           {"model": cfg.get("model") or DEFAULT_MODELS["openai"],
                            "input": "ping", "max_output_tokens": 16},
                           {"Authorization": "Bearer %s" % cfg["api_key"]})
            ok = bool(r.get("output"))
        return {"ok": ok}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


# ── PROOS'S KNOWLEDGE AS THE PLATFORM'S OWN AI TOOLS (register 1325, 12 Nov 2026 — plan item D17) ─────────────────────
# The platform lets an integration add its own AI tools (helpers.llm, 2026.11; KNX did). The door integration registers a
# "ProOS" tool set; each of its tools is one of Pro Assist's own, called through Core (POST /assist/tool), with the
# description and parameters read from TOOLS here — one place, never copied. The platform's own assistants (and its
# built-in tool server) can then ask ProOS what only ProOS knows. ONLY READS are offered: no AI outside Pro Assist can
# act on the house through ProOS — Pro Assist's consent rules (confirm-is-consent) stay Pro Assist's. "First one tool,
# measured, then the rest" (the plan): room_status first.
PLATFORM_AI_TOOLS = ("room_status",)


def platform_tools() -> list:
    """The tools the platform's AI is offered: Pro Assist's own definitions, read-only ones only."""
    by = {t.get("name"): t for t in TOOLS}
    return [{"name": n, "description": by[n].get("description") or "", "input_schema": by[n].get("input_schema") or {}}
            for n in PLATFORM_AI_TOOLS if n in by]


def run_platform_tool(runner, name: str, args: dict) -> dict:
    """One platform-AI call: refused unless it is on the read-only list; else the tool, as Pro Assist runs it."""
    if name not in PLATFORM_AI_TOOLS:
        return {"error": "ProOS offers the platform's AI only these tools: %s" % ", ".join(PLATFORM_AI_TOOLS)}
    try:
        out = runner.run(name, dict(args or {}))
    except Exception as e:  # noqa: BLE001 — said in words, never a crash in the platform's AI
        return {"error": "ProOS could not answer %s: %s" % (name, e)}
    return out if isinstance(out, dict) else {"result": out}
