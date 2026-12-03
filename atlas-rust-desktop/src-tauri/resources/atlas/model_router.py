"""Pick a model for a chat that asked for the model "auto".

Only one local model fits in memory at a time, and a swap costs 20-75 s. So the choice is made by
rules on the text, with no model call: asking a small model "which model fits?" would itself force
a swap before the real answer starts.

    code or files            -> "coder"
    lists, tables, JSON, ... -> "tasks"
    everything else          -> "assist", or whichever general model is already loaded (no swap)

A chat that picked a real model is never touched: this only acts on the model id "auto".

Cloud (opt-in, settings.json "model_router_cloud": true): when a cloud pod is online, code goes to
it, and a long message the rules call plain chat is shown to the pod for a one-word verdict. There
a model call is cheap, because nothing is swapped. Off by default: it sends chat text off this PC.

Switches:
- settings.json "model_router_enabled": false  -> "auto" is not offered and not resolved
- settings.json "model_router": {"code": "...", "structured": "...", "chat": "...", "vision": "..."}
- settings.json "model_router_cloud": true      -> allow routing to the cloud pod while it is online
- env ATLAS_MODEL_ROUTER=off                     -> same as model_router_enabled false
"""
import os
import re

import tool_gate

AUTO_ID = "auto"
DEFAULT_MAP = {"code": "coder", "structured": "tasks", "chat": "assist", "vision": ""}
# Used when the mapped model is not installed. Smallest first: it fits the GPU and loads fastest.
GENERAL_ORDER = ("tasks", "assist", "mentor", "coder")
# Local models tried, in order, when a cloud model fails.
CLOUD_FALLBACK_ORDER = ("tasks", "coder", "mentor")
ASK_MIN_CHARS = 280
VERDICTS = ("code", "structured", "chat", "hard")

_CODE_WORDS = (
    "code", "coding", "function", "functions", "method", "class", "classes", "variable", "bug", "bugs",
    "traceback", "exception", "stacktrace", "compile", "compiler", "refactor", "implement", "debug",
    "script", "regex", "sql", "query", "api", "endpoint", "python", "javascript", "typescript", "rust",
    "java", "golang", "html", "css", "bash", "powershell", "git", "commit", "branch", "repo",
    "repository", "unittest", "pytest", "lint", "syntax", "algorithm", "program", "programming",
)
_STRUCT_WORDS = (
    "list", "lists", "table", "tabulate", "json", "csv", "yaml", "bullet", "bullets", "steps", "checklist",
    "summarize", "summarise", "summary", "outline", "breakdown", "extract", "classify", "categorize",
    "categorise", "rank", "ranking", "sort", "tl;dr", "tldr", "schedule", "agenda", "itinerary", "todo",
)


def _word_re(words):
    return re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True))
                      + r")(?![A-Za-z0-9_])", re.I)


_CODE_WORD_RE = _word_re(_CODE_WORDS)
_STRUCT_RE = _word_re(_STRUCT_WORDS)
_STRUCT_PHRASE_RE = re.compile(r"step by step|break (?:it|this|that) down|pros and cons|in a table|as a table|bullet points", re.I)


def enabled(settings=None):
    if str(os.environ.get("ATLAS_MODEL_ROUTER", "")).strip().lower() in ("off", "0", "false", "no"):
        return False
    return not (isinstance(settings, dict) and settings.get("model_router_enabled", True) is False)


def is_auto(model):
    return str(model or "").strip().lower() == AUTO_ID


def _has_image(content):
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") in ("image_url", "image", "input_image") for part in content)


def _text(content):
    """Text of a message, also when it carries images. Never None."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content
                         if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))
    return ""


def text_category(text):
    """("code" | "structured" | "chat", reason) for one user message."""
    stripped = (text or "").strip()
    if not stripped:
        return "chat", "empty"
    if tool_gate._CODE_RE.search(stripped):
        return "code", "code_block"
    if tool_gate._EXT_RE.search(stripped):
        return "code", "file_name"
    if any(rx.search(stripped) for rx in tool_gate._PATH_RES):
        return "code", "path_or_identifier"
    if _CODE_WORD_RE.search(stripped):
        return "code", "code_word"
    if _STRUCT_RE.search(stripped) or _STRUCT_PHRASE_RE.search(stripped):
        return "structured", "structured_word"
    return "chat", "plain_chat"


def category(request):
    """Category of the whole request. Code is sticky: once a chat turns to code it stays on the coder,
    so the model (and its prompt cache) does not flip back and forth between turns."""
    messages = request.get("messages") if isinstance(request, dict) else None
    users = [m.get("content") for m in (messages if isinstance(messages, list) else [])
             if isinstance(m, dict) and m.get("role") == "user"]
    if not users:
        return "chat", "no_user_message"
    if _has_image(users[-1]):
        return "vision", "image"
    latest, reason = text_category(_text(users[-1]))
    if latest == "code":
        return "code", reason
    if any(text_category(_text(earlier))[0] == "code" for earlier in users[:-1]):
        return "code", "earlier_turn_was_code"
    if latest == "chat" and isinstance(request.get("response_format"), dict):
        return "structured", "response_format"
    return latest, reason


def _model_map(settings):
    merged = dict(DEFAULT_MAP)
    custom = settings.get("model_router") if isinstance(settings, dict) else None
    if isinstance(custom, dict):
        for key in DEFAULT_MAP:
            if isinstance(custom.get(key), str):
                merged[key] = custom[key].strip()
    return merged


def _installed(model, local_models):
    return bool(model) and (local_models is None or model in local_models)


def _local_pick(cat, reason, local_models, loaded, settings):
    mapping = _model_map(settings)
    loaded = set(loaded or ())
    want = mapping.get(cat) or mapping["chat"]
    if cat == "chat":
        # Plain chat runs fine on any general model: keep the loaded one and skip a swap.
        for candidate in (want,) + GENERAL_ORDER:
            if candidate in loaded and _installed(candidate, local_models):
                return candidate, reason if candidate == want else "chat_keep_loaded"
    if _installed(want, local_models):
        return want, reason
    for candidate in GENERAL_ORDER:
        if _installed(candidate, local_models):
            return candidate, reason + "_fallback"
    if local_models:
        return sorted(local_models)[0], reason + "_first_installed"
    return want, reason + "_unverified"


def pick(request, local_models=None, loaded=None, settings=None, cloud_alias=None, ask=None):
    """Return (model, reason) for a request whose model is "auto"; (None, why) when it is left alone.

    local_models: installed local model ids, or None when unknown (then the map is trusted).
    loaded:       ids llama-swap holds in memory right now.
    cloud_alias:  the cloud pod's model id when cloud routing is allowed AND the pod is online, else None.
    ask:          callable(text) -> one of VERDICTS, a call to the cloud pod. Only used with cloud_alias.
    """
    if not isinstance(request, dict) or not is_auto(request.get("model")):
        return None, "not_auto"
    if not enabled(settings):
        return None, "router_off"
    cat, reason = category(request)
    if cloud_alias:
        if cat == "code":
            return cloud_alias, "cloud_" + reason
        if cat == "chat" and ask is not None:
            messages = request.get("messages") or []
            latest = next((_text(m.get("content")) for m in reversed(messages)
                           if isinstance(m, dict) and m.get("role") == "user"), "")
            if len(latest.strip()) >= ASK_MIN_CHARS:
                try:
                    verdict = str(ask(latest[:1500]) or "").strip().lower().strip(".\"'` ")
                except Exception:
                    verdict = ""
                if verdict in ("hard", "code"):
                    return cloud_alias, "cloud_model_said_" + verdict
                if verdict == "structured":
                    cat, reason = "structured", "model_said_structured"
    return _local_pick(cat, reason, local_models, loaded, settings)


def cloud_fallback_order(loaded=None):
    """Local models to try when a cloud model fails. A model that is already loaded goes first
    (no swap); after that tasks, coder, mentor."""
    loaded = set(loaded or ())
    return tuple([m for m in CLOUD_FALLBACK_ORDER if m in loaded] + [m for m in CLOUD_FALLBACK_ORDER if m not in loaded])
