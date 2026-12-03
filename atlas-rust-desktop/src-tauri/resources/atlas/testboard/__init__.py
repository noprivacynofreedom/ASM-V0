"""Test rounds for the Test Suite page: one tab per round, a pass carries forward, history is kept.

Shipped with the app (this folder, replaced on every update):
  rounds/NNN-<slug>.json  one file per round, read in file-name order. See rounds/README.txt.
  coverage.json           optional, written by the regression work: which cards automated tests cover.
Written on the user's PC (<ATLAS_DATA_DIR>/testboard-marks.json, never touched by an update):
  the marks (works / broken / untested + note) per round, and every submitted round.

A card is asked again in a new round when it is new, was not passed (broken, left untested, or
"not ticked" in a round recorded elsewhere), or its round file lists it under "changed" after its pass.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATES = ("works", "broken", "untested")
MARK_STATES = STATES + ("clear",)
LEVELS = ("full", "part", "none")
NOTE_MAX = 300
ROUND_NOTE_MAX = 2000
_LOCK = threading.RLock()


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _def_dir(def_dir):
    return Path(def_dir) if def_dir is not None else HERE


def _marks_path(data_dir):
    return Path(data_dir) / "testboard-marks.json"


# ---- shipped definitions -------------------------------------------------------------------

def _id_list(round_, key):
    ids = round_.get(key) or []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise ValueError(f"round {round_.get('id')}: {key} must be a list of card ids")
    return ids


def load_rounds(def_dir=None):
    """The shipped rounds, oldest first. A malformed file raises ValueError naming it."""
    rounds, seen = [], set()
    for path in sorted((_def_dir(def_dir) / "rounds").glob("*.json")):
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"{path.name}: cannot read ({exc})") from exc
        if not isinstance(r, dict):
            raise ValueError(f"{path.name}: expected a JSON object")
        for key in ("id", "name", "build"):
            if not str(r.get(key) or "").strip():
                raise ValueError(f"{path.name}: {key} is required")
        if r["id"] in seen:
            raise ValueError(f"{path.name}: round id {r['id']} is used twice")
        seen.add(r["id"])
        cards = r.get("cards") or []
        if not isinstance(cards, list):
            raise ValueError(f"{path.name}: cards must be a list")
        for c in cards:
            if not isinstance(c, dict) or not all(str(c.get(k) or "").strip() for k in ("id", "area", "title", "how")):
                raise ValueError(f"{path.name}: every card needs id, area, title and how")
        _id_list(r, "changed"), _id_list(r, "removed")
        if r.get("recorded") is not None:
            _id_list(r["recorded"] if isinstance(r["recorded"], dict) else {}, "works")
        rounds.append(r)
    return rounds


def load_coverage(def_dir=None):
    """{card id: {level, tests, left_by_hand}} from coverage.json, or None when it is missing or unreadable."""
    try:
        raw = json.loads((_def_dir(def_dir) / "coverage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    out = {}
    for cid, row in raw.items():
        row = row if isinstance(row, dict) else {}
        tests = row.get("tests")
        out[str(cid)] = {
            "level": row.get("level") if row.get("level") in LEVELS else "none",
            "tests": [str(t) for t in tests] if isinstance(tests, list) else [],
            "left_by_hand": str(row.get("left_by_hand") or ""),
        }
    return out


# ---- the user's marks ----------------------------------------------------------------------

def _empty_store():
    return {"version": 1, "rounds": {}, "submissions": []}


def _load_store(data_dir):
    path = _marks_path(data_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_store()
    except OSError as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc
    try:
        store = json.loads(text)
        if not isinstance(store, dict) or not isinstance(store.get("rounds", {}), dict):
            raise ValueError("not a marks file")
    except ValueError as exc:
        # Never overwrite it: the user's history is in there. Rename it to start fresh.
        raise ValueError(f"{path} is damaged ({exc}). It was not changed. Rename it to start a new one.") from exc
    store.setdefault("rounds", {})
    if not isinstance(store.get("submissions"), list):
        store["submissions"] = []
    store["version"] = 1
    return store


def _save_store(data_dir, store):
    path = _marks_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(store, ensure_ascii=False, indent=1))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---- computing what each round shows -------------------------------------------------------

def _views(rounds, store, coverage):
    """One view per round, oldest first. Each card says its state, the group it sits in and why."""
    defs, first_seen, last, stale = {}, {}, {}, {}
    views = []
    for index, r in enumerate(rounds):
        is_open = index == len(rounds) - 1 and not r.get("recorded")
        for cid in r.get("removed") or []:
            for table in (defs, first_seen, last, stale):
                table.pop(cid, None)
        for c in r.get("cards") or []:
            defs[c["id"]] = {k: str(c[k]) for k in ("id", "area", "title", "how")}
            first_seen.setdefault(c["id"], r["id"])
        for cid in r.get("changed") or []:
            if cid in defs:
                stale[cid] = True
        recorded = r.get("recorded")
        works = set((recorded or {}).get("works") or [])
        own_marks = {} if recorded else (store["rounds"].get(r["id"]) or {}).get("marks") or {}
        cards, counts = [], {s: 0 for s in ("works", "broken", "untested", "passed", "covered", "not_ticked")}
        for cid, d in defs.items():
            own = ({"state": "works" if cid in works else "not_ticked", "note": ""} if recorded
                   else own_marks.get(cid) if isinstance(own_marks.get(cid), dict) else None)
            prev = last.get(cid)
            carried = bool(prev and prev["state"] == "works" and not stale.get(cid))
            cover = None if coverage is None else coverage.get(cid) or {"level": "none", "tests": [], "left_by_hand": ""}
            covered = is_open and not carried and bool(cover and cover["level"] == "full")
            base = "passed" if carried else "covered" if covered else "ask"
            if first_seen[cid] == r["id"]:
                why = "new"
            elif stale.get(cid):
                why = "changed"
            else:
                why = prev["state"] if prev else "untested"
            if own:
                state, group = own["state"], "ask"
            else:
                state, group = {"passed": "passed", "covered": "covered", "ask": "untested"}[base], base
            card = dict(d, state=state, group=group, why=why if group == "ask" else "",
                        note=str(own.get("note") or "") if own and state == "broken" else "",
                        passed_build=prev["build"] if carried else "", can_clear=bool(own) and base != "ask" and is_open,
                        coverage=cover if is_open or cover is None else None)
            cards.append(card)
            counts[state] = counts.get(state, 0) + 1
            if own:
                last[cid] = {"state": own["state"], "build": r["build"]}
                stale[cid] = False
        views.append({"id": r["id"], "name": r["name"], "build": r["build"], "date": str(r.get("date") or ""),
                      "open": is_open, "recorded": bool(recorded), "cards": cards, "counts": counts,
                      "note": str((store["rounds"].get(r["id"]) or {}).get("note") or "")})
    return views


def _snapshot(view, note, source, at):
    return {"round_id": view["id"], "name": view["name"], "build": view["build"], "date": view["date"],
            "submitted_at": at, "note": note, "source": source, "counts": dict(view["counts"]),
            "cards": [{"id": c["id"], "area": c["area"], "title": c["title"], "state": c["state"], "note": c["note"],
                       "passed_build": c["passed_build"], "coverage": (c["coverage"] or {}).get("level", "")}
                      for c in view["cards"]]}


def board(data_dir, def_dir=None):
    """Everything the page draws: every round (oldest first), which one is open, the submissions so far."""
    rounds = load_rounds(def_dir)
    coverage = load_coverage(def_dir)
    with _LOCK:
        store = _load_store(data_dir)
    views = _views(rounds, store, coverage)
    subs = [{k: s.get(k) for k in ("round_id", "name", "build", "submitted_at", "note", "counts")}
            for s in store["submissions"] if isinstance(s, dict)]
    return {"rounds": views, "open_round": next((v["id"] for v in views if v["open"]), None),
            "coverage_loaded": coverage is not None, "submissions": subs}


def mark(data_dir, round_id, card_id, state, note=None, def_dir=None):
    """Set one card of the open round: works, broken (with a note), untested, or clear (back to the carried state)."""
    if state not in MARK_STATES:
        raise ValueError(f"state must be one of {', '.join(MARK_STATES)}")
    if note is not None and len(str(note)) > NOTE_MAX:
        raise ValueError(f"A note is at most {NOTE_MAX} characters")
    rounds = load_rounds(def_dir)
    with _LOCK:
        store = _load_store(data_dir)
        views = _views(rounds, store, load_coverage(def_dir))
        view = next((v for v in views if v["id"] == round_id), None)
        if view is None or not view["open"]:
            raise ValueError("Only the newest round, if it is not closed, takes marks")
        if card_id not in {c["id"] for c in view["cards"]}:
            raise ValueError(f"No card {card_id!r} in this round")
        marks = store["rounds"].setdefault(round_id, {}).setdefault("marks", {})
        if state == "clear":
            marks.pop(card_id, None)
        else:
            old = marks.get(card_id) or {}
            marks[card_id] = {"state": state, "at": _now(),
                              "note": str(note).strip() if note is not None else str(old.get("note") or "")}
        _save_store(data_dir, store)
    return board(data_dir, def_dir)


def submit(data_dir, round_id, note="", def_dir=None):
    """Log the open round as it stands now. Marks stay editable; each submit is a separate record."""
    note = str(note or "").strip()
    if len(note) > ROUND_NOTE_MAX:
        raise ValueError(f"The note is at most {ROUND_NOTE_MAX} characters")
    rounds = load_rounds(def_dir)
    with _LOCK:
        store = _load_store(data_dir)
        view = next((v for v in _views(rounds, store, load_coverage(def_dir)) if v["id"] == round_id), None)
        if view is None or not view["open"]:
            raise ValueError("Only the newest round, if it is not closed, can be submitted")
        snap = _snapshot(view, note, "user", _now())
        store["submissions"].append(snap)
        store["rounds"].setdefault(round_id, {})["note"] = note
        _save_store(data_dir, store)
    return snap


def latest(data_dir, def_dir=None):
    """The latest submitted round as a log record; before any submit here, the newest recorded round."""
    with _LOCK:
        store = _load_store(data_dir)
    subs = [s for s in store["submissions"] if isinstance(s, dict)]
    if subs:
        return subs[-1]
    views = [v for v in _views(load_rounds(def_dir), store, None) if v["recorded"]]
    return _snapshot(views[-1], "", "recorded", views[-1]["date"]) if views else None


def export(data_dir, def_dir=None):
    """Write a copy of all rounds and submissions to <data>/exports/ and return its path."""
    body = board(data_dir, def_dir)
    with _LOCK:
        submissions = _load_store(data_dir)["submissions"]
    out = Path(data_dir) / "exports"
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path, n = out / f"test-board-{stamp}.json", 1
    while path.exists():
        n += 1
        path = out / f"test-board-{stamp}-{n}.json"
    path.write_text(json.dumps({"exported_at": _now(), "rounds": body["rounds"], "submissions": submissions},
                               ensure_ascii=False, indent=1), encoding="utf-8")
    return str(path)


def api(method, path, data_dir, payload=None):
    """The HTTP side for server.py: returns (status, JSON-ready dict)."""
    route = path.split("?", 1)[0]
    try:
        if method == "GET" and route == "/api/testboard":
            return 200, {"ok": True, **board(data_dir)}
        if method == "GET" and route == "/api/testboard/latest":
            got = latest(data_dir)
            return (200, {"ok": True, **got}) if got else (404, {"ok": False, "error": "No round has been submitted yet"})
        if method == "POST" and route == "/api/testboard":
            p = payload if isinstance(payload, dict) else {}
            action = str(p.get("action") or "").strip().lower()
            if action == "mark":
                return 200, {"ok": True, **mark(data_dir, str(p.get("round_id") or ""), str(p.get("card_id") or ""),
                                                 str(p.get("state") or ""), p.get("note"))}
            if action == "submit":
                snap = submit(data_dir, str(p.get("round_id") or ""), p.get("note"))
                return 200, {"ok": True, "submitted": snap, **board(data_dir)}
            if action == "export":
                return 200, {"ok": True, "path": export(data_dir)}
            raise ValueError("action must be one of: mark, submit, export")
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    return 404, {"ok": False, "error": "Unknown test board endpoint"}
