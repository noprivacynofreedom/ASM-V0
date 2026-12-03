"""Atlas Detachable Background Chat Registry & Parallel Lane Scheduler (stdlib only).

Decouples in-flight chat generation from HTTP client sockets so switching or closing a chat
tab NEVER cancels backend work unless explicitly stopped via stop(request_id).

Concurrency design (running 3+ models simultaneously without freezing a single-GPU PC):
  - 'local' lane: bounded concurrency (default 1 active GPU slot; configurable via
    ATLAS_LOCAL_MAX_CONCURRENT) so concurrent local chats queue gracefully instead of
    thrashing VRAM or starving the desktop.
  - 'cloud' lane: high parallel concurrency (default 6; configurable via
    ATLAS_CLOUD_MAX_CONCURRENT) so multiple Cloud/Runpod/Gemini/Anthropic chats run
    simultaneously alongside a Local GPU chat with zero mutual blocking.

Each job maintains an ordered, thread-safe event ring buffer (seq = 1..N) so any UI client
can detach and re-attach via subscribe(request_id, after=seq), replaying missed events and
continuing live SSE streaming without losing tokens or tool steps.
"""
from __future__ import annotations

import collections
import json
import os
import threading
import time
import uuid


class CancelToken:
    """Thread-safe cancellation signal compatible with mcp_chat / server.py stop tokens."""

    def __init__(self):
        self._ev = threading.Event()

    def set(self):
        self._ev.set()

    def is_set(self) -> bool:
        return self._ev.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._ev.wait(timeout)


def _swap_cloud_aliases():
    try:
        import cloud_llm
        return cloud_llm.swap_cloud_aliases()
    except Exception:
        return ("runpod",)


def classify_backend(model: str = "", route: str = "") -> str:
    """Return 'cloud' for remote/API models, else 'local' for on-device GPU models."""
    r = str(route or "").strip().lower()
    if r in ("cloud", "remote", "runpod", "api"):
        return "cloud"
    if r in ("local", "gpu", "llama-swap"):
        return "local"
    m = str(model or "").strip().lower()
    if m in [a.lower() for a in _swap_cloud_aliases()]:
        return "cloud"
    if m.startswith(("cloud:", "gemini/", "anthropic/", "openai/", "openrouter/", "runpod/", "vertex/")):
        return "cloud"
    return "local"


class ChatJob:
    """One detachable, per-conversation chat execution with an ordered event replay buffer."""

    def __init__(
        self,
        request_id: str,
        conversation_id: str,
        model: str = "",
        backend: str = "local",
        max_events: int = 2000,
    ):
        self.request_id = request_id
        self.conversation_id = conversation_id
        self.model = str(model or "")
        self.backend = "cloud" if backend == "cloud" else "local"
        self.cancel = CancelToken()
        self.created_at = time.time()
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.status = "queued"  # queued | running | done | stopped | error
        self.current_step = "Queued"
        self.error = ""
        self._cond = threading.Condition()
        self._seq = 0
        self._events: collections.deque[dict] = collections.deque(maxlen=max(50, int(max_events)))
        self._partial_chunks: list[str] = []
        self._steps: list[dict] = []
        self._final_text = ""

    def emit(self, event_type: str, data: dict | None = None) -> dict:
        """Append an ordered event to the replay buffer and wake all attached subscribers."""
        payload = dict(data or {})
        with self._cond:
            self._seq += 1
            ev = {
                "seq": self._seq,
                "type": str(event_type),
                "ts": round(time.time(), 3),
                "request_id": self.request_id,
                "conversation_id": self.conversation_id,
                "data": payload,
            }
            self._events.append(ev)
            if event_type == "token":
                chunk = str(payload.get("text") or payload.get("delta") or "")
                if chunk:
                    self._partial_chunks.append(chunk)
            elif event_type == "step":
                label = str(payload.get("title") or payload.get("tool") or payload.get("status") or "").strip()
                if label:
                    self.current_step = label[:140]
                self._steps.append(payload)
            elif event_type == "status":
                msg = str(payload.get("message") or "").strip()
                if msg:
                    self.current_step = msg[:140]
            elif event_type == "final":
                self._final_text = str(payload.get("text") or "".join(self._partial_chunks))
            elif event_type == "error":
                self.error = str(payload.get("error") or payload.get("message") or "Unknown error")
            self._cond.notify_all()
            return ev

    def mark_running(self):
        with self._cond:
            self.status = "running"
            self.started_at = time.time()
            self.current_step = "Generating"
            self._cond.notify_all()

    def mark_finished(self, status: str = "done", error: str = ""):
        with self._cond:
            self.status = status
            self.finished_at = time.time()
            if error:
                self.error = str(error)
            if status == "done":
                self.current_step = "Done"
            elif status == "stopped":
                self.current_step = "Stopped"
            elif status == "error":
                self.current_step = "Error"
            self._cond.notify_all()

    def is_terminal(self) -> bool:
        with self._cond:
            return self.status in ("done", "stopped", "error")

    def summary(self) -> dict:
        with self._cond:
            now = self.finished_at or time.time()
            base = self.started_at or self.created_at
            return {
                "request_id": self.request_id,
                "conversation_id": self.conversation_id,
                "model": self.model,
                "backend": self.backend,
                "status": self.status,
                "current_step": self.current_step,
                "error": self.error,
                "elapsed_seconds": round(max(0.0, now - base), 2),
                "event_count": self._seq,
                "partial_text": self._final_text or "".join(self._partial_chunks),
                "steps": list(self._steps),
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
            }

    def subscribe(self, after: int = 0, heartbeat_seconds: float = 15.0):
        """Generator yielding all events with seq > after, then live events until terminal.

        Safe to break/close at any time (client disconnect does NOT cancel the job).
        """
        cursor = max(0, int(after or 0))
        while True:
            batch = []
            terminal = False
            with self._cond:
                for ev in self._events:
                    if ev["seq"] > cursor:
                        batch.append(ev)
                if batch:
                    cursor = batch[-1]["seq"]
                else:
                    terminal = self.status in ("done", "stopped", "error")
                    if not terminal:
                        notified = self._cond.wait(timeout=heartbeat_seconds)
                        if not notified:
                            batch = [{"seq": cursor, "type": "ping", "ts": round(time.time(), 3),
                                      "request_id": self.request_id, "conversation_id": self.conversation_id, "data": {}}]
            for ev in batch:
                yield ev
            if terminal and not batch:
                break


def format_sse(ev: dict) -> bytes:
    """Encode a ChatJob event dict as a standard SSE frame."""
    seq = ev.get("seq", 0)
    ev_type = ev.get("type", "message")
    payload = json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
    return f"id: {seq}\nevent: {ev_type}\ndata: {payload}\n\n".encode("utf-8")


class ChatJobRegistry:
    """Manages concurrent detachable chat jobs across separate Local GPU and Cloud lanes."""

    def __init__(
        self,
        local_max_concurrent: int | None = None,
        cloud_max_concurrent: int | None = None,
        max_retained_jobs: int = 100,
    ):
        self.local_max = max(1, int(local_max_concurrent or os.environ.get("ATLAS_LOCAL_MAX_CONCURRENT") or 1))
        self.cloud_max = max(1, int(cloud_max_concurrent or os.environ.get("ATLAS_CLOUD_MAX_CONCURRENT") or 6))
        self.max_retained = max(10, int(max_retained_jobs))
        self._lanes = {
            "local": threading.Semaphore(self.local_max),
            "cloud": threading.Semaphore(self.cloud_max),
        }
        self._lock = threading.RLock()
        self._jobs: dict[str, ChatJob] = {}
        self._by_conv: dict[str, str] = {}  # conversation_id -> latest request_id
        self._order: collections.deque[str] = collections.deque()

    def start_job(
        self,
        worker_fn,
        conversation_id: str,
        model: str = "",
        backend: str = "",
        request_id: str | None = None,
    ) -> ChatJob:
        """Launch worker_fn(job) in a detached background thread on its lane (local or cloud)."""
        rid = str(request_id or "").strip() or uuid.uuid4().hex[:16]
        cid = str(conversation_id or "").strip() or rid
        lane = classify_backend(model=model, route=backend)
        job = ChatJob(request_id=rid, conversation_id=cid, model=model, backend=lane)

        with self._lock:
            self._jobs[rid] = job
            self._by_conv[cid] = rid
            self._order.append(rid)
            self._prune_locked()

        job.emit("status", {"status": "queued", "backend": lane, "model": job.model, "message": f"Queued ({lane})"})

        def _runner():
            sem = self._lanes[lane]
            acquired = False
            try:
                while not job.cancel.is_set():
                    if sem.acquire(timeout=0.1):
                        acquired = True
                        break
                if job.cancel.is_set():
                    job.emit("done", {"status": "stopped"})
                    job.mark_finished("stopped")
                    return
                job.mark_running()
                job.emit("status", {"status": "running", "backend": lane, "model": job.model, "message": f"Running ({lane})"})
                worker_fn(job)
                if job.cancel.is_set():
                    job.emit("done", {"status": "stopped"})
                    job.mark_finished("stopped")
                elif not job.is_terminal():
                    job.emit("done", {"status": "done"})
                    job.mark_finished("done")
            except Exception as exc:  # noqa: BLE001
                if job.cancel.is_set():
                    job.emit("done", {"status": "stopped"})
                    job.mark_finished("stopped")
                else:
                    job.emit("error", {"error": str(exc)})
                    job.emit("done", {"status": "error", "error": str(exc)})
                    job.mark_finished("error", error=str(exc))
            finally:
                if acquired:
                    sem.release()

        t = threading.Thread(target=_runner, name=f"atlas-chat-{lane}-{rid[:8]}", daemon=True)
        t.start()
        return job

    def _prune_locked(self):
        while len(self._order) > self.max_retained:
            oldest = self._order[0]
            j = self._jobs.get(oldest)
            if j is not None and not j.is_terminal():
                break
            self._order.popleft()
            self._jobs.pop(oldest, None)

    def get(self, request_id: str) -> ChatJob | None:
        with self._lock:
            return self._jobs.get(str(request_id or "").strip())

    def latest_for_conversation(self, conversation_id: str) -> ChatJob | None:
        with self._lock:
            rid = self._by_conv.get(str(conversation_id or "").strip())
            return self._jobs.get(rid) if rid else None

    def stop(self, request_id: str) -> bool:
        """Cancel ONLY the specified request_id. Sibling conversations stay untouched."""
        job = self.get(request_id)
        if job is None:
            return False
        job.cancel.set()
        return True

    def stop_all(self):
        with self._lock:
            jobs = list(self._jobs.values())
        for j in jobs:
            j.cancel.set()

    def list_active(self) -> list[dict]:
        with self._lock:
            jobs = [j for j in self._jobs.values() if not j.is_terminal()]
        return [j.summary() for j in jobs]

    def list_all(self, limit: int = 30) -> list[dict]:
        with self._lock:
            rids = list(self._order)[-max(1, int(limit)):]
            jobs = [self._jobs[r] for r in reversed(rids) if r in self._jobs]
        return [j.summary() for j in jobs]
