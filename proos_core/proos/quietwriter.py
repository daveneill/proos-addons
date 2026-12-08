"""THE QUIET WRITER — what is worth keeping from a conversation, kept without being asked.

Register 1756 (8 Dec 2026) — stage 3 of the memory plan (1753).
Dave: "I can talk ChatGPT, Claude, Gemini etc and all of them can remember discussions that I have had with them in the
past and reference these in current conversations why cant assist be the same".
Read on his box (1754): about 900 conversations kept, three things remembered. Remembering depended on the AI thinking to
call a tool in the middle of answering. The assistants he names do not work that way: a separate, quiet pass reads the
finished conversation and files what will matter later.

WHAT THIS DOES
  · Every turn Assist keeps in its record is also heard here (assist._hist_append — the one door every road uses).
  · When a conversation has been quiet for QUIET_S, the AI is asked ONCE what in it is worth keeping.
    A conversation with no AI turn in it (lights on, lights off) is let go without asking — it costs nothing.
  · Each note kept says HOW IT IS KNOWN — "told" (a person said it), "read" (a reading from the house shows it, and which
    tool read it), "worked out" (concluded) — and where it came from: when, which room, an app or a room device.
    A note marked "read" whose tool did not run in that conversation is kept as "worked out". The mark has to be true,
    because stage 6 (proving a person wrong, and being provable) stands on it.
  · Filed by subject, each subject with one line saying what it holds (stage 4 puts that index in front of Assist).
  · A person's notes are that person's. The house's are everyone's. A room's microphone or wall panel identifies nobody
    (Dave 18:18: "mics are just house and room allocated"), so from one only the house's notes can be added to.
  · A password, PIN or code is never kept, whatever the AI answers.

WHAT IS RULE AND WHAT IS THE AI'S (Dave: "I need to know what part of the processes are a rule and what is handed to AI")
  The AI decides: what is worth keeping, the words of the note, its subject.
  ProOS decides: when to ask; whose notes may be written; that a "read" mark is backed by a reading; no secrets; no
  duplicates; that nothing is lost if the AI does not answer.

Nothing here is in Assist's instruction sheet and nothing here is a tool. No name of the platform is written.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

_DIR = os.environ.get("PROOS_DATA_DIR", "/data")
NOTES_PATH = os.path.join(_DIR, "assist_notes.json")
PENDING_PATH = os.path.join(_DIR, "assist_notes_pending.json")

QUIET_S = 180            # a conversation is over when nothing has been said for this long
SWEEP = True             # the clock that looks for finished conversations (a bench turns it off and drives it itself)
SWEEP_EVERY_S = 30
_MAX_TURNS = 40          # of one conversation, shown to the writer
_MAX_READING = 700       # characters of one reading
_MAX_NOTES = 60          # per subject (oldest dropped)
_MAX_TRIES = 4
KINDS = ("told", "read", "worked out")
_SEP = "\x1f"
_LOCK = threading.RLock()
_SECRET = re.compile(r"(?i)\b(pin|passcode|password|passphrase|alarm code|door code|access code|api key|token|secret)\b")

_ask_fn = None           # set by assist: prompt -> the AI's text
_already_fn = None       # set by assist: user id -> what is already remembered (facts, house rules)
_scrub_fn = None         # set by assist: the white-label scrub
_thread = None


def _load(path) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(path, d) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(tmp, path)
    except Exception:
        pass


def _ks(key) -> str:
    return "%s%s%s" % (key[0], _SEP, key[1])


def _kt(s) -> tuple:
    a, _, b = str(s).partition(_SEP)
    return (a, b)


def is_room_device(session) -> bool:
    """A wall panel or a room's microphone: it speaks for the house, and identifies nobody."""
    return str(session or "").startswith("panel-")


# ── hearing ──────────────────────────────────────────────────────────────────

def heard(key, said, reply, where="", road="ai", readings=None, now=None) -> None:
    """One turn of a conversation. Never raises — the record must never break the reply."""
    try:
        now = time.time() if now is None else now
        turn = {"ts": round(now, 1), "you": str(said or "")[:2000], "assist": str(reply or "")[:2000],
                "where": str(where or ""), "ai": road not in ("instant", "plan")}
        rd = []
        for r in (readings or [])[:12]:
            if isinstance(r, dict) and r.get("tool"):
                rd.append({"tool": str(r["tool"])[:60], "result": str(r.get("result") or "")[:_MAX_READING]})
        if rd:
            turn["readings"] = rd
        with _LOCK:
            p = _load(PENDING_PATH)
            row = p.setdefault(_ks(key), {"turns": [], "tries": 0})
            row["turns"] = (row["turns"] + [turn])[-_MAX_TURNS:]
            _save(PENDING_PATH, p)
        _ensure_sweeper()
    except Exception:
        pass


def pending() -> dict:
    with _LOCK:
        return {_kt(k): list(v.get("turns") or []) for k, v in _load(PENDING_PATH).items()}


def pending_count() -> int:
    return len(pending())


def due(now=None) -> list:
    """The conversations that have finished and hold something the AI might keep. Finished conversations with no AI
    turn in them are let go here, unasked."""
    now = time.time() if now is None else now
    out = []
    with _LOCK:
        p = _load(PENDING_PATH)
        changed = False
        for k in list(p):
            turns = p[k].get("turns") or []
            if not turns:
                p.pop(k)
                changed = True
                continue
            if now - float(turns[-1].get("ts") or 0) < QUIET_S:
                continue
            if any(t.get("ai") for t in turns):
                out.append(_kt(k))
            else:
                p.pop(k)
                changed = True
        if changed:
            _save(PENDING_PATH, p)
    return out


# ── the brief ────────────────────────────────────────────────────────────────

def _brief(key, turns, kept, already) -> str:
    room = is_room_device(key[1])
    lines = []
    for t in turns:
        lines.append("PERSON%s: %s" % (" (in the %s)" % t["where"] if t.get("where") else "", t.get("you") or ""))
        for r in t.get("readings") or []:
            lines.append("  READING by %s: %s" % (r["tool"], r["result"]))
        lines.append("ASSISTANT: %s" % (t.get("assist") or ""))
    have = []
    groups = [("person", kept.get("mine") or []), ("house", kept.get("house") or [])]
    for _nm, _subs in (kept.get("people") or []):                # register 1763: one memory for the home — everyone's
        groups.insert(-1, ("about %s" % _nm, _subs))
    for scope, subs in groups:
        for s in subs:
            for n in s.get("notes") or []:
                have.append("[%s · %s] %s" % (scope, s.get("title"), n.get("text")))
    for a in already or []:
        have.append("[remembered] %s" % a)
    return (
        "You keep the long-term notes for a home's assistant. Below is a conversation that has just ended, with any "
        "readings the assistant took from the house during it, and the notes already kept.\n\n"
        "Decide what, if anything, will be worth knowing in a later, unrelated conversation: who the person is and how "
        "they like things; what they decided, ruled or corrected; what was found about the house and its devices. "
        "Most conversations hold nothing worth keeping — an everyday command or question is not a note. "
        "Do not repeat what is already kept. Never keep a password, PIN or code.\n\n"
        "Each note is one plain sentence that stands on its own, marked by how it is known: "
        "\"told\" — a person said it; \"read\" — a reading below shows it (give the tool's name); "
        "\"worked out\" — concluded, neither said nor read.\n"
        "scope \"person\" — about the person speaking; scope \"house\" — true of the home whoever asks.\n"
        + ("This conversation was at a shared room device: nobody is identified, so only \"house\" notes can be kept.\n"
           if room else "")
        + "\nAnswer with JSON only:\n"
        "{\"notes\":[{\"scope\":\"person|house\",\"subject\":\"short filing name — reuse one already there where it fits\","
        "\"line\":\"one sentence saying what that subject holds\",\"text\":\"the note\",\"kind\":\"told|read|worked out\","
        "\"tool\":\"for read: the tool\",\"replaces\":\"the exact text of a kept note this one corrects, if any\"}]}\n"
        "If the person asked for something already kept to be forgotten, give its exact text in \"forget\":[...] beside \"notes\".\n"
        "Nothing worth keeping: {\"notes\":[]}\n\n"
        "ALREADY KEPT:\n" + ("\n".join(have[-150:]) or "(nothing)") + "\n\n"
        "THE CONVERSATION:\n" + "\n".join(lines))


_LAST_FORGET: list = []


def _parse(text):
    """The AI's answer -> list of notes, or None when it is not an answer. What it was asked to forget is left in
    _LAST_FORGET for the write that called this."""
    del _LAST_FORGET[:]
    s = str(text or "")
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        d = json.loads(s[a:b + 1])
    except Exception:
        return None
    notes = d.get("notes") if isinstance(d, dict) else None
    if isinstance(d, dict) and isinstance(d.get("forget"), list):
        _LAST_FORGET.extend(str(x) for x in d["forget"][:20] if x)
    return notes if isinstance(notes, list) else None


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


# ── keeping ──────────────────────────────────────────────────────────────────

def _bucket(store, scope, uid):
    if scope == "house":
        return store.setdefault("house", {})
    return store.setdefault("people", {}).setdefault(str(uid), {})


def write(key, ask=None, now=None, already=None) -> dict:
    """Ask the AI once about one finished conversation and file what it answers."""
    now = time.time() if now is None else now
    ask = ask or _ask_fn
    with _LOCK:
        p = _load(PENDING_PATH)
        row = p.get(_ks(key))
        if not row or not row.get("turns"):
            return {"ok": True, "kept": 0, "refused": 0, "nothing": True}
        turns = list(row["turns"])
    if ask is None:
        return {"ok": False, "error": "no AI"}
    uid = key[0]
    room = is_room_device(key[1])
    if already is None and _already_fn:
        try:
            already = _already_fn(uid)
        except Exception:
            already = []
    notes = None
    to_forget = []
    err = ""
    try:
        notes = _parse(ask(_brief(key, turns, view_all(uid), already or [])))
        to_forget = list(_LAST_FORGET)
        if notes is None:
            err = "not an answer"
    except Exception as e:                                       # noqa: BLE001
        err = "%s: %s" % (type(e).__name__, str(e)[:120])
    if notes is None:
        with _LOCK:
            p = _load(PENDING_PATH)
            row = p.get(_ks(key)) or {}
            row["tries"] = int(row.get("tries") or 0) + 1
            if row["tries"] >= _MAX_TRIES:
                p.pop(_ks(key), None)
                print("  [notes] a conversation was let go after %d tries — the AI did not answer (%s)" % (_MAX_TRIES, err), flush=True)
            else:
                p[_ks(key)] = row
            _save(PENDING_PATH, p)
        return {"ok": False, "error": err}
    tools_run = {r["tool"] for t in turns for r in (t.get("readings") or [])}
    where = next((t.get("where") for t in reversed(turns) if t.get("where")), "")
    kept = refused = 0
    with _LOCK:
        store = _load(NOTES_PATH)
        for n in notes[:20]:
            if not isinstance(n, dict):
                continue
            text = " ".join(str(n.get("text") or "").split())[:400]
            if _scrub_fn:
                try:
                    text = _scrub_fn(text)
                except Exception:
                    pass
            scope = "house" if str(n.get("scope")) == "house" else "person"
            title = " ".join(str(n.get("subject") or "").split())[:60]
            if not text or not title or _SECRET.search(text) or (room and scope == "person"):
                refused += 1
                continue
            kind = str(n.get("kind") or "").strip().lower()
            tool = str(n.get("tool") or "").strip()
            if kind == "read" and tool not in tools_run:
                kind, tool = "worked out", ""
            if kind not in KINDS:
                kind = "worked out"
            subs = _bucket(store, scope, uid)
            slug = _norm(title)
            sub = subs.setdefault(slug, {"title": title, "line": "", "notes": []})
            line = " ".join(str(n.get("line") or "").split())[:160]
            if line and (not sub.get("line") or len(sub["line"]) < 4):
                sub["line"] = line
            rep = _norm(n.get("replaces"))
            if rep:                                              # 1763: the note it corrects may be kept under anyone
                for _b in [store.get("house") or {}] + list((store.get("people") or {}).values()):
                    for s2 in _b.values():
                        s2["notes"] = [x for x in s2.get("notes") or [] if _norm(x.get("text")) != rep]
            if any(_norm(x.get("text")) == _norm(text) for x in sub["notes"]):
                continue
            frm = {"where": where, "device": "room device" if room else "app"}
            if kind == "read":
                frm["tool"] = tool
            sub["notes"] = (sub["notes"] + [{"text": text, "kind": kind, "when": now, "from": frm}])[-_MAX_NOTES:]
            kept += 1
        for subs in [store.get("house") or {}] + list((store.get("people") or {}).values()):
            for slug in [s for s, v in subs.items() if not v.get("notes")]:
                subs.pop(slug)
        _save(NOTES_PATH, store)
        p = _load(PENDING_PATH)
        p.pop(_ks(key), None)
        _save(PENDING_PATH, p)
    forgotten = sum(1 for t in to_forget if forget_everywhere(t, exact=True))
    if kept or refused or forgotten:
        print("  [notes] kept %d, refused %d, forgot %d, from a conversation of %d turns" % (kept, refused, forgotten, len(turns)), flush=True)
    return {"ok": True, "kept": kept, "refused": refused, "forgotten": forgotten}


def view(uid) -> dict:
    """What is kept: this person's notes, and the house's. Subjects by name, each with its line and notes."""
    store = _load(NOTES_PATH)

    def subs(d):
        return [{"title": v.get("title") or k, "line": v.get("line") or "", "notes": list(v.get("notes") or [])}
                for k, v in sorted((d or {}).items())]
    return {"mine": subs((store.get("people") or {}).get(str(uid))), "house": subs(store.get("house"))}


# ── in front of Assist (register 1758, stage 4) ──────────────────────────────
# Every turn, what has been kept is put in front of Assist: this person's notes and the house's, each with how it is
# known and the day it was kept. While they are few, all of them, in full. When there are more than fit, a person's own
# stay; of the house's, the subjects most recently added to stay in full and the rest are listed by subject and their one
# line — Assist's memory tool (memory_get, already in its hands) returns every note.
# The heading is the only wording Assist is given about them: what the marks mean. What to do with a note is its own.
FRONT_BUDGET = 6000      # characters of notes in full
FRONT_HEAD = ("KEPT FROM EARLIER CONVERSATIONS — each with how it is known (told by a person; read from the house by a "
              "tool; worked out, so less sure) and the day it was kept.")


def _day(ts) -> str:
    try:
        import datetime
        d = datetime.datetime.fromtimestamp(float(ts))
        return "%d %s" % (d.day, d.strftime("%b"))
    except Exception:
        return "?"


def _mark(n) -> str:
    k = n.get("kind") or "worked out"
    if k == "read" and (n.get("from") or {}).get("tool"):
        k = "read by %s" % n["from"]["tool"]
    return "(%s, %s)" % (k, _day(n.get("when")))


def _full(sub) -> str:
    return "  %s — %s\n%s" % (sub["title"], sub.get("line") or "", "\n".join(
        "    • %s %s" % (n.get("text"), _mark(n)) for n in sub.get("notes") or []))


def in_front(uid, who="", hide_mine=False) -> str:
    """The block for this turn, or '' when nothing is kept. Register 1763: everyone's notes, each under their name —
    this person's first. hide_mine (the record of the turn, 1760): people's notes by subject and count, never words."""
    try:
        v = view_all(uid)
    except Exception:
        return ""
    people = ([(who or "this person", v["mine"])] if v.get("mine") else []) + list(v.get("people") or [])
    house = v.get("house") or []
    if not people and not house:
        return ""
    out = [FRONT_HEAD]
    used = 0
    for nm, subs in people:
        if hide_mine:
            n = sum(len(s.get("notes") or []) for s in subs)
            out.append("About %s: [%d note%s — %s]" % (nm, n, "" if n == 1 else "s", "; ".join(s["title"] for s in subs)))
            continue
        out.append("About %s:" % nm)
        for s in subs:
            t = _full(s)
            used += len(t)
            out.append(t)
    if house:
        out.append("About the house:")
        newest = sorted(house, key=lambda s: max([float(n.get("when") or 0) for n in s.get("notes") or []] or [0]), reverse=True)
        full_ids, listed = set(), []
        for s in newest:
            t = _full(s)
            if used + len(t) <= FRONT_BUDGET or not full_ids and not people:
                used += len(t)
                full_ids.add(id(s))
            else:
                listed.append(s)
        for s in house:                                          # in filing order, so the block reads the same turn to turn
            if id(s) in full_ids:
                out.append(_full(s))
        if listed:
            out.append("  Also kept, by subject (memory_get returns them in full): "
                       + "; ".join("%s — %s" % (s["title"], s.get("line") or "") for s in sorted(listed, key=lambda s: s["title"])))
    return "\n".join(out)


# ── read, correct, forget (register 1759, stage 5) ───────────────────────────
# A person's notes are shown only to that person, and that person can put one right or strike it. The house's notes are
# the installer's to put right. Whose store is touched is decided here by who is asking — never by a name in the request.
def _subs_for(store, uid, scope):
    if scope == "house":
        return store.get("house") or {}
    return (store.get("people") or {}).get(str(uid)) or {}


def forget(uid, scope, text) -> bool:
    want = _norm(text)
    if not want:
        return False
    with _LOCK:
        store = _load(NOTES_PATH)
        subs = _subs_for(store, uid, scope)
        hit = False
        for slug in list(subs):
            keep = [n for n in subs[slug].get("notes") or [] if _norm(n.get("text")) != want]
            if len(keep) != len(subs[slug].get("notes") or []):
                hit = True
                subs[slug]["notes"] = keep
                if not keep:
                    subs.pop(slug)
        if hit:
            _save(NOTES_PATH, store)
        return hit


def correct(uid, scope, text, to, now=None) -> bool:
    """A person puts a note right. It is then TOLD — a person said so — whatever it was before."""
    want = _norm(text)
    new = " ".join(str(to or "").split())[:400]
    if not want or not new or _SECRET.search(new):
        return False
    if _scrub_fn:
        try:
            new = _scrub_fn(new)
        except Exception:
            pass
    with _LOCK:
        store = _load(NOTES_PATH)
        for sub in _subs_for(store, uid, scope).values():
            for n in sub.get("notes") or []:
                if _norm(n.get("text")) == want:
                    n["text"] = new
                    n["kind"] = "told"
                    n["when"] = time.time() if now is None else now
                    n["from"] = {"where": "", "device": "memory page"}
                    _save(NOTES_PATH, store)
                    return True
    return False


def counts() -> dict:
    """How many notes each person has — for the installer, who is never shown what they say."""
    out = {}
    for uid, subs in ((_load(NOTES_PATH).get("people")) or {}).items():
        n = sum(len(s.get("notes") or []) for s in (subs or {}).values())
        if n:
            out[uid] = n
    return out


# ── one memory for the home (register 1763) ──────────────────────────────────
# Dave, 9 Dec 2026: "this needs to be exactly the same as the conversations on iPads or mobiles"; "look into why this mic
# is independant of the rest of assist". ProOS kept a memory per login and gave each login only its own, so the house's
# microphone was handed nothing a person had told Assist in an app. There is one Assist: what is kept about anyone is in
# front of it everywhere, under the name of the person it is about.
_names_fn = None         # set by assist: user id -> the person's name


def _name_of(uid) -> str:
    try:
        return (_names_fn(uid) if _names_fn else "") or "someone"
    except Exception:
        return "someone"


def view_all(uid="") -> dict:
    """Everything kept: `mine` (this person's), `people` [(name, subjects)] for everyone else, and the house's."""
    store = _load(NOTES_PATH)

    def subs(d):
        return [{"title": v.get("title") or k, "line": v.get("line") or "", "notes": list(v.get("notes") or [])}
                for k, v in sorted((d or {}).items())]
    ppl = store.get("people") or {}
    return {"mine": subs(ppl.get(str(uid))) if uid else [],
            "people": [(_name_of(k), subs(v)) for k, v in sorted(ppl.items()) if str(k) != str(uid) and v],
            "house": subs(store.get("house"))}


def forget_everywhere(text, exact=False) -> int:
    """Told to forget something: struck wherever it is kept — anyone's notes or the house's. exact: the whole note's
    words; otherwise any note that contains the words. Returns how many were struck."""
    want = _norm(text)
    if len(want) < 4:
        return 0
    n = 0
    with _LOCK:
        store = _load(NOTES_PATH)
        for subs in [store.get("house") or {}] + list((store.get("people") or {}).values()):
            for slug in list(subs):
                notes = subs[slug].get("notes") or []
                keep = [x for x in notes if not ((_norm(x.get("text")) == want) if exact else (want in _norm(x.get("text"))))]
                n += len(notes) - len(keep)
                subs[slug]["notes"] = keep
                if not keep:
                    subs.pop(slug)
        if n:
            _save(NOTES_PATH, store)
    return n


def forget_all() -> None:
    """Factory reset."""
    with _LOCK:
        for p in (NOTES_PATH, PENDING_PATH):
            try:
                os.remove(p)
            except Exception:
                pass


# ── the clock ────────────────────────────────────────────────────────────────

def sweep(now=None) -> int:
    n = 0
    for key in due(now):
        try:
            write(key, now=now)
            n += 1
        except Exception as e:                                   # noqa: BLE001
            print("  [notes] the writer failed on a conversation: %s" % e, flush=True)
    return n


def _loop():
    while True:
        time.sleep(SWEEP_EVERY_S)
        try:
            if _ask_fn:
                sweep()
        except Exception:
            pass


def _ensure_sweeper():
    global _thread
    if not SWEEP or _thread is not None:
        return
    with _LOCK:
        if _thread is None:
            _thread = threading.Thread(target=_loop, name="quiet-writer", daemon=True)
            _thread.start()
