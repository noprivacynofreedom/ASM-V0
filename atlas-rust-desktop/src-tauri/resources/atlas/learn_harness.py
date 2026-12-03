"""Learning harness: every model and the harness itself learn from verified reasoning, then the raw trace is purged.

Flow of one chat turn
  begin()     open a trace. It lives in RAM only and is never written to disk.
  thinking()  raw reasoning text from the model's reasoning channel, shown on the live stream as it arrives.
  finish()    1. measured outcomes are stored at once (model success/latency, tool success/error): harness learning.
              2. the trace goes to a background worker, so the chat reply is never delayed.
  worker      distill  - one model call turns the trace into at most 5 candidate facts / rules / heuristics
              verify   - learn_gate.verify() on each candidate (fail-closed)
              commit   - verified items go to learn_store (SQLite + FTS5)
              purge    - the raw trace is deleted from RAM and its text is removed from the live-stream buffer.
                         Only a SHA-256 and a byte count stay, in the ledger.
  context_for() gives any model (local or cloud, they share one prompt path) the verified items that match
              the new user message, plus the tools the harness measured as failing.
  rank_models() orders model candidates by measured success, for routing and fallback.

Live stream: every step is one JSON object (NDJSON): {"seq", "ts", "type", "trace", ...}. Types:
  trace.open  thinking.delta  trace.sealed  outcome  distill.start  distill.candidates  verify.check
  commit  reject  purge  inject  error
"""
from __future__ import annotations

import collections
import json
import queue
import re
import threading
import time

import learn_gate
from learn_store import LearnStore, sha256

MAX_REASONING_CHARS = 200_000
MAX_CANDIDATES = 5
TRACE_TTL_SECONDS = 1800
TOOL_OK = ("VERIFIED", "EXECUTED_UNVERIFIED")

DISTILL_PROMPT = """You extract durable knowledge from one finished chat turn. Output JSON only.

Rules:
- Keep only knowledge that will be useful in later, different conversations: facts about this system, rules that
  prevented or fixed an error, heuristics that worked. Skip chit-chat, opinions, plans and anything one-off.
- Every item needs evidence. Either copy a quote character for character from TOOL RESULTS below (20-600 chars),
  or give a pure arithmetic/comparison expression that evaluates to True. Reasoning text is not evidence.
- Every number, path, name and quoted string in a statement must also be in its evidence or in the user message.
- No hedged wording. If you are not certain, leave the item out. An empty list is a good answer.
- At most {max_items} items. Each statement: one sentence, 12-280 characters.

Output exactly: {{"candidates": [{{"kind": "fact|rule|heuristic", "statement": "...", "tags": ["..."],
"evidence": {{"type": "tool_quote", "quote": "..."}} }}]}}  (or evidence {{"type": "expr", "expr": "..."}})

USER MESSAGE:
{user}

TOOL RESULTS:
{tools}

MODEL REASONING (raw, unverified):
{reasoning}

MODEL ANSWER:
{answer}
"""


def tool_outputs_from_events(events):
    """Turn mcp_chat tool events into [{"tool", "ok", "text", "error"}]."""
    out = []
    for ev in events or []:
        if not isinstance(ev, dict) or not ev.get("tool"):
            continue
        result = ev.get("result")
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str) if result is not None else ""
        out.append({"tool": str(ev["tool"])[:120], "ok": str(ev.get("status") or "").upper() in TOOL_OK,
                    "text": text, "error": str(ev.get("error") or "")[:200]})
    return out


def parse_candidates(text):
    """Read the distiller's JSON. Anything that is not the expected object gives an empty list."""
    raw = str(text or "")
    raw = re.sub(r"<think>[\s\S]*?</think>", "", raw)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(raw[start:end + 1])
    except ValueError:
        return []
    items = data.get("candidates") if isinstance(data, dict) else None
    return [c for c in items if isinstance(c, dict)][:MAX_CANDIDATES] if isinstance(items, list) else []


class EventBus:
    """In-memory ring of live events with blocking subscribers. Nothing here is written to disk."""

    def __init__(self, size=2000):
        self._events = collections.deque(maxlen=size)
        self._cond = threading.Condition()
        self._seq = 0

    def publish(self, type_, trace="", **data):
        with self._cond:
            self._seq += 1
            ev = {"seq": self._seq, "ts": round(time.time(), 3), "type": type_, "trace": trace, **data}
            self._events.append(ev)
            self._cond.notify_all()
        return ev

    def scrub(self, trace):
        """Remove the raw reasoning text of one trace from the buffer (part of the purge). Returns chars removed."""
        removed = 0
        with self._cond:
            for ev in self._events:
                if ev.get("trace") == trace and ev.get("type") == "thinking.delta" and ev.get("text"):
                    removed += len(ev["text"])
                    ev["text"], ev["purged"] = "", True
        return removed

    def snapshot(self, since=0):
        with self._cond:
            return [dict(ev) for ev in self._events if ev["seq"] > since]

    def subscribe(self, since=0, keepalive=15.0, stop=None):
        """Yield events after `since` forever; yields None when `keepalive` seconds pass with no event."""
        last = since
        while not (stop is not None and stop.is_set()):
            with self._cond:
                batch = [dict(ev) for ev in self._events if ev["seq"] > last]
                if not batch:
                    self._cond.wait(timeout=keepalive)
                    batch = [dict(ev) for ev in self._events if ev["seq"] > last]
            if not batch:
                yield None
                continue
            for ev in batch:
                last = ev["seq"]
                yield ev


def ndjson(ev):
    return json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n"


class LearningHarness:
    def __init__(self, store, distill_fn=None, verifiers_fn=None, policy="strict", bus=None, start_worker=True):
        """distill_fn(model, prompt) -> text. verifiers_fn(author_model) -> [(name, callable(prompt) -> text)]."""
        self.store = store
        self.bus = bus or EventBus()
        self.distill_fn = distill_fn
        self.verifiers_fn = verifiers_fn
        self.policy = policy
        self._traces = {}
        self._lock = threading.Lock()
        self._queue = queue.Queue(maxsize=8)
        if start_worker:
            threading.Thread(target=self._worker, name="learn-worker", daemon=True).start()

    # ---- capture ----
    def begin(self, trace, model, user_text="", category="chat"):
        trace = str(trace)[:80]
        now = time.time()
        with self._lock:
            stale = [tid for tid, t in self._traces.items() if now - t["t0"] > TRACE_TTL_SECONDS]
            self._traces[trace] = {"model": str(model or ""), "user": str(user_text or ""), "category": str(category or "chat"),
                                   "reasoning": [], "chars": 0, "t0": now}
        for tid in stale:
            self._purge(tid, self._pop(tid), 0, 0, 0, "expired")
        self.bus.publish("trace.open", trace, model=str(model or ""), category=str(category or "chat"))
        return trace

    def thinking(self, trace, piece):
        if not isinstance(piece, str) or not piece:
            return
        with self._lock:
            t = self._traces.get(trace)
            if t is None or t["chars"] >= MAX_REASONING_CHARS:
                return
            t["reasoning"].append(piece)
            t["chars"] += len(piece)
        self.bus.publish("thinking.delta", trace, text=piece)

    def finish(self, trace, answer="", tool_events=None, ok=True, latency_ms=0.0):
        """Close a trace: store measured outcomes now, queue the trace for distillation."""
        t = self._pop(trace)
        if t is None:
            return
        tools = tool_outputs_from_events(tool_events)
        try:
            self.store.record_model(t["category"], t["model"], ok, latency_ms)
            for tool in tools:
                self.store.record_tool(tool["tool"], tool["ok"], tool["error"])
        except Exception as exc:  # noqa: BLE001 - learning must never break a chat
            self.bus.publish("error", trace, where="outcome", error=f"{type(exc).__name__}: {exc}"[:200])
        self.bus.publish("outcome", trace, model=t["model"], category=t["category"], ok=bool(ok),
                         latency_ms=round(float(latency_ms or 0), 1),
                         tools=[{"tool": x["tool"], "ok": x["ok"]} for x in tools])
        t["answer"], t["tools"] = str(answer or ""), tools
        self.bus.publish("trace.sealed", trace, reasoning_chars=t["chars"], tools=len(tools))
        skip = ("turn failed" if not ok else "no distiller model" if self.distill_fn is None
                else "" if (t["chars"] or any(x["ok"] for x in tools)) else "nothing to learn")
        if skip:
            return self._purge(trace, t, 0, 0, 0, skip)
        try:
            self._queue.put_nowait((trace, t))
        except queue.Full:
            self._purge(trace, t, 0, 0, 0, "queue full")

    def abort(self, trace, reason="aborted"):
        t = self._pop(trace)
        if t is not None:
            self._purge(trace, t, 0, 0, 0, reason)

    def _pop(self, trace):
        with self._lock:
            return self._traces.pop(trace, None)

    # ---- learn, then purge ----
    def _worker(self):
        while True:
            trace, t = self._queue.get()
            self.process(trace, t)

    def process(self, trace, t):
        """Distill -> verify -> commit -> purge for one sealed trace. The purge always runs."""
        candidates, committed, rejected, reason = [], 0, 0, "learned"
        try:
            reasoning = "".join(t["reasoning"])
            tools_text = "\n\n".join(f"[{i}] {x['tool']} ({'ok' if x['ok'] else 'FAILED'}):\n{x['text'][:4000]}"
                                     for i, x in enumerate(t["tools"]))[:14000] or "(no tool was used)"
            prompt = DISTILL_PROMPT.format(max_items=MAX_CANDIDATES, user=t["user"][:3000], tools=tools_text,
                                           reasoning=reasoning[-8000:] or "(none)", answer=t["answer"][:4000])
            self.bus.publish("distill.start", trace, model=t["model"])
            candidates = parse_candidates(self.distill_fn(t["model"], prompt))
            self.bus.publish("distill.candidates", trace, count=len(candidates),
                             candidates=[{"kind": str(c.get("kind"))[:20], "statement": str(c.get("statement"))[:280]} for c in candidates])
            verifiers = list(self.verifiers_fn(t["model"]) or []) if callable(self.verifiers_fn) and candidates else []
            for index, cand in enumerate(candidates):
                verdict = learn_gate.verify(
                    cand, user_text=t["user"], tool_outputs=t["tools"], verifiers=verifiers, policy=self.policy,
                    on_check=lambda name, ok, detail, i=index: self.bus.publish(
                        "verify.check", trace, candidate=i, check=name, ok=ok, detail=detail))
                if not verdict["ok"]:
                    rejected += 1
                    self.bus.publish("reject", trace, candidate=index, failed_check=verdict["reason"],
                                     statement=str(cand.get("statement"))[:280] if isinstance(cand, dict) else "")
                    continue
                item_id, created = self.store.commit(verdict["kind"], verdict["statement"], verdict["tags"],
                                                     verdict["verified_by"], verdict["evidence_sha256"], t["model"])
                committed += 1
                self.bus.publish("commit", trace, candidate=index, id=item_id, new=created, kind=verdict["kind"],
                                 statement=verdict["statement"], verified_by=verdict["verified_by"])
        except Exception as exc:  # noqa: BLE001
            reason = f"error: {type(exc).__name__}"
            self.bus.publish("error", trace, where="learn", error=f"{type(exc).__name__}: {exc}"[:200])
        finally:
            self._purge(trace, t, len(candidates), committed, rejected, reason)

    def _purge(self, trace, t, candidates, committed, rejected, reason):
        """Hard-delete the raw trace: drop it from RAM, blank its text in the stream buffer, log hash + size only."""
        if t is None:
            return
        raw = "".join(t.get("reasoning") or []) + str(t.get("answer") or "") + "".join(x["text"] for x in t.get("tools") or [])
        digest, size = sha256(raw), len(raw.encode("utf-8", "replace"))
        del raw
        model = str(t.get("model") or "")
        t.clear()
        scrubbed = self.bus.scrub(trace)
        try:
            self.store.log_purge(digest, size, model, candidates, committed, rejected, reason)
        except Exception as exc:  # noqa: BLE001
            self.bus.publish("error", trace, where="ledger", error=f"{type(exc).__name__}: {exc}"[:200])
        self.bus.publish("purge", trace, trace_sha256=digest, bytes=size, stream_chars_scrubbed=scrubbed,
                         candidates=candidates, committed=committed, rejected=rejected, reason=reason)

    # ---- use what was learned ----
    def context_for(self, user_text, model="", k=5, max_chars=1400):
        """Text block of verified knowledge for the next model call ('' when nothing matches)."""
        try:
            items = self.store.search(user_text, k=k)
            broken = self.store.failing_tools()
        except Exception as exc:  # noqa: BLE001
            self.bus.publish("error", "", where="inject", error=f"{type(exc).__name__}: {exc}"[:200])
            return ""
        if not items and not broken:
            return ""
        lines = []
        if items:
            lines.append("[Verified notes learned from earlier work on this system. Each was checked against real tool output. "
                         "Use a note only if it applies to this request.]")
            lines += [f"- ({it['kind']}) {it['statement']}" for it in items]
        if broken:
            lines.append("[Tool status measured by the harness]")
            lines += [f"- {b['tool']} failed its last {b['fail_streak']} calls: {b['last_error'] or 'no error text'}" for b in broken]
        block = "\n".join(lines)[:max_chars]
        self.bus.publish("inject", "", model=str(model or ""), knowledge_ids=[it["id"] for it in items],
                         failing_tools=[b["tool"] for b in broken], chars=len(block))
        return block

    def rank_models(self, category, candidates):
        try:
            return self.store.rank_models(category, candidates)
        except Exception:  # noqa: BLE001
            return list(candidates)

    def status(self):
        with self._lock:
            open_traces = len(self._traces)
        return {"open_traces": open_traces, "queued": self._queue.qsize(), "policy": self.policy,
                "distiller": self.distill_fn is not None, **self.store.stats()}


class SseTee:
    """Reads a raw OpenAI-style SSE byte stream that is being passed to the browser and copies the
    reasoning_content deltas into a trace (and collects the answer text). It never changes the bytes."""

    def __init__(self, harness, trace):
        self.harness, self.trace, self._buf, self.answer = harness, trace, b"", []

    def feed(self, chunk):
        self._buf += chunk
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:") or line[5:].strip() in (b"", b"[DONE]"):
                continue
            try:
                delta = (json.loads(line[5:].decode("utf-8", "replace")).get("choices") or [{}])[0].get("delta") or {}
            except (ValueError, AttributeError, IndexError):
                continue
            if isinstance(delta.get("reasoning_content"), str):
                self.harness.thinking(self.trace, delta["reasoning_content"])
            if isinstance(delta.get("content"), str):
                self.answer.append(delta["content"])


HARNESS = None  # set by configure(); None means learning is off


def configure(db_path, distill_fn=None, verifiers_fn=None, policy="strict"):
    global HARNESS
    HARNESS = LearningHarness(LearnStore(db_path), distill_fn=distill_fn, verifiers_fn=verifiers_fn, policy=policy)
    return HARNESS
