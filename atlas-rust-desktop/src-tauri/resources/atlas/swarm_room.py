"""Swarm Room: a live chat room per task where bots and people sync work.

Each room is one append-only JSONL file: <ATLAS_DATA_DIR>/rooms/<room>.jsonl.
The server (server.py), the bots' MCP tools (this file run as a stdio MCP server)
and any other process append to the same file, so they all see one history.
The page follows a room live through GET /api/room/<id>/stream (server-sent events).

Message kinds:
  message      plain chat
  claim        "I am working on these files" (files required; refused if someone else holds one)
  progress     status update, may carry proof (edits, tests, commits)
  patch-ready  work is ready for review
  blocked      cannot continue
  question     needs an answer
  handoff      pass work to `to`; the sender's claims on `files` (or all of them) move to `to`
  ack          "seen / accepted" for message `ref`
  done         finished; releases the sender's claims on `files` (or all of them)

Tools: room_list (read), room_read (read), room_post (write).
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
KINDS = ("message", "claim", "progress", "patch-ready", "blocked", "question", "handoff", "ack", "done")
# Kinds that wait for an ack from the person or bot they are addressed to.
NEEDS_ACK = ("handoff", "question", "blocked", "patch-ready")
PROOF_TYPES = ("edit", "test", "commit", "cmd", "note")
MAX_TEXT = 4000
MAX_FILES = 50
MAX_PROOF = 30
_LOCK = threading.Lock()


def resolve_data_dir(data_dir=None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    env = os.environ.get("ATLAS_DATA_DIR", "").strip()
    return Path(env) if env else HERE


def room_id(raw) -> str:
    rid = re.sub(r"[^a-z0-9_-]", "-", str(raw or "").strip().lower()).strip("-")[:48]
    if len(rid) < 2:
        raise ValueError("Room name needs at least 2 letters or digits")
    return rid


def room_path(data_dir, room) -> Path:
    return resolve_data_dir(data_dir) / "rooms" / f"{room_id(room)}.jsonl"


def _clean_file(p) -> str:
    p = str(p or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p[:240]


def _load(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue  # a half-written line from a crash: skip it, keep the rest
            if isinstance(row, dict):
                out.append(row)
    return out


def fold(events: list[dict]) -> dict:
    """Current room state from its history: file claims, acks, waiting items, members."""
    claims: dict[str, dict] = {}
    acked: dict[str, list[str]] = {}
    members: dict[str, dict] = {}
    for ev in events:
        who, kind, files = ev.get("from", ""), ev.get("kind"), ev.get("files") or []
        members[who] = {"name": who, "last_ts": ev.get("ts"), "last_kind": kind}
        if kind == "claim":
            for f in files:
                claims[f] = {"by": who, "id": ev.get("id"), "ts": ev.get("ts")}
        elif kind in ("done", "handoff"):
            mine = [f for f, c in claims.items() if c["by"] == who]
            for f in (files or mine):
                if claims.get(f, {}).get("by") != who:
                    continue
                if kind == "done" or not ev.get("to") or ev.get("to") == "all":
                    claims.pop(f, None)
                else:
                    claims[f] = {"by": ev["to"], "id": ev.get("id"), "ts": ev.get("ts")}
        elif kind == "ack" and ev.get("ref"):
            acked.setdefault(ev["ref"], [])
            if who not in acked[ev["ref"]]:
                acked[ev["ref"]].append(who)
    waiting = [ev["id"] for ev in events if ev.get("kind") in NEEDS_ACK and not acked.get(ev.get("id"))]
    for m in members.values():
        m["files"] = sorted(f for f, c in claims.items() if c["by"] == m["name"])
    return {"claims": claims, "acked": acked, "waiting": waiting, "members": list(members.values())}


def read_room(data_dir, room, after: int = 0, limit: int = 300) -> dict:
    """Events after index `after` (0 = from the start, newest `limit` only) plus the full current state."""
    rid = room_id(room)
    events = _load(room_path(data_dir, rid))
    total = len(events)
    after = max(0, int(after or 0))
    tail = events[after:]
    if not after and len(tail) > limit:
        tail = tail[-limit:]
    return {"ok": True, "room": rid, "total": total, "events": tail, "state": fold(events)}


def list_rooms(data_dir) -> dict:
    root = resolve_data_dir(data_dir) / "rooms"
    rooms = []
    if root.is_dir():
        for p in root.glob("*.jsonl"):
            events = _load(p)
            st = fold(events)
            last = events[-1] if events else {}
            rooms.append({"room": p.stem, "count": len(events), "last_ts": last.get("ts"),
                          "last_from": last.get("from"), "last_text": str(last.get("text") or "")[:120],
                          "claims": len(st["claims"]), "waiting": len(st["waiting"])})
    rooms.sort(key=lambda r: r["last_ts"] or 0, reverse=True)
    return {"ok": True, "rooms": rooms}


def post(data_dir, room, payload: dict) -> dict:
    """Validate and append one message. Returns {ok, event, state}. Raises ValueError on bad input."""
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    rid = room_id(room)
    who = str(payload.get("from") or "").strip()[:40]
    if not who:
        raise ValueError("'from' is required: who is posting")
    kind = str(payload.get("kind") or "message").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"Unknown kind '{kind}'. Use one of: {', '.join(KINDS)}")
    text = str(payload.get("text") or "").strip()[:MAX_TEXT]
    raw_files = payload.get("files") or []
    if isinstance(raw_files, str):
        raw_files = [x for x in re.split(r"[,\n]", raw_files)]
    files = [f for f in dict.fromkeys(_clean_file(x) for x in list(raw_files)[:MAX_FILES]) if f]
    to = str(payload.get("to") or "").strip()[:40] or None
    ref = str(payload.get("ref") or "").strip()[:64] or None
    proof = []
    for item in (payload.get("proof") or [])[:MAX_PROOF]:
        if not isinstance(item, dict):
            continue
        ptype = str(item.get("type") or "note").lower()
        proof.append({"type": ptype if ptype in PROOF_TYPES else "note",
                      "title": str(item.get("title") or "")[:200],
                      "detail": str(item.get("detail") or "")[:8000],
                      **({"ok": bool(item["ok"])} if "ok" in item else {})})
    if kind == "claim" and not files:
        raise ValueError("A claim needs the files you are taking")
    if kind == "handoff" and not to:
        raise ValueError("A handoff needs 'to': who takes the work")
    if kind == "ack" and not ref:
        raise ValueError("An ack needs 'ref': the id of the message you accept")
    if kind not in ("ack", "done", "claim") and not text and not proof:
        raise ValueError("Write some text")

    path = room_path(data_dir, rid)
    with _LOCK:
        events = _load(path)
        state = fold(events)
        if kind == "claim":
            taken = [f"{f} (held by {state['claims'][f]['by']})" for f in files
                     if f in state["claims"] and state["claims"][f]["by"] != who]
            if taken:
                raise ValueError("Already claimed: " + "; ".join(taken) + ". Ask them for a handoff first.")
        if kind == "ack" and not any(ev.get("id") == ref for ev in events):
            raise ValueError(f"No message '{ref}' in room {rid}")
        ev = {"id": f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}", "ts": int(time.time() * 1000),
              "room": rid, "from": who, "kind": kind, "text": text}
        if to:
            ev["to"] = to
        if files:
            ev["files"] = files
        if ref:
            ev["ref"] = ref
        if proof:
            ev["proof"] = proof
        path.parent.mkdir(parents=True, exist_ok=True)
        # One write per line with O_APPEND, so lines from other processes never interleave mid-line.
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        events.append(ev)
        return {"ok": True, "event": ev, "state": fold(events)}


def follow(data_dir, room, after: int, stop=lambda: False, poll: float = 0.4, heartbeat: float = 15.0):
    """Yield ("event", index, dict) for every line after index `after` as it is written,
    and ("ping", None, None) when quiet. Watches the file, so posts from any process show up."""
    path = room_path(data_dir, room)
    index, offset, last_beat = 0, 0, time.monotonic()
    while not stop():
        size = path.stat().st_size if path.is_file() else 0
        if size < offset:  # file replaced: start over
            index, offset = 0, 0
        if size > offset:
            with path.open("rb") as fh:
                fh.seek(offset)
                chunk = fh.read(size - offset)
            end = chunk.rfind(b"\n")
            if end >= 0:
                offset += end + 1
                for line in chunk[:end].split(b"\n"):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line.decode("utf-8"))
                    except ValueError:
                        continue
                    index += 1
                    if index > after:
                        yield "event", index, row
                last_beat = time.monotonic()
                continue
        if time.monotonic() - last_beat >= heartbeat:
            last_beat = time.monotonic()
            yield "ping", None, None
        time.sleep(poll)


# ---------- MCP server (stdio, newline-delimited JSON-RPC) ----------
_ROOM = {"type": "string", "description": "Room name, usually the task or branch, e.g. 'swarm-room' or 'fix-login'"}
TOOLS = [
    ("room_list", "List Swarm Rooms with message count, open file claims and items waiting for an ack.",
     {"type": "object", "properties": {}}),
    ("room_read", "Read a Swarm Room: recent messages and who holds which files. Read before you claim "
                  "or edit files so you do not clash with another worker. Pass `after` (the `total` from "
                  "your last read) to get only new messages.",
     {"type": "object", "properties": {"room": _ROOM, "after": {"type": "integer", "minimum": 0}},
      "required": ["room"]}),
    ("room_post", "Post to a Swarm Room so other workers and the user see what you do. Kinds: "
                  "message, claim (files required; refused if another worker holds one), progress, "
                  "patch-ready, blocked, question, handoff (to required; your claims move to them), "
                  "ack (ref = message id), done (releases your claims). Attach proof of real work: "
                  "[{type: edit|test|commit|cmd|note, title, detail, ok}].",
     {"type": "object", "properties": {
         "room": _ROOM,
         "from": {"type": "string", "description": "Your name in the room, e.g. your bot name"},
         "kind": {"type": "string", "enum": list(KINDS)},
         "text": {"type": "string"},
         "to": {"type": "string", "description": "Who this is for (a name, or 'all')"},
         "files": {"type": "array", "items": {"type": "string"}, "description": "Repo-relative file paths"},
         "ref": {"type": "string", "description": "Message id this answers (needed for ack)"},
         "proof": {"type": "array", "items": {"type": "object", "properties": {
             "type": {"type": "string", "enum": list(PROOF_TYPES)}, "title": {"type": "string"},
             "detail": {"type": "string"}, "ok": {"type": "boolean"}}}}},
      "required": ["room", "from", "kind"]}),
]


def compact(read: dict) -> dict:
    """What a bot needs from a room, in few tokens: short lines, proof titles only, claims as file -> owner."""
    lines = []
    for ev in read["events"]:
        row = {"id": ev["id"], "from": ev["from"], "kind": ev["kind"]}
        for k in ("to", "files", "ref"):
            if ev.get(k):
                row[k] = ev[k]
        if ev.get("text"):
            row["text"] = ev["text"][:400]
        if ev.get("proof"):
            row["proof"] = [f"{p['type']}: {p['title']}" + ("" if "ok" not in p else (" PASS" if p["ok"] else " FAIL"))
                            for p in ev["proof"][:8]]
        lines.append(row)
    st = read["state"]
    return {"room": read["room"], "total": read["total"], "events": lines,
            "claims": {f: c["by"] for f, c in st["claims"].items()}, "waiting": st["waiting"]}


def proof_item(tool: str, event: dict, args_preview: str = "") -> dict:
    """One proof line for a bot's write step (file edit, commit, other change). No diff body: the chat has it."""
    status = str(event.get("status") or "").upper()
    diff = event.get("file_diff") or {}
    if diff:
        verb = "Created" if diff.get("action") == "created" else "Edited"
        kind, title = "edit", f"{verb} {diff.get('display_path')} (+{diff.get('added', 0)} -{diff.get('removed', 0)})"
    else:
        kind = "commit" if "commit" in tool else "cmd"
        title = f"{tool}({args_preview[:100]})" if args_preview else tool
    item = {"type": kind, "title": title[:200], "ok": status not in ("FAILED", "DENIED")}
    if not item["ok"]:
        item["detail"] = str(event.get("error") or status)[:300]
    return item


def autopost(data_dir, ctx: dict, items: list) -> None:
    """One 'progress' post with this round's write steps, in the room the bot joined. Never raises."""
    if not ctx.get("room") or not items:
        return
    try:
        bad = sum(1 for i in items if not i["ok"])
        text = f"{len(items)} step{'s' if len(items) != 1 else ''}" + (f", {bad} failed" if bad else "")
        post(data_dir, ctx["room"], {"from": ctx.get("from") or "atlas", "kind": "progress", "text": text,
                                     "proof": list(items)})
    except Exception:  # noqa: BLE001 - the room is a log; it must never break the reply
        pass
    items.clear()


def run_tool(name: str, args: dict, data_dir=None) -> dict:
    if name == "room_list":
        return list_rooms(data_dir)
    if name == "room_read":
        return compact(read_room(data_dir, args.get("room"), after=args.get("after") or 0, limit=30))
    if name == "room_post":
        res = post(data_dir, args.get("room"), args)
        st = res["state"]
        return {"ok": True, "id": res["event"]["id"], "claims": st["claims"], "waiting": st["waiting"]}
    raise ValueError(f"unknown tool {name}")


def handle(msg: dict, data_dir=None):
    """Return a JSON-RPC response dict, or None for notifications."""
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "atlas-swarm-room", "version": "1.0"}}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s in TOOLS]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        if name not in {t[0] for t in TOOLS}:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
        try:
            out = run_tool(name, params.get("arguments") or {}, data_dir)
            result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}]}
        except Exception as exc:  # noqa: BLE001 - the bot needs the reason, not a crash
            result = {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            resp = handle(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
