"""Stop a local model that loops on the same text, or switches to Chinese/Korean/Japanese unasked.

Why a stream guard and not a sampling penalty: llama-server runs with every anti-repeat sampler off, but
turning them on is not safe. Measured 2026-11-30 on the local coder model, repeat_penalty 1.1 turned a small
code edit into 900 lines of ``` and default DRY corrupted copied code. Closing the connection stops
llama-server at once, so a runaway reply costs a few hundred tokens instead of the whole token budget.
"""
from __future__ import annotations

import json
import os
import re

# Thinking tokens one model call may use before llama-server ends the thinking and makes the model act.
# Measured 2026-12-03: normal tool rounds think 100 to 700 tokens; stuck ones used all 8192 and never answered.
THINKING_BUDGET = 3072


def cap_thinking(payload: dict) -> None:
    """Add llama-server's per-request thinking budget. ATLAS_THINKING_BUDGET=0 turns it off."""
    kwargs = payload.get("chat_template_kwargs")
    if isinstance(kwargs, dict) and kwargs.get("enable_thinking") is False:
        return
    try:
        budget = int(os.environ.get("ATLAS_THINKING_BUDGET", THINKING_BUDGET))
    except ValueError:
        budget = THINKING_BUDGET
    if budget > 0:
        payload.setdefault("thinking_budget_tokens", budget)


HIDDEN = "[secret hidden by Atlas]"
SECRET_NAME_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")

# Shapes of real API keys and private keys. Narrow on purpose: ordinary code must never be changed.
_SECRET_SHAPES = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|AIza[0-9A-Za-z_-]{35}"
    r"|gsk_[A-Za-z0-9]{40,}|rpa_[A-Za-z0-9]{30,}|xox[baprs]-[A-Za-z0-9-]{20,}|AKIA[0-9A-Z]{16}|BSA[A-Za-z0-9_-]{27,})"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)


def is_secret_name(name: str) -> bool:
    return any(part in name.upper() for part in SECRET_NAME_PARTS)


def hide_secrets(value):
    """The same value with API keys replaced: what a tool returns goes to the model, the chat and the logs."""
    known = [text for name, text in os.environ.items() if len(text) >= 12 and is_secret_name(name)
             and not os.path.exists(text)]  # a *_KEY_FILE variable names a file; the path is not a secret

    def clean(item):
        if isinstance(item, dict):
            return {key: clean(child) for key, child in item.items()}
        if isinstance(item, list):
            return [clean(child) for child in item]
        if not isinstance(item, str):
            return item
        for secret in known:
            item = item.replace(secret, HIDDEN)
        return _SECRET_SHAPES.sub(HIDDEN, item)

    return clean(value)


CHECK_EVERY = 160         # new characters between two loop checks
MAX_PERIOD = 400           # longest repeating unit, in characters
MIN_REPEATS = 8            # back-to-back copies before it counts as a loop
MIN_SPAN = 400             # and the copies must cover this many characters
MIN_SPAN_SYMBOLS = 1500    # units without letters (rules, tables, data rows) need much more
FOREIGN_LIMIT = 40         # unasked CJK/Japanese/Korean characters before the reply is stopped

_FOREIGN = re.compile("[ᄀ-ᇿ぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]")
_ASKED = re.compile(r"chinese|mandarin|cantonese|japanese|korean|translat|hanzi|kanji|kana|hangul|pinyin", re.I)

NOTICES = {
    "loop": "[Atlas stopped this reply: the model was repeating itself. Send again, or pick another model.]",
    "foreign": "[Atlas stopped this reply: the model switched language without being asked. "
               "Send again, or pick another model.]",
}


def find_loop(text: str) -> int | None:
    """If the text ENDS in a runaway repeat, return where to cut it (two copies are kept). Otherwise None."""
    size = len(text)
    for period in range(1, MAX_PERIOD + 1):
        span = max(MIN_SPAN, period * MIN_REPEATS)
        if span > size:
            continue
        tail = text[-span:]
        if tail[period:] != tail[:-period]:
            continue
        if not any(ch.isalpha() for ch in tail[-period:]):
            span = max(MIN_SPAN_SYMBOLS, span)
            if span > size:
                continue
            tail = text[-span:]
            if tail[period:] != tail[:-period]:
                continue
        start = size - span
        while start > 0 and text[start - 1] == text[start - 1 + period]:
            start -= 1
        return start + 2 * period
    return None


def _message_text(message) -> str:
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def _foreign_expected(messages) -> bool:
    """True when the user, a tool or the system supplied foreign text, or the user asked about such a language.
    Earlier model replies do not count: one drifted reply must not unlock the rest of the chat."""
    for message in messages or []:
        if isinstance(message, dict) and message.get("role") == "assistant":
            continue
        text = _message_text(message)
        if _FOREIGN.search(text):
            return True
        if isinstance(message, dict) and message.get("role") == "user" and _ASKED.search(text):
            return True
    return False


class Guard:
    """Watches one reply. Feed it each new piece; it returns "loop" or "foreign" when the reply must stop."""

    def __init__(self, messages):
        self.allow_foreign = _foreign_expected(messages)
        self.text = {"content": "", "reasoning": ""}
        self.checked = {"content": 0, "reasoning": 0}
        self.foreign = 0
        self.reason = None

    def feed(self, kind: str, piece: str) -> str | None:
        if self.reason or not piece:
            return self.reason
        self.text[kind] += piece
        if not self.allow_foreign:
            self.foreign += len(_FOREIGN.findall(piece))
            if self.foreign >= FOREIGN_LIMIT:
                self.reason = "foreign"
        if not self.reason and len(self.text[kind]) - self.checked[kind] >= CHECK_EVERY:
            self.checked[kind] = len(self.text[kind])
            if find_loop(self.text[kind]) is not None:
                self.reason = "loop"
        return self.reason

    def cleaned(self, kind: str = "content") -> str:
        """The reply so far with the runaway part removed."""
        text = self.text[kind]
        cut = find_loop(text)
        if cut is not None:
            return text[:cut].rstrip()
        if self.reason == "foreign":
            match = _FOREIGN.search(text)
            if match:
                return text[:match.start()].rstrip()
        return text

    def final_content(self) -> str:
        return (self.cleaned() + "\n\n" + NOTICES[self.reason]).strip()


def trim_reply(text: str) -> str:
    """For replies that arrive in one piece: cut a trailing runaway repeat."""
    cut = find_loop(text)
    return text if cut is None else text[:cut].rstrip()


def _delta(line: bytes) -> dict:
    if not line.startswith(b"data:"):
        return {}
    try:
        choices = json.loads(line[5:].decode("utf-8", "replace").strip()).get("choices")
        return (choices[0].get("delta") or {}) if choices else {}
    except (ValueError, AttributeError, KeyError, IndexError, TypeError):
        return {}


def stream_error(line: bytes) -> str:
    """The error llama-server or llama-swap put in a stream line, or "". Reply text never counts."""
    if not line.startswith(b"data:") or b'"error"' not in line:
        return ""
    try:
        error = json.loads(line[5:].decode("utf-8", "replace").strip()).get("error")
    except (ValueError, AttributeError):
        return ""
    if not error:
        return ""
    return str((error.get("message") if isinstance(error, dict) else None) or error)


def error_before_answer(data: bytes) -> str:
    """The stream error in these first bytes, if no reply text, thinking or tool call came before it."""
    for line in data.split(b"\n"):
        delta = _delta(line)
        if any(delta.get(key) for key in ("content", "reasoning_content", "reasoning", "tool_calls")):
            return ""
        error = stream_error(line)
        if error:
            return error
    return ""


def feed_delta(guard: Guard, delta: dict) -> str | None:
    thinking = delta.get("reasoning_content") or delta.get("reasoning")
    if thinking and guard.feed("reasoning", str(thinking)):
        return guard.reason
    if delta.get("content"):
        return guard.feed("content", str(delta["content"]))
    return None


def collect_completion(lines, guard: Guard) -> dict:
    """Rebuild a normal (non-streamed) completion from SSE lines. Stops early on a runaway reply;
    the cut reply carries no tool calls, so nothing runs from broken output."""
    result, calls, finish, role = {}, {}, None, "assistant"
    for line in lines:
        line = line.strip()
        if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
            continue
        try:
            event = json.loads(line[5:].decode("utf-8", "replace").strip())
        except ValueError:
            continue
        if event.get("error"):
            raise RuntimeError(f"llama-swap stream error: {json.dumps(event['error'])[:2000]}")
        for key in ("id", "model", "created", "usage", "timings"):
            if event.get(key) is not None:
                result[key] = event[key]
        choices = event.get("choices") or []
        if not choices:
            continue
        finish = choices[0].get("finish_reason") or finish
        delta = choices[0].get("delta") or {}
        role = delta.get("role") or role
        for part in delta.get("tool_calls") or []:
            call = calls.setdefault(part.get("index", 0),
                                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            call["id"] = part.get("id") or call["id"]
            function = part.get("function") or {}
            call["function"]["name"] += function.get("name") or ""
            call["function"]["arguments"] += function.get("arguments") or ""
        if feed_delta(guard, delta):
            break

    message = {"role": role, "content": guard.text["content"]}
    if guard.text["reasoning"]:
        message["reasoning_content"] = guard.text["reasoning"]
    if guard.reason:
        message = {"role": role, "content": guard.final_content()}
        result["atlas_guard"], finish = guard.reason, "stop"
    elif calls and finish is not None:
        # Only dispatch tool calls when a finish event actually arrived. A stream that ends
        # (EOF) mid tool-call carries no finish_reason; its partial call must not run a tool.
        message["tool_calls"] = [calls[index] for index in sorted(calls)]
    elif finish is None and not message["content"]:
        raise RuntimeError("The model server closed the stream with no answer")
    result["object"] = "chat.completion"
    result["choices"] = [{"index": 0, "message": message, "finish_reason": finish or "stop"}]
    return result


MAX_PENDING_LINE = 2 * 1024 * 1024  # cap one SSE line; an upstream with no newline must not grow memory without bound


class GuardedStream:
    """An SSE stream that ends itself when the reply runs away. Has read1(), so it can stand in for
    the upstream response. When it trips it says why in the stream, sends [DONE] and returns b"" after.
    The caller then closes the upstream connection, which stops llama-server generating.

    `held` is data already read from upstream and not yet passed on. For an error line in the stream,
    on_error(message) returns the text to show: the chat page reads `atlas_error`, not `error`."""

    def __init__(self, read_chunk, guard: Guard, held: bytes = b"", on_error=None):
        self.read_chunk, self.guard, self.on_error = read_chunk, guard, on_error
        self.held, self.pending, self.done, self.error = held, b"", False, ""

    @property
    def reason(self) -> str | None:
        return self.guard.reason

    def read1(self, size: int = 8192) -> bytes:
        while not self.done:
            if self.held:
                chunk, self.held = self.held, b""
            else:
                chunk = self.read_chunk(size)
            if not chunk:
                self.done = True
                return self.pending
            lines = (self.pending + chunk).split(b"\n")
            self.pending = lines.pop()   # only whole lines are checked and passed on
            if len(self.pending) > MAX_PENDING_LINE:
                # Upstream is sending an unbounded line with no newline; stop before it exhausts memory.
                self.pending, self.done, self.error = b"", True, "oversized stream line"
                shown = {"atlas_error": self.on_error(self.error) if self.on_error else self.error}
                return b"\ndata: " + json.dumps(shown).encode("utf-8") + b"\n\ndata: [DONE]\n\n"
            out = []
            for line in lines:
                out.append(line + b"\n")
                error = stream_error(line) if self.on_error else ""
                if error:
                    self.error = error
                    shown = {"atlas_error": self.on_error(error)}
                    out.append(b"\ndata: " + json.dumps(shown).encode("utf-8") + b"\n\n")
                if feed_delta(self.guard, _delta(line)):
                    notice = {"choices": [{"index": 0, "delta": {"content": "\n\n" + NOTICES[self.guard.reason]},
                                           "finish_reason": "stop"}], "atlas_guard": self.guard.reason}
                    out.append(b"\ndata: " + json.dumps(notice).encode("utf-8") + b"\n\ndata: [DONE]\n\n")
                    self.done = True
                    break
            if out:
                return b"".join(out)
        return b""
