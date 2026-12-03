"""Atlas Live Task Hub & Watched-Document SSE Bus (stdlib only).

Unifies live execution telemetry from every Atlas subsystem and external CLI/PowerShell
runners into a single real-time feed powering the Claude-style Right Inspector Sidebar:

- Active & finished tasks (chat turns, MCP tool calls, swarm workers, scheduled jobs,
  and external shell/runner scripts via POST /api/live/ingest).
- Incremental stdout/stderr/output streaming with a bounded tail buffer per task.
- Watched workspace markdown documents (progress.md, DEVLOG.md, SPEC.md, etc.) with
  mtime change push events over SSE.
- Stop signaling (in-process cancel callbacks + stop_requested flag polled by external
  wrappers like tools/atlas_live_wrap.py).
"""
from __future__ import annotations

import collections
import json
import os
import pathlib
import re
import threading
import time
import uuid
from typing import Any, Callable


MAX_COMMAND_CHARS = 32 * 1024
MAX_OUTPUT_CHARS = 128 * 1024
MAX_DIFF_CHARS = 24 * 1024
MAX_STEPS = 40
MAX_REASONING_CHARS = 64 * 1024  # raw model reasoning of one reply: memory only, newest text wins
MAX_INSIGHT_CHARS = 1200
MAX_INSIGHT_FAILURES = 12
MAX_RETAINED_TASKS = 120
MAX_DOC_BYTES = 512 * 1024

_RUNNING_STATES = frozenset({"queued", "running", "waiting_approval"})
_TERMINAL_STATES = frozenset({"done", "stopped", "error"})
_VALID_KINDS = frozenset({"chat", "mcp", "swarm", "scheduler", "shell", "external"})
_TASK_ID_RE = re.compile(r"[^A-Za-z0-9._:-]+")
_SECRET_NAME_RE = re.compile(
    r"(^|/|\.)(env|secrets?|credentials?|id_rsa|id_ed25519|.*_key|.*\.pem|.*\.pfx|.*\.p12|.*\.kdbx|cloud_keys\.json)$",
    re.I,
)
_EXCLUDED_DIRS = frozenset({".git", "node_modules", "target", "__pycache__", ".venv", "venv"})

DEFAULT_PROGRESS_CANDIDATES = (
    "progress.md",
    "DEVLOG.md",
    "SPEC.md",
    "IDEA_STREAM.md",
    "BOOT_MAP.md",
    "swarm/BOARD.md",
    "swarm/HANDOFFS.md",
)


def _clean_task_id(raw: str | None) -> str:
    txt = _TASK_ID_RE.sub("_", str(raw or "").strip())[:96].strip("_")
    return txt or f"lt_{uuid.uuid4().hex[:12]}"


def _clean_kind(raw: str | None) -> str:
    k = str(raw or "external").strip().lower()
    return k if k in _VALID_KINDS else "external"


def _clean_status(raw: str | None, default: str = "running") -> str:
    s = str(raw or default).strip().lower()
    aliases = {
        "ok": "done",
        "completed": "done",
        "complete": "done",
        "finished": "done",
        "success": "done",
        "failed": "error",
        "fail": "error",
        "denied": "error",
        "cancelled": "stopped",
        "canceled": "stopped",
        "aborted": "stopped",
        "pending": "queued",
    }
    s = aliases.get(s, s)
    if s in _RUNNING_STATES or s in _TERMINAL_STATES:
        return s
    return default


def _truncate_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = "… [earlier output trimmed]\n"
    keep = max(0, limit - len(marker))
    return marker + text[-keep:]


def _sanitize_why(raw: Any) -> dict[str, str] | None:
    """Goal / approach / decisions of one reply, as short plain strings."""
    if not isinstance(raw, dict):
        return None
    out = {
        key: str(raw[key]).strip()[:MAX_INSIGHT_CHARS]
        for key in ("goal", "approach", "decisions")
        if isinstance(raw.get(key), str) and raw[key].strip()
    }
    return out or None


def _sanitize_next_time(raw: Any) -> dict[str, Any] | None:
    """Checks / evidence of one reply plus what failed in it."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    if isinstance(raw.get("checks"), str) and raw["checks"].strip():
        out["checks"] = raw["checks"].strip()[:MAX_INSIGHT_CHARS]
    failures = [str(x).strip()[:400] for x in (raw.get("failures") or []) if isinstance(x, str) and x.strip()]
    if failures:
        out["failures"] = failures[:MAX_INSIGHT_FAILURES]
    return out or None


def _sanitize_steps(raw: Any) -> list[dict[str, Any]]:
    """The tool steps of one reply, newest last. No tool output: only what ran, how it ended and how long it took."""
    out = []
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        took = row.get("duration_ms")
        out.append({
            "tool": str(row.get("tool") or "tool")[:120],
            "server": str(row.get("server") or "")[:80],
            "status": str(row.get("status") or "").upper()[:32],
            "duration_ms": took if isinstance(took, (int, float)) else None,
            "args": str(row.get("args_preview") or "")[:200],
            "error": str(row.get("error") or "")[:300],
        })
    return out[-MAX_STEPS:]


def _sanitize_file_diff(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    diff_text = str(raw.get("unified_diff") or raw.get("diff") or "")
    truncated = bool(raw.get("truncated", False))
    if len(diff_text) > MAX_DIFF_CHARS:
        diff_text = diff_text[:MAX_DIFF_CHARS] + "\n... [diff truncated]"
        truncated = True
    path = str(raw.get("path") or raw.get("display_path") or "").strip()[:400]
    if not path and not diff_text:
        return None
    display_path = str(raw.get("display_path") or os.path.basename(path.replace("\\", "/")) or path)[:160]
    action = str(raw.get("action") or "edited").strip().lower()
    if action not in ("created", "edited", "deleted"):
        action = "edited"
    try:
        added = max(0, int(raw.get("added") or 0))
    except (TypeError, ValueError):
        added = 0
    try:
        removed = max(0, int(raw.get("removed") or 0))
    except (TypeError, ValueError):
        removed = 0
    return {
        "path": path,
        "display_path": display_path,
        "action": action,
        "added": added,
        "removed": removed,
        "unified_diff": diff_text,
        "truncated": truncated,
    }


def safe_doc_path(root_dir: str | pathlib.Path | None, rel_path: str) -> pathlib.Path:
    """Resolve rel_path strictly inside root_dir; reject traversal, secrets, and excluded dirs."""
    if not root_dir:
        raise ValueError("No workspace root configured")
    root = pathlib.Path(root_dir).resolve()
    raw = str(rel_path or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or ":" in raw.split("/")[0]:
        raise ValueError("Document path must be a relative workspace path")
    candidate = (root / raw).resolve()
    try:
        rel = candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("Path escapes workspace root") from exc
    if any(part in _EXCLUDED_DIRS for part in rel.parts):
        raise ValueError("Path is inside an excluded directory")
    rel_posix = rel.as_posix()
    if _SECRET_NAME_RE.search(rel_posix):
        raise ValueError("Access to secret/credential files is blocked")
    return candidate


def read_live_doc(root_dir: str | pathlib.Path | None, rel_path: str) -> dict[str, Any]:
    """Read a safe UTF-8 text/markdown document inside root_dir for the Live Sidebar."""
    target = safe_doc_path(root_dir, rel_path)
    if not target.is_file():
        raise FileNotFoundError(f"Document not found: {rel_path}")
    st = target.stat()
    if st.st_size > MAX_DOC_BYTES:
        raw = target.read_bytes()[:MAX_DOC_BYTES]
        truncated = True
    else:
        raw = target.read_bytes()
        truncated = False
    if b"\x00" in raw[:4096]:
        raise ValueError("Binary files cannot be opened in the live document viewer")
    text = raw.decode("utf-8-sig", errors="replace")
    root = pathlib.Path(root_dir).resolve()
    rel_posix = target.relative_to(root).as_posix()
    return {
        "ok": True,
        "path": rel_posix,
        "name": target.name,
        "content": text,
        "mtime": round(st.st_mtime, 3),
        "size": st.st_size,
        "truncated": truncated,
    }


def list_live_docs(root_dir: str | pathlib.Path | None) -> list[dict[str, Any]]:
    """Return existing default progress/planning docs + top-level markdown files in root_dir."""
    if not root_dir:
        return []
    root = pathlib.Path(root_dir).resolve()
    if not root.is_dir():
        return []
    seen: set[str] = set()
    docs: list[dict[str, Any]] = []

    def _add(rel_p: str, pinned: bool = False):
        norm = rel_p.replace("\\", "/")
        if norm in seen:
            return
        try:
            full = safe_doc_path(root, norm)
        except ValueError:
            return
        if not full.is_file():
            return
        try:
            st = full.stat()
        except OSError:
            return
        seen.add(norm)
        docs.append({
            "path": norm,
            "name": full.name,
            "mtime": round(st.st_mtime, 3),
            "size": st.st_size,
            "pinned": pinned,
        })

    for cand in DEFAULT_PROGRESS_CANDIDATES:
        _add(cand, pinned=(cand in ("progress.md", "DEVLOG.md")))

    try:
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if child.is_file() and child.suffix.lower() in (".md", ".txt", ".log") and len(docs) < 24:
                _add(child.name, pinned=False)
    except OSError:
        pass
    return docs


def format_sse(ev: dict[str, Any]) -> bytes:
    """Encode an event dictionary as a valid UTF-8 Server-Sent Events frame."""
    seq = int(ev.get("seq") or 0)
    ev_type = str(ev.get("type") or "message").replace("\n", "").replace("\r", "")
    payload = json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
    return f"id: {seq}\nevent: {ev_type}\ndata: {payload}\n\n".encode("utf-8")


class LiveHub:
    """Thread-safe unified live task registry & SSE broadcaster."""

    def __init__(self, max_events: int = 2000, max_tasks: int = MAX_RETAINED_TASKS):
        self._cond = threading.Condition()
        self._seq = 0
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=max(100, int(max_events)))
        self._tasks: dict[str, dict[str, Any]] = {}
        self._order: collections.deque[str] = collections.deque()
        self._stop_fns: dict[str, Callable[[], Any]] = {}
        self._max_tasks = max(20, int(max_tasks))
        self._doc_mtimes: dict[str, float] = {}

    def _emit_locked(self, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        ev = {
            "seq": self._seq,
            "type": str(event_type),
            "ts": round(time.time(), 3),
            "data": data,
        }
        self._events.append(ev)
        self._cond.notify_all()
        return ev

    def _serialize_locked(self, t: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        started = float(t.get("started_at") or now)
        finished = t.get("finished_at")
        end_ts = float(finished) if isinstance(finished, (int, float)) else now
        out = {
            "id": t["id"],
            "kind": t["kind"],
            "title": t["title"],
            "command": t["command"],
            "output": t["output"],
            "status": t["status"],
            "exit_code": t.get("exit_code"),
            "pid": t.get("pid"),
            "model": t.get("model") or "",
            "route": t.get("route") or "host",
            "conversation_id": t.get("conversation_id") or "",
            "chat_title": t.get("chat_title") or "",
            "started_at": round(started, 3),
            "updated_at": round(float(t.get("updated_at") or started), 3),
            "finished_at": round(float(finished), 3) if isinstance(finished, (int, float)) else None,
            "duration_s": round(max(0.0, end_ts - started), 2),
            "stoppable": bool(t.get("status") in _RUNNING_STATES and (t["id"] in self._stop_fns or t.get("stoppable"))),
            "stop_requested": bool(t.get("stop_requested")),
            "file_diff": t.get("file_diff"),
            "tags": list(t.get("tags") or []),
            "hidden": bool(t.get("hidden")),
            "reasoning": t.get("reasoning") or "",
            "why": t.get("why"),
            "next_time": t.get("next_time"),
            "steps": list(t.get("steps") or []),
            "responder": t.get("responder") or "",
        }
        return out

    def _prune_locked(self):
        while len(self._order) > self._max_tasks:
            oldest = self._order[0]
            task = self._tasks.get(oldest)
            if task is not None and task.get("status") in _RUNNING_STATES:
                # Rotate active task so finished tasks get evicted first
                self._order.rotate(-1)
                if all(self._tasks.get(tid, {}).get("status") in _RUNNING_STATES for tid in self._order):
                    break
                continue
            self._order.popleft()
            self._tasks.pop(oldest, None)
            self._stop_fns.pop(oldest, None)

    def start_task(
        self,
        task_id: str | None = None,
        *,
        kind: str = "external",
        title: str = "",
        command: str = "",
        output: str = "",
        status: str = "running",
        pid: int | None = None,
        model: str = "",
        route: str = "host",
        conversation_id: str = "",
        chat_title: str = "",
        file_diff: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        stop_fn: Callable[[], Any] | None = None,
        stoppable: bool | None = None,
    ) -> dict[str, Any]:
        tid = _clean_task_id(task_id)
        now = time.time()
        clean_status = _clean_status(status, default="running")
        clean_kind = _clean_kind(kind)
        clean_title = str(title or "").strip()[:160] or f"{clean_kind} task {tid[:8]}"
        clean_cmd = str(command or "")[:MAX_COMMAND_CHARS]
        clean_out = _truncate_tail(str(output or ""), MAX_OUTPUT_CHARS)
        clean_diff = _sanitize_file_diff(file_diff)
        clean_tags = [str(x)[:32] for x in (tags or []) if str(x).strip()][:8]
        try:
            clean_pid = int(pid) if pid is not None and int(pid) > 0 else None
        except (TypeError, ValueError):
            clean_pid = None

        with self._cond:
            existing = self._tasks.get(tid)
            if existing is None:
                rec: dict[str, Any] = {
                    "id": tid,
                    "kind": clean_kind,
                    "title": clean_title,
                    "command": clean_cmd,
                    "output": clean_out,
                    "status": clean_status,
                    "exit_code": None,
                    "pid": clean_pid,
                    "model": str(model or "")[:120],
                    "route": str(route or "host")[:40],
                    "conversation_id": str(conversation_id or "")[:128],
                    "chat_title": str(chat_title or "")[:120],
                    "started_at": now,
                    "updated_at": now,
                    "finished_at": now if clean_status in _TERMINAL_STATES else None,
                    "stoppable": bool(stoppable if stoppable is not None else (stop_fn is not None or clean_kind in ("external", "shell", "chat", "swarm"))),
                    "stop_requested": False,
                    "file_diff": clean_diff,
                    "tags": clean_tags,
                    "hidden": False,
                }
                self._tasks[tid] = rec
                self._order.append(tid)
                self._prune_locked()
            else:
                rec = existing
                rec["kind"] = clean_kind or rec["kind"]
                if title:
                    rec["title"] = clean_title
                if command:
                    rec["command"] = clean_cmd
                if output:
                    rec["output"] = _truncate_tail(rec["output"] + clean_out if rec["output"] else clean_out, MAX_OUTPUT_CHARS)
                rec["status"] = clean_status
                rec["updated_at"] = now
                if clean_pid is not None:
                    rec["pid"] = clean_pid
                if model:
                    rec["model"] = str(model)[:120]
                if route:
                    rec["route"] = str(route)[:40]
                if conversation_id:
                    rec["conversation_id"] = str(conversation_id)[:128]
                if chat_title:
                    rec["chat_title"] = str(chat_title)[:120]
                if clean_diff is not None:
                    rec["file_diff"] = clean_diff
                if clean_tags:
                    rec["tags"] = clean_tags
                if stoppable is not None:
                    rec["stoppable"] = bool(stoppable)
                rec["hidden"] = False
                if clean_status in _TERMINAL_STATES and rec["finished_at"] is None:
                    rec["finished_at"] = now

            if callable(stop_fn):
                self._stop_fns[tid] = stop_fn
                rec["stoppable"] = True

            snap = self._serialize_locked(rec)
            self._emit_locked("task.upsert", {"task": snap})
            return snap

    def append_output(
        self,
        task_id: str,
        chunk: str = "",
        *,
        stream: str = "stdout",
        status: str | None = None,
        title: str | None = None,
        command: str | None = None,
        file_diff: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        tid = _clean_task_id(task_id)
        text = str(chunk or "")
        clean_diff = _sanitize_file_diff(file_diff)
        with self._cond:
            rec = self._tasks.get(tid)
            if rec is None:
                return None
            now = time.time()
            if text:
                rec["output"] = _truncate_tail(rec["output"] + text, MAX_OUTPUT_CHARS)
            if title:
                rec["title"] = str(title).strip()[:160]
            if command:
                rec["command"] = str(command)[:MAX_COMMAND_CHARS]
            if status:
                st = _clean_status(status, default=rec["status"])
                rec["status"] = st
                if st in _TERMINAL_STATES and rec["finished_at"] is None:
                    rec["finished_at"] = now
            if clean_diff is not None:
                rec["file_diff"] = clean_diff
            rec["updated_at"] = now
            rec["hidden"] = False

            # Push lightweight delta when only text arrived, else full upsert
            if text and not command and clean_diff is None and (not status or status == rec["status"]):
                self._emit_locked("task.chunk", {
                    "id": tid,
                    "chunk": text[:16384],
                    "stream": str(stream or "stdout")[:16],
                    "status": rec["status"],
                    "title": rec["title"],
                    "updated_at": round(now, 3),
                    "duration_s": round(max(0.0, now - float(rec["started_at"])), 2),
                })
            else:
                self._emit_locked("task.upsert", {"task": self._serialize_locked(rec)})
            return self._serialize_locked(rec)

    def append_reasoning(self, task_id: str, chunk: str = "") -> bool:
        """Add raw model reasoning to a task. It is kept in memory only, up to MAX_REASONING_CHARS.

        The event is `task.reasoning`, not `task.chunk`: a sidebar that does not know the event skips it
        and never mixes reasoning into the answer text.
        """
        tid = _clean_task_id(task_id)
        text = str(chunk or "")
        if not text:
            return False
        with self._cond:
            rec = self._tasks.get(tid)
            if rec is None:
                return False
            now = time.time()
            rec["reasoning"] = _truncate_tail((rec.get("reasoning") or "") + text, MAX_REASONING_CHARS)
            rec["updated_at"] = now
            # One event per 16 KB slice: a listener that appends chunks never misses a part.
            for start in range(0, len(text), 16384):
                self._emit_locked("task.reasoning", {
                    "id": tid,
                    "chunk": text[start:start + 16384],
                    "updated_at": round(now, 3),
                })
            return True

    def set_steps(self, task_id: str, rows: Any) -> bool:
        """Replace the tool steps of a reply. The sidebar shows them live (event `task.steps`)."""
        tid = _clean_task_id(task_id)
        steps = _sanitize_steps(rows)
        with self._cond:
            rec = self._tasks.get(tid)
            if rec is None:
                return False
            now = time.time()
            rec["steps"] = steps
            rec["updated_at"] = now
            self._emit_locked("task.steps", {"id": tid, "steps": steps, "updated_at": round(now, 3)})
            return True

    def finish_task(
        self,
        task_id: str,
        *,
        status: str = "done",
        exit_code: int | None = None,
        output_append: str = "",
        error: str = "",
        file_diff: dict[str, Any] | None = None,
        title: str | None = None,
        why: dict[str, Any] | None = None,
        next_time: dict[str, Any] | None = None,
        responder: str = "",
    ) -> dict[str, Any] | None:
        tid = _clean_task_id(task_id)
        final_status = _clean_status(status, default="done")
        if final_status not in _TERMINAL_STATES:
            final_status = "done"
        clean_diff = _sanitize_file_diff(file_diff)
        with self._cond:
            rec = self._tasks.get(tid)
            if rec is None:
                return None
            now = time.time()
            extra = str(output_append or "")
            if error:
                extra = (extra + ("\n" if extra and not extra.endswith("\n") else "") + f"[error] {error}")
            if extra:
                rec["output"] = _truncate_tail(rec["output"] + extra, MAX_OUTPUT_CHARS)
            if title:
                rec["title"] = str(title).strip()[:160]
            if exit_code is not None:
                try:
                    rec["exit_code"] = int(exit_code)
                except (TypeError, ValueError):
                    pass
            if clean_diff is not None:
                rec["file_diff"] = clean_diff
            if responder:
                rec["responder"] = str(responder).strip()[:160]
            clean_why, clean_next = _sanitize_why(why), _sanitize_next_time(next_time)
            if clean_why is not None:
                rec["why"] = clean_why
            if clean_next is not None:
                rec["next_time"] = clean_next
            rec["status"] = final_status
            rec["updated_at"] = now
            rec["finished_at"] = now
            self._stop_fns.pop(tid, None)
            snap = self._serialize_locked(rec)
            self._emit_locked("task.done", {"task": snap})
            return snap

    def ingest(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle POST /api/live/ingest payloads from external scripts/runners."""
        if not isinstance(payload, dict):
            raise ValueError("Payload must be a JSON object")
        action = str(payload.get("action") or "upsert").strip().lower()
        tid = _clean_task_id(payload.get("id") or payload.get("task_id"))
        if action in ("start", "upsert", "register"):
            return self.start_task(
                tid,
                kind=str(payload.get("kind") or "external"),
                title=str(payload.get("title") or ""),
                command=str(payload.get("command") or ""),
                output=str(payload.get("output") or payload.get("chunk") or ""),
                status=str(payload.get("status") or "running"),
                pid=payload.get("pid"),
                model=str(payload.get("model") or ""),
                route=str(payload.get("route") or "external"),
                conversation_id=str(payload.get("conversation_id") or ""),
                chat_title=str(payload.get("chat_title") or ""),
                file_diff=payload.get("file_diff"),
                tags=payload.get("tags") if isinstance(payload.get("tags"), list) else None,
                stoppable=payload.get("stoppable") if isinstance(payload.get("stoppable"), bool) else True,
            )
        if action in ("chunk", "append", "log", "output", "heartbeat"):
            res = self.append_output(
                tid,
                chunk=str(payload.get("chunk") or payload.get("output") or ""),
                stream=str(payload.get("stream") or "stdout"),
                status=payload.get("status"),
                title=payload.get("title"),
                command=payload.get("command"),
                file_diff=payload.get("file_diff"),
            )
            if res is None:
                # Auto-register if wrapper missed initial start or server restarted
                return self.start_task(
                    tid,
                    kind=str(payload.get("kind") or "external"),
                    title=str(payload.get("title") or f"External task {tid[:8]}"),
                    command=str(payload.get("command") or ""),
                    output=str(payload.get("chunk") or payload.get("output") or ""),
                    status=str(payload.get("status") or "running"),
                    pid=payload.get("pid"),
                    route=str(payload.get("route") or "external"),
                    conversation_id=str(payload.get("conversation_id") or ""),
                    file_diff=payload.get("file_diff"),
                    stoppable=True,
                )
            return res
        if action in ("finish", "done", "complete", "error", "stop", "stopped"):
            inferred_status = payload.get("status")
            if not inferred_status:
                if action in ("stop", "stopped"):
                    inferred_status = "stopped"
                elif action == "error":
                    inferred_status = "error"
                else:
                    ec = payload.get("exit_code")
                    inferred_status = "error" if isinstance(ec, int) and ec != 0 else "done"
            res = self.finish_task(
                tid,
                status=str(inferred_status),
                exit_code=payload.get("exit_code"),
                output_append=str(payload.get("chunk") or payload.get("output") or ""),
                error=str(payload.get("error") or ""),
                file_diff=payload.get("file_diff"),
                title=payload.get("title"),
            )
            if res is None:
                return self.start_task(
                    tid,
                    kind=str(payload.get("kind") or "external"),
                    title=str(payload.get("title") or f"External task {tid[:8]}"),
                    command=str(payload.get("command") or ""),
                    output=str(payload.get("output") or payload.get("chunk") or ""),
                    status=str(inferred_status),
                    pid=payload.get("pid"),
                    route=str(payload.get("route") or "external"),
                    conversation_id=str(payload.get("conversation_id") or ""),
                    file_diff=payload.get("file_diff"),
                    stoppable=False,
                )
            return res
        raise ValueError(f"Unsupported ingest action: {action}")

    def stop_task(self, task_id: str) -> dict[str, Any] | None:
        tid = _clean_task_id(task_id)
        cb: Callable[[], Any] | None = None
        with self._cond:
            rec = self._tasks.get(tid)
            if rec is None:
                return None
            rec["stop_requested"] = True
            rec["updated_at"] = time.time()
            cb = self._stop_fns.get(tid)
            if cb is None and rec["status"] in _RUNNING_STATES:
                # For external tasks, keep running until wrapper exits OR mark stopped if requested
                rec["status"] = "stopped"
                rec["finished_at"] = rec["updated_at"]
            snap = self._serialize_locked(rec)
            self._emit_locked("task.upsert", {"task": snap})
        if callable(cb):
            try:
                cb()
            except Exception:
                pass
        return snap

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        tid = _clean_task_id(task_id)
        with self._cond:
            rec = self._tasks.get(tid)
            return self._serialize_locked(rec) if rec else None

    def clear_finished(self) -> int:
        cleared = 0
        with self._cond:
            wiped: set[str] = set()
            for rec in self._tasks.values():
                if rec.get("status") in _TERMINAL_STATES:
                    if rec.get("reasoning"):
                        rec["reasoning"] = ""  # cleared tasks keep no raw reasoning
                        wiped.add(rec["id"])
                    if not rec.get("hidden"):
                        rec["hidden"] = True
                        cleared += 1
            if wiped:
                # The replay log of /api/live/stream must not give the cleared text back.
                kept = []
                for ev in self._events:
                    data = ev.get("data") or {}
                    if ev.get("type") == "task.reasoning" and data.get("id") in wiped:
                        continue
                    task = data.get("task")
                    if isinstance(task, dict) and task.get("id") in wiped and task.get("reasoning"):
                        ev = {**ev, "data": {**data, "task": {**task, "reasoning": ""}}}
                    kept.append(ev)
                self._events = collections.deque(kept, maxlen=self._events.maxlen)
            self._emit_locked("tasks.cleared", {"cleared": cleared})
        return cleared

    def snapshot(
        self,
        *,
        conversation_id: str = "",
        include_hidden: bool = False,
        limit: int = 80,
        docs_root: str | pathlib.Path | None = None,
    ) -> dict[str, Any]:
        cid = str(conversation_id or "").strip()
        lim = max(1, min(200, int(limit or 80)))
        with self._cond:
            running: list[dict[str, Any]] = []
            finished: list[dict[str, Any]] = []
            for tid in reversed(list(self._order)):
                rec = self._tasks.get(tid)
                if rec is None:
                    continue
                if cid and rec.get("conversation_id") and rec.get("conversation_id") != cid:
                    continue
                if rec.get("status") in _RUNNING_STATES:
                    running.append(self._serialize_locked(rec))
                else:
                    if not include_hidden and rec.get("hidden"):
                        continue
                    finished.append(self._serialize_locked(rec))
            running = running[:lim]
            finished = finished[:lim]
            seq = self._seq
        return {
            "ok": True,
            "seq": seq,
            "running": running,
            "finished": finished,
            "counts": {"running": len(running), "finished": len(finished), "total": len(running) + len(finished)},
            "docs": list_live_docs(docs_root) if docs_root else [],
            "timestamp": round(time.time(), 3),
        }

    def check_doc_changes(self, root_dir: str | pathlib.Path | None, watched_paths: list[str] | None = None) -> list[dict[str, Any]]:
        """Detect mtime changes on watched docs and emit doc.changed events."""
        if not root_dir:
            return []
        paths = list(watched_paths or DEFAULT_PROGRESS_CANDIDATES)
        changed: list[dict[str, Any]] = []
        for rel_p in paths:
            try:
                full = safe_doc_path(root_dir, rel_p)
                if not full.is_file():
                    continue
                mtime = round(full.stat().st_mtime, 3)
            except (ValueError, OSError):
                continue
            key = f"{pathlib.Path(root_dir).resolve()}::{rel_p}"
            with self._cond:
                prev = self._doc_mtimes.get(key)
                self._doc_mtimes[key] = mtime
                if prev is not None and mtime != prev:
                    ev = self._emit_locked("doc.changed", {"path": rel_p.replace("\\", "/"), "mtime": mtime})
                    changed.append(ev)
        return changed

    def subscribe(
        self,
        *,
        after: int = 0,
        heartbeat_seconds: float = 12.0,
        max_duration_seconds: float | None = None,
        docs_root_fn: Callable[[], str | pathlib.Path | None] | None = None,
        watched_docs: list[str] | None = None,
    ):
        """Generator yielding live SSE events after cursor `after`."""
        cursor = max(0, int(after or 0))
        started = time.time()
        last_hb = started
        last_doc_check = 0.0
        poll_slice = min(1.5, max(0.2, float(heartbeat_seconds)))

        # Seed initial doc mtimes so first poll doesn't false-fire
        if callable(docs_root_fn):
            try:
                self.check_doc_changes(docs_root_fn(), watched_docs)
            except Exception:
                pass

        while True:
            now = time.time()
            if max_duration_seconds is not None and (now - started) >= max_duration_seconds:
                break
            if callable(docs_root_fn) and (now - last_doc_check) >= 1.5:
                last_doc_check = now
                try:
                    self.check_doc_changes(docs_root_fn(), watched_docs)
                except Exception:
                    pass

            batch: list[dict[str, Any]] = []
            with self._cond:
                for ev in self._events:
                    if ev["seq"] > cursor:
                        batch.append(ev)
                if batch:
                    cursor = batch[-1]["seq"]
                else:
                    wait_s = poll_slice
                    if max_duration_seconds is not None:
                        rem = max_duration_seconds - (time.time() - started)
                        if rem <= 0:
                            break
                        wait_s = min(wait_s, max(0.05, rem))
                    self._cond.wait(timeout=wait_s)
                    for ev in self._events:
                        if ev["seq"] > cursor:
                            batch.append(ev)
                    if batch:
                        cursor = batch[-1]["seq"]

            if batch:
                last_hb = time.time()
                for ev in batch:
                    yield ev
            elif (time.time() - last_hb) >= heartbeat_seconds:
                last_hb = time.time()
                yield {"seq": cursor, "type": "ping", "ts": round(last_hb, 3), "data": {}}


HUB = LiveHub()
