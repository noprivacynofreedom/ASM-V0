"""Facts about one reply for the Live sidebar tabs "Thinking", "Why" and "Next time".

Pure functions, no I/O.
- "Why" and "Next time" come from the summary block the model writes at the end of a larger answer
  (prompts/default-prompt.md, "Output wrappers") and from what the tool loop recorded for that reply.
- "Thinking" is the raw reasoning stream. This module only pulls it out of the stream. The caller sends
  it to live_hub.append_reasoning, where it stays in memory. It is never written to a chat and never
  put into a request to a model.
"""
from __future__ import annotations

import json
import re
from typing import Any

MAX_FIELD_CHARS = 1200
MAX_FAILURES = 12
MAX_FAILURE_CHARS = 300
MAX_ANSWER_TAIL = 64 * 1024
_MAX_PARTIAL_LINE = 1024 * 1024
_MAX_JSON_BODY = 32 * 1024 * 1024

_OPEN_RE = re.compile(r"\[\[\s*ATLAS_REASONING_SUMMARY\s*\]?\]", re.I)
_CLOSE_RE = re.compile(r"\[\[\s*/\s*ATLAS_REASONING_SUMMARY\s*\]?\]", re.I)
_LABEL_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:\*{1,2}|`)?\s*"
    r"(goal|approach|decisions?|checks?\s*/\s*evidence|checks?|evidence)"
    r"\s*(?:\*{1,2}|`)?\s*:\s*(?:\*{1,2}|`)?\s*(.*)$",
    re.I,
)
_PLACEHOLDERS = frozenset({"", "...", "…", "n/a", "none", "-"})
_FAILED_STATES = frozenset({"FAILED", "ERROR", "TIMEOUT"})


def _field_key(label: str) -> str:
    low = label.lower()
    if low.startswith("goal"):
        return "goal"
    if low.startswith("approach"):
        return "approach"
    if low.startswith("decision"):
        return "decisions"
    return "checks"


def _parse_body(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current = None
    for raw in body.splitlines():
        line = raw.strip().strip("`").strip()
        if not line:
            continue
        match = _LABEL_RE.match(line)
        if match:
            current = _field_key(match.group(1))
            value = match.group(2).strip().strip("*`").strip()
            fields[current] = (fields.get(current, "") + ("\n" if fields.get(current) else "") + value).strip()
        elif current:
            fields[current] = (fields[current] + "\n" + line).strip()
    return {
        key: value[:MAX_FIELD_CHARS]
        for key, value in fields.items()
        if value.strip().lower() not in _PLACEHOLDERS
    }


def parse_summary_block(text: Any) -> dict[str, str] | None:
    """Return {goal, approach, decisions, checks} from the last summary block that holds any field.

    A block with no closing tag is read to the end of the text. No block, or a block with no field: None.
    """
    src = str(text or "")
    for opened in reversed(list(_OPEN_RE.finditer(src))):
        closed = _CLOSE_RE.search(src, opened.end())
        fields = _parse_body(src[opened.end(): closed.start() if closed else len(src)])
        if fields:
            return fields
    return None


def visible_answer(text: Any) -> str:
    """The answer with every summary block taken out."""
    src = str(text or "")
    out, pos = [], 0
    for opened in _OPEN_RE.finditer(src):
        if opened.start() < pos:
            continue
        out.append(src[pos:opened.start()])
        closed = _CLOSE_RE.search(src, opened.end())
        pos = closed.end() if closed else len(src)
    out.append(src[pos:])
    return "".join(out).strip()


def _one_line(value: Any, limit: int = MAX_FAILURE_CHARS) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def tool_failures(events: Any) -> list[str]:
    """One plain line per tool step of this reply that failed, was denied, or was a suppressed repeat."""
    out: list[str] = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        status = str(ev.get("status") or "").upper()
        tool = "/".join(str(ev.get(k)) for k in ("server", "tool") if ev.get(k)) or "tool"
        if ev.get("duplicate_suppressed"):
            line = f"Repeated the same call to {tool}. Atlas stopped the repeat."
        elif status == "DENIED":
            line = f"{tool} was not approved, so it did not run."
        elif status in _FAILED_STATES:
            line = f"{tool} failed: {ev.get('error') or 'no error text'}"
        else:
            continue
        line = _one_line(line)
        if line not in out:
            out.append(line)
    return out[:MAX_FAILURES]


def build(answer_text: Any, *, events: Any = None, stopped: bool = False, error: Any = "",
          finish_reason: Any = "", answer_known: bool = True) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    """Return (why, next_time) for a finished reply. Each one is None when there is nothing to show.

    With answer_known False the answer text could not be read (e.g. a JSON body over the cap), so
    answer-derived facts are skipped. Facts that do not depend on the answer -- an explicit stop, a
    reported error, a length cut -- are still reported.
    """
    block = (parse_summary_block(answer_text) if answer_known else None) or {}
    why = {key: block[key] for key in ("goal", "approach", "decisions") if block.get(key)} or None

    failures = tool_failures(events)
    if stopped:
        failures.append("The reply was stopped before it ended.")
    elif error:
        failures.append(_one_line(f"The reply ended with an error: {error}"))
    elif answer_known and not visible_answer(answer_text):
        failures.append("The model gave no answer text.")
    if str(finish_reason or "").lower() == "length":
        failures.append("The answer was cut at the token limit.")

    next_time: dict[str, Any] = {}
    if block.get("checks"):
        next_time["checks"] = block["checks"]
    if failures:
        next_time["failures"] = failures[:MAX_FAILURES]
    return why, (next_time or None)


def reasoning_piece(delta: Any) -> str:
    """Reasoning text of one streamed delta. Servers name the field `reasoning_content` or `reasoning`."""
    if not isinstance(delta, dict):
        return ""
    for key in ("reasoning_content", "reasoning"):
        if isinstance(delta.get(key), str) and delta[key]:
            return delta[key]
    return ""


class SseDeltaReader:
    """Pull answer and reasoning deltas out of raw SSE bytes as they pass through the chat proxy.

    A network chunk can end in the middle of a line. The partial line is kept for the next chunk.
    """

    def __init__(self) -> None:
        self._rest = b""
        self._body_parts: list[bytes] = []  # raw body chunks, joined once in finish() (a plain JSON completion)
        self._body_len = 0                  # bytes held in _body_parts, for the size cap
        self._saw_sse = False
        self.answer_tail = ""
        self.finish_reason = ""
        self.error = ""       # an error the server reported inside the stream or the JSON body
        self.unread = False   # True: a JSON body was too large to keep, so the answer is not known

    def _note_error(self, obj: Any) -> None:
        err = obj.get("error") or obj.get("atlas_error") if isinstance(obj, dict) else None
        if err and not self.error:
            text = err.get("message") if isinstance(err, dict) else err
            self.error = " ".join(str(text or "error").split())[:MAX_FAILURE_CHARS]

    def finish(self) -> tuple[str, str, str]:
        """Return (answer, finish_reason, error) once the body has ended.

        A request with `stream: false` gets one JSON completion, not SSE. It is read here.
        """
        body = b"".join(self._body_parts)
        if not self._saw_sse and body.strip():
            try:
                obj = json.loads(body)
            except (ValueError, UnicodeDecodeError):
                obj = None
            if isinstance(obj, dict):
                self._note_error(obj)
                choices = obj.get("choices")
                choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
                message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
                if isinstance(message.get("content"), str):
                    self.answer_tail = message["content"][-MAX_ANSWER_TAIL:]
                if choice.get("finish_reason"):
                    self.finish_reason = str(choice["finish_reason"])
        return self.answer_tail, self.finish_reason, self.error

    def feed(self, raw: bytes) -> tuple[str, str]:
        """Return (answer text, reasoning text) found in the complete lines of `raw`."""
        if not self._saw_sse and not self.unread:
            # A JSON completion is parsed whole in finish(). Chunks are collected here and joined once
            # there, so no feed copies the whole body. Over the cap the answer is unknown: say so
            # (unread), drop what was held, and never report it as empty.
            chunk = bytes(raw or b"")
            if self._body_len + len(chunk) > _MAX_JSON_BODY:
                self._body_parts, self._body_len, self.unread = [], 0, True
            elif chunk:
                self._body_parts.append(chunk)
                self._body_len += len(chunk)
        lines = (self._rest + bytes(raw or b"")).split(b"\n")
        self._rest = lines.pop()
        if len(self._rest) > _MAX_PARTIAL_LINE:
            self._rest = b""
        answer: list[str] = []
        reasoning: list[str] = []
        for line in lines:
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            if not self._saw_sse:
                self._saw_sse, self.unread = True, False
                self._body_parts, self._body_len = [], 0
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except (ValueError, UnicodeDecodeError):
                continue
            self._note_error(obj)
            choices = obj.get("choices") if isinstance(obj, dict) else None
            choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
            if choice.get("finish_reason"):
                self.finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            if isinstance(delta.get("content"), str) and delta["content"]:
                answer.append(delta["content"])
            piece = reasoning_piece(delta)
            if piece:
                reasoning.append(piece)
        text = "".join(answer)
        if text:
            self.answer_tail = (self.answer_tail + text)[-MAX_ANSWER_TAIL:]
        return text, "".join(reasoning)
