"""Defensive, bounded OpenAI-compatible chat tool loop for Atlas MCP."""
from __future__ import annotations

import difflib
import http.client
import json
import os
from pathlib import Path
import threading
import re
import socket
import time
import uuid

import chat_timing
import compute_peers
import output_guard
import reply_insights


_FUNCTION_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")
_SCHEMA_KEYS = {
    "type", "title", "description", "properties", "required", "items",
    "enum", "const", "default", "minimum", "maximum", "exclusiveMinimum",
    "exclusiveMaximum", "minLength", "maxLength", "minItems", "maxItems",
    "uniqueItems", "pattern", "format", "additionalProperties", "oneOf",
    "anyOf", "allOf",
}
_SCHEMA_TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}


# ---------- Approval gate: every MCP/bot tool call goes through approval_gate() ----------
# Tiers: "read" runs freely. "write" (local file changes) asks unless ATLAS_WRITE_APPROVAL=auto.
# "consequential" (send, submit, post, delete, pay, shell, network) ALWAYS asks.
# Any tool not listed here is "consequential". Keep this table next to new tool definitions
# (src/mcp_commander.py, book_tools.py).
# ponytail: keyed by tool name only, so a plugin that reuses a built-in name gets its tier.
GITHUB_SERVER = "github"       # the built-in server name in server.py (_github_spec)
POLL_TOOLS = frozenset(("github_wait_for_review", "github_get_checks", "github_get_pr_review"))
POLL_REPEAT_LIMIT = 10      # repeats of one status read with the same arguments inside one reply
REPEAT_STOP = 3             # suppressed duplicate calls in a row before the reply must answer without tools

TOOL_TIERS = {
    # src/mcp_commander.py
    "atlas_project_status": "read", "list_workspace_files": "read", "read_workspace_file": "read",
    "verify_workspace_file": "read", "git_status": "read", "git_diff": "read",
    "search_files": "read", "find_files": "read",
    "atlas_list_files": "read", "atlas_read_file": "read",
    "write_file": "write", "write_project_file": "write", "patch_file": "write", "replace_in_file": "write",
    "git_commit_branch": "write",
    "web_search": "consequential",  # the query leaves this PC
    # repo map and task scope (src/repo_map.py). set_task_scope can only narrow; removing it always asks.
    "repo_map": "read", "set_task_scope": "read", "repo_note": "write", "clear_task_scope": "consequential",
    "run_command": "consequential",  # runs project code (src/run_checks.py)
    "atlas_list_conversations": "read", "atlas_swarm_runs": "read", "atlas_archive_item": "write",
    # swarm_workspace_mcp.py (atlas-swarm-workspace): read-only discovery of a run's saved files
    "swarm_runs": "read", "swarm_files": "read", "swarm_read_file": "read",
    # book_tools.py (atlas_library)
    "list_books": "read", "read_chapter": "read", "search_book": "read",
    # ctx_sync.py serve (shared project context)
    "ctx_read": "read", "ctx_note": "write",
    # browser_mcp.py (atlas_browser)
    "browser_get_text": "read", "browser_screenshot": "read", "browser_tabs": "read", "browser_wait": "read",
    "browser_open": "write", "browser_click": "write", "browser_type": "write", "browser_press": "write",
    "browser_close": "write",
    "browser_eval": "consequential",  # any JavaScript in the page, with its sign-ins: always ask, also in auto approve
    # github_mcp.py (atlas_github): writes post on GitHub, so they always ask
    "github_list_repos": "read", "github_list_issues": "read", "github_get_issue": "read",
    "github_list_prs": "read", "github_get_pr": "read", "github_get_file": "read", "github_list_branches": "read",
    "github_get_checks": "read", "github_get_pr_review": "read", "github_wait_for_review": "read",
    "github_create_issue": "consequential", "github_comment": "consequential", "github_create_branch": "consequential",
    "github_put_file": "consequential", "github_create_pr": "consequential",
    # gmail_mcp.py (atlas_gmail): reads run freely; drafts & external notifications always ask (never auto-sends)
    "gmail_list_messages": "read", "gmail_search_requests": "read",
    "gmail_get_message": "read", "gmail_list_drafts": "read",
    "gmail_create_draft": "consequential", "gmail_notify_request": "consequential",
    # swarm_room.py (swarm_room): posts only append to <data>/rooms/<room>.jsonl
    "room_list": "read", "room_read": "read", "room_post": "write",
    # test_suite_mcp.py (atlas_test_suite)
    "test_suite_list": "read",
    "test_suite_add": "write", "test_suite_update": "write", "test_suite_log_run": "write",
    # brain_mcp.py (brain: Obsidian + SQLite FTS5 knowledge, locks, dead-code gate & auto-devlog)
    "brain_repo_state": "read", "brain_search_knowledge": "read", "brain_check_references": "read",
    "brain_claim_task": "write", "brain_release_task": "write", "brain_log_devlog": "write",
    "brain_log_idea": "write", "brain_drop_inbox": "write", "brain_write_note": "write",
    # quality_board.py (atlas-quality-board)
    "kanban_list": "read",
    "kanban_record": "write", "kanban_review": "write", "kanban_benchmark": "write",
    # artifact_mcp.py (artifacts vault)
    "artifact_list": "read", "artifact_read": "read", "artifact_history": "read",
    "artifact_write": "write", "artifact_edit": "write",
    # mcp_chat.py: adds tool definitions to the reply's list, runs nothing (handled in _run_tool_loop)
    "atlas_load_tools": "read",
}
APPROVAL_TIMEOUT = 600  # seconds: 10 minutes, then the call is denied
_SECRET_KEY_RE = re.compile(r"pass|secret|token|key|auth|cookie|credential", re.I)
_PENDING = {}
_PENDING_LOCK = threading.Lock()


def tool_tier(tool_name):
    return TOOL_TIERS.get(str(tool_name or ""), "consequential")


def needs_approval(tool_name):
    """True when a call to this tool waits for the user's Approve (the same rule approval_gate uses)."""
    tier = tool_tier(tool_name)
    if tier == "read":
        return False
    return not (tier == "write" and os.environ.get("ATLAS_WRITE_APPROVAL", "ask").strip().lower() == "auto")


def summarize_args(arguments, limit=400):
    """Short, secret-free view of tool arguments for the prompt and the audit log."""
    if not isinstance(arguments, dict):
        return ""
    parts = []
    for key, value in arguments.items():
        if _SECRET_KEY_RE.search(str(key)):
            value = "[hidden]"
        elif not isinstance(value, (int, float, bool)) and value is not None:
            value = str(value)
            keep = 320 if key == "argv" else 80  # the user approves a command: show all of it
            value = value if len(value) <= keep else value[:keep - 3] + "..."
        parts.append(f"{key}={value}")
    text = ", ".join(parts)
    return text if len(text) <= limit else text[:limit - 3] + "..."


_MAX_UI_DIFF_CHARS = 24 * 1024
_WRITE_DIFF_TOOLS = frozenset({"write_file", "write_project_file", "patch_file", "replace_in_file"})
_RIF_MATCHER = None


def _rif_matcher():
    """Lazy-load the dependency-free SEARCH/REPLACE matcher (src/replace_in_file.py)."""
    global _RIF_MATCHER
    if _RIF_MATCHER is None:
        import importlib.util
        src = Path(__file__).resolve().parent / "src" / "replace_in_file.py"
        spec = importlib.util.spec_from_file_location("atlas_replace_in_file_preview", src)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _RIF_MATCHER = mod
    return _RIF_MATCHER


def _get_live_hub():
    try:
        import live_hub
        return live_hub.HUB
    except Exception:
        return None


def _build_unified_diff_obj(rel_path, before_text, after_text, *, created=False):
    rel_norm = str(rel_path or "").replace("\\", "/")
    before_lines = [] if created else str(before_text or "").splitlines()
    after_lines = str(after_text or "").splitlines()
    from_label = "/dev/null" if created else f"a/{rel_norm}"
    to_label = f"b/{rel_norm}"
    diff_lines = list(difflib.unified_diff(
        before_lines, after_lines, fromfile=from_label, tofile=to_label, n=3, lineterm="",
    ))
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    if created and not diff_lines and after_lines:
        diff_lines = ["--- /dev/null", f"+++ {to_label}", f"@@ -0,0 +1,{len(after_lines)} @@"] + [
            f"+{ln}" for ln in after_lines
        ]
        added = len(after_lines)
    unified = "\n".join(diff_lines)
    truncated = False
    if len(unified) > _MAX_UI_DIFF_CHARS:
        unified = unified[:_MAX_UI_DIFF_CHARS] + "\n... [diff truncated]"
        truncated = True
    return {
        "path": rel_norm,
        "display_path": os.path.basename(rel_norm) or rel_norm,
        "action": "created" if created else "edited",
        "added": added,
        "removed": removed,
        "unified_diff": unified,
        "truncated": truncated,
    }


def _resolve_workspace_preview_file(requested_path, workspace_root=None):
    raw = str(requested_path or "").strip()
    if not raw:
        return None, ""
    root_str = workspace_root or os.environ.get("ATLAS_WORKSPACE") or os.environ.get("ATLAS_PROJECT_ROOT") or ""
    if not root_str:
        return None, raw.replace("\\", "/")
    try:
        root = Path(root_str).resolve()
        cand = Path(raw)
        full = cand.resolve() if cand.is_absolute() else (root / raw).resolve()
        rel = full.relative_to(root).as_posix()
    except Exception:
        return None, raw.replace("\\", "/")
    if _SECRET_KEY_RE.search(rel) or ".git" in rel.split("/"):
        return None, rel
    return full, rel


def build_preview_diff(tool, arguments, workspace_root=None):
    """Best-effort read-only unified diff preview for pending or third-party write/patch calls."""
    tname = str(tool or "").strip()
    if tname not in _WRITE_DIFF_TOOLS or not isinstance(arguments, dict):
        return None
    req_path = arguments.get("path") or arguments.get("relative_path") or arguments.get("file_path") or ""
    if not isinstance(req_path, str) or not req_path.strip():
        return None
    full, rel_p = _resolve_workspace_preview_file(req_path, workspace_root=workspace_root)
    existing_text = None
    if full is not None and full.is_file():
        try:
            raw_bytes = full.read_bytes()
            if len(raw_bytes) <= 256 * 1024 and b"\x00" not in raw_bytes[:4096]:
                existing_text = raw_bytes.decode("utf-8-sig", errors="replace")
        except OSError:
            existing_text = None

    if tname == "replace_in_file":
        diff_text = arguments.get("diff")
        if not isinstance(diff_text, str) or existing_text is None:
            return None
        try:
            updated, _notes = _rif_matcher().apply_search_replace(existing_text, diff_text)
        except Exception:
            return None  # a bad diff shows no preview; the tool call will report the error
        return _build_unified_diff_obj(rel_p, existing_text, updated, created=False)

    if tname == "patch_file":
        old_text = arguments.get("old_text")
        new_text = arguments.get("new_text")
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            return None
        if existing_text is not None and old_text in existing_text:
            updated = existing_text.replace(old_text, new_text, 1)
            return _build_unified_diff_obj(rel_p, existing_text, updated, created=False)
        return _build_unified_diff_obj(rel_p, old_text, new_text, created=False)

    content = arguments.get("content")
    if not isinstance(content, str):
        return None
    created = existing_text is None
    return _build_unified_diff_obj(rel_p, "" if created else existing_text, content, created=created)


def model_tool_content(result):
    """What the model reads from an MCP result. A server may return the same data twice, as text and as
    structuredContent (atlas-commander does): send the text only then, so every result costs half the tokens."""
    if isinstance(result, dict) and isinstance(result.get("structuredContent"), dict):
        blocks = result.get("content")
        if isinstance(blocks, list) and len(blocks) == 1 and isinstance(blocks[0], dict):
            text = blocks[0].get("text")
            try:
                if isinstance(text, str) and json.loads(text) == result["structuredContent"]:
                    return text
            except ValueError:
                pass
    return json.dumps(result, ensure_ascii=False, default=str)


def extract_and_strip_ui_diff(result):
    """Pop _ui_diff from an MCP tool result so UI gets the diff while LLM pays zero tokens."""
    if not isinstance(result, dict):
        return result, None
    cleaned = dict(result)
    diff_obj = None
    sc = cleaned.get("structuredContent")
    if isinstance(sc, dict) and "_ui_diff" in sc:
        sc_copy = dict(sc)
        diff_obj = sc_copy.pop("_ui_diff", None)
        cleaned["structuredContent"] = sc_copy
    if "_ui_diff" in cleaned:
        popped = cleaned.pop("_ui_diff", None)
        if diff_obj is None:
            diff_obj = popped
    if isinstance(diff_obj, dict) and (diff_obj.get("unified_diff") is not None or diff_obj.get("path")):
        return cleaned, diff_obj
    return cleaned, None


def pending_approvals():
    with _PENDING_LOCK:
        return [{k: row.get(k) for k in ("id", "server", "tool", "tier", "args", "created", "expires", "file_diff", "conversation_id")}
                for row in _PENDING.values()]


def decide_approval(approval_id, approve):
    """Record the user's click. Returns False when the id is unknown or already decided."""
    with _PENDING_LOCK:
        row = _PENDING.get(str(approval_id))
        if not row or row["decision"]:
            return False
        row["decision"] = "approved" if approve else "denied"
    row["done"].set()
    return True


def approval_gate(server, tool, arguments, record=None, timeout=None, cancel=None, conversation_id=""):
    """Return (allowed, decision). Blocks while a call waits for Approve / Deny.

    decision is "auto" (read, or write with ATLAS_WRITE_APPROVAL=auto), "approved",
    "denied", "timeout" or "cancelled" (Stop set `cancel` during the wait). Every
    decision goes to the audit log through record().
    """
    tier = tool_tier(tool)
    args = summarize_args(arguments)
    auto_write = os.environ.get("ATLAS_WRITE_APPROVAL", "ask").strip().lower() == "auto"
    if tier == "read" or (tier == "write" and auto_write):
        decision = "auto"
    else:
        wait = APPROVAL_TIMEOUT if timeout is None else timeout
        now = time.time()
        preview_diff = build_preview_diff(tool, arguments)
        row = {"id": uuid.uuid4().hex, "server": server, "tool": tool, "tier": tier, "args": args,
               "file_diff": preview_diff, "conversation_id": str(conversation_id or ""),
               "created": now, "expires": now + wait, "decision": None, "done": threading.Event()}
        with _PENDING_LOCK:
            _PENDING[row["id"]] = row
        stopped = False
        if cancel is None:
            row["done"].wait(wait)
        else:  # wake a few times per second, so Stop ends the wait
            while not row["done"].wait(min(0.2, max(0.0, row["expires"] - time.time()))):
                stopped = cancel.is_set()
                if stopped or time.time() >= row["expires"]:
                    break
        with _PENDING_LOCK:
            _PENDING.pop(row["id"], None)
            decision = row["decision"] or ("cancelled" if stopped else "timeout")
            row["decision"] = decision  # a late click now finds it decided
    if record:
        try:
            record({"status": "APPROVAL", "verification": "not_performed", "server": server, "tool": tool,
                    "tier": tier, "args_summary": args, "decision": decision, "timestamp": time.time()})
        except Exception:
            pass  # the decision stands even when the optional audit sink fails
    return decision in ("auto", "approved"), decision


def denied_message(tool, decision):
    why = "timed out after 10 minutes with no answer" if decision == "timeout" else "was denied by the user"
    return f"The tool call '{tool}' {why}. It did not run. Do not retry it; tell the user what you wanted to do."


class Cancelled(RuntimeError):
    """The chat window went away. Stop the model call so the single llama.cpp slot is free again."""


class CancelToken:
    """Set by the server when the client disconnects. set() also cuts the open upstream socket,
    which makes llama-server stop generating (an orphaned generation blocks the next message)."""

    def __init__(self):
        self._event = threading.Event()
        self._conn = None

    def attach(self, conn):
        self._conn = conn
        if self._event.is_set():
            self._cut()

    def _cut(self):
        try:
            sock = getattr(self._conn, "sock", None)
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass

    def set(self):
        self._event.set()
        self._cut()

    def is_set(self):
        return self._event.is_set()

    def check(self):
        if self._event.is_set():
            raise Cancelled("client disconnected")


_ACTIVE = threading.local()  # per tool-loop thread: cancel token and request id


def _token():
    return getattr(_ACTIVE, "cancel", None)


class NoLiveTools(RuntimeError):
    """No MCP/library tool is usable right now. The caller should answer with plain chat, not fail."""


def _is_loaded(host, port, model):
    """True when llama-swap already holds this model in memory (None when it does not say)."""
    try:
        import context_engine
        names = context_engine.running_models(host, port, compute_peers.headers_for(host, port, {}))
        return None if names is None else str(model) in names
    except Exception:
        return None


def _post(host, port, request, timeout=900):
    """Run one completion and return it in the non-streamed shape, with upstream diagnostics kept.

    The request is streamed so output_guard can see a looping reply while it is generated and close
    the connection, which stops llama-server. An upstream that answers with plain JSON still works."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    tok = _token()
    if tok is not None:
        tok.attach(conn)
    try:
        streamed = {**request, "stream": True, "stream_options": {"include_usage": True}}
        body = json.dumps(streamed, ensure_ascii=False).encode("utf-8")
        conn.request(
            "POST", "/v1/chat/completions", body=body,
            headers=compute_peers.headers_for(host, port, {"Content-Type": "application/json", "Accept": "text/event-stream"}),
        )
        response = conn.getresponse()
        if 200 <= response.status < 300 and "event-stream" in (response.getheader("Content-Type") or ""):
            return output_guard.collect_completion(response, output_guard.Guard(request.get("messages")))
        raw = response.read()
        decoded = raw.decode("utf-8", "replace")
        if not 200 <= response.status < 300:
            raise RuntimeError(f"llama-swap upstream HTTP {response.status}: {decoded[:4000]}")
        try:
            result = json.loads(decoded)
        except (ValueError, TypeError) as exc:
            raise RuntimeError(f"Upstream returned invalid JSON: {decoded[:1000]}") from exc
        if not isinstance(result, dict):
            raise RuntimeError("Upstream returned a non-object completion")
        return result
    finally:
        conn.close()


def _post_completion(host, port, request):
    """Stable, patchable transport used by the bounded tool loop."""
    return _post(host, port, request)


def _safe_schema(schema, depth=0):
    """Keep a bounded, provider-compatible subset of an MCP input schema."""
    if depth > 12 or not isinstance(schema, dict):
        return {"type": "object", "properties": {}}

    out = {}
    for key, value in schema.items():
        if key not in _SCHEMA_KEYS:
            continue
        if key == "properties":
            if isinstance(value, dict):
                out[key] = {
                    name: _safe_schema(child, depth + 1)
                    for name, child in list(value.items())[:128]
                    if isinstance(name, str) and isinstance(child, dict)
                }
        elif key in ("items", "additionalProperties") and isinstance(value, dict):
            out[key] = _safe_schema(value, depth + 1)
        elif key in ("oneOf", "anyOf", "allOf") and isinstance(value, list):
            out[key] = [_safe_schema(child, depth + 1) for child in value[:16] if isinstance(child, dict)]
        elif key == "required" and isinstance(value, list):
            out[key] = [name for name in value[:128] if isinstance(name, str)]
        elif key == "enum" and isinstance(value, list):
            out[key] = [item for item in value[:128] if item is None or isinstance(item, (str, int, float, bool))]
        elif key == "type":
            kind = _schema_type(value)
            if kind:
                out[key] = kind
        elif key in ("default", "const"):
            if value is None or isinstance(value, (str, int, float, bool)):
                out[key] = value
        elif isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = value[:2000] if isinstance(value, str) else value

    # MCP tool input schemas are object schemas. Preserve their properties and
    # constraints but normalize absent/unsupported top-level types to object.
    # Only the top level: a nested property keeps its own type (string, array, ...).
    # Forcing "object" on every level made Gemini reject arrays (HTTP 400, 2026-11-28).
    if depth == 0 and out.get("type") != "object":
        out["type"] = "object"
    return out


def _schema_type(value):
    """One JSON Schema type name from a `type` value: a name, or a list such as ["integer", "null"]."""
    names = [name for name in (value if isinstance(value, list) else [value])
             if isinstance(name, str) and name in _SCHEMA_TYPES]
    return next((name for name in names if name != "null"), names[0] if names else None)


def _tool_definitions(monitor, reserved_names=None):
    """Build provider-safe names and a lossless map back to MCP server/tool IDs."""
    available, lookup, titles = [], {}, {}
    used = set(reserved_names or ())
    status = monitor.status() or {}
    servers = status.get("servers", []) if isinstance(status, dict) else []

    for server in servers if isinstance(servers, list) else []:
        if not isinstance(server, dict) or server.get("state") != "online":
            continue
        server_name = str(server.get("name") or "").strip()
        tools = server.get("tools", [])
        if not server_name or not isinstance(tools, list):
            continue

        for tool in tools:
            if not isinstance(tool, dict):
                continue
            original_name = str(tool.get("name") or "").strip()
            if not original_name:
                continue

            public_name = f"{server_name}__{original_name}"
            safe_name = _FUNCTION_NAME_RE.sub("_", public_name)[:64]
            if not safe_name or safe_name in used:
                # Deterministic fallback keeps the name stable across requests.
                suffix = uuid.uuid5(uuid.NAMESPACE_URL, public_name).hex
                safe_name = ("mcp_" + suffix)[:64]
                counter = 1
                while safe_name in used:
                    tail = f"_{counter}"
                    safe_name = ("mcp_" + suffix[:64 - 4 - len(tail)] + tail)[:64]
                    counter += 1

            used.add(safe_name)
            raw_schema = tool.get("inputSchema")
            schema = _safe_schema(raw_schema if isinstance(raw_schema, dict) else {})
            available.append({
                "type": "function",
                "function": {
                    "name": safe_name,
                    "description": str(tool.get("description") or "")[:1000],
                    "parameters": schema,
                },
            })
            lookup[safe_name] = (server_name, original_name)
            title = _tool_title(tool)
            if title:
                titles[(server_name, original_name)] = title

    _ACTIVE.titles = titles
    return available, lookup


# ---------- Tool pick: send a small core list, add a tool group when the chat needs it ----------
# The full list was 62 tools and 31 k chars (about 7,800 tokens) in every request. A local model read
# it for 7 to 14 s before the first token. A group is sent when (1) one of the last user messages names
# it, (2) the chat used one of its tools before, (3) the user set its server to "on", or (4) the model
# asks for it with atlas_load_tools or calls one of its tools by name.
# A server with no group here is sent in full, as before: a user's own MCP server, and atlas_library
# (book_tools.py, 3 small tools, only there when the library has books: a question about an imported
# book does not say "book").
LOAD_TOOL = "atlas_load_tools"
_COMMANDER = "atlas-commander"
CORE_TOOLS = frozenset((_COMMANDER, name) for name in (
    "search_files", "find_files", "list_workspace_files", "read_workspace_file",
    "write_file", "patch_file", "replace_in_file", "web_search", "git_status", "git_diff",
))
# Second names of core tools (older prompts use them). Never sent on their own, still callable by name.
_ALIAS_TOOLS = frozenset(("atlas_list_files", "atlas_read_file", "write_project_file"))
# group: (what it does, shown to the model in atlas_load_tools; words in a user message that switch it on)
# A wrong match only costs prompt size. A missed match costs one atlas_load_tools round.
TOOL_GROUPS = {
    "books": ("find, read and download books",
              r"\b(?:e?books?|epub|chapters?|library|novels?|gutenberg)\b"),
    "atlas": ("Atlas chats, swarm runs, archive, project status, file hash check",
              r"\b(?:atlas|conversations?|chat history|(?:old|earlier|other|past|my) chats|swarms?|hyperswarm"
              r"|archived?|unarchive|project status|sha-?256|hash)\b"),
    "browser": ("open web pages, click, type, read text, screenshot",
                r"\b(?:browser?|browsing|websites?|web ?pages?|urls?|click|screenshots?|navigate|log ?in|sign ?in)\b"
                r"|https?://|\bwww\."),
    "github": ("GitHub repos, issues, pull requests, files, branches",
               r"\b(?:github|pull requests?|prs?|repos?|repositor(?:y|ies)|issue #?\d+"
               r"|(?:open|create|list|file|close|new) (?:an? |the |all |my )?issues?)\b"),
    "gmail": ("read Gmail, save drafts", r"\b(?:e-?mails?|gmail|mail|inbox|drafts?)\b"),
    "test_suite": ("Test Suite and bug tiles",
                   r"\b(?:test suite|test board|bug tiles?|bug reports?|log (?:a|an|this|the) bug|checklists?)\b"),
    "swarm_workspace": ("files saved by swarm runs", r"\b(?:swarms?|hyperswarm)\b"),
    "brain": ("notes, knowledge search, devlog, ideas, task locks, dead-code check",
              r"\b(?:brain|notes?|vault|obsidian|devlog|idea stream|log (?:an|this|the|my) idea|inbox|knowledge"
              r"|task locks?|claim (?:a|the|this) task|dead code|unused code)\b"),
    "quality_board": ("Quality Kanban tiles, peer review, model benchmarks",
                      r"\b(?:kanban|quality board|tiles?|benchmarks?|leaderboard|peer review)\b"),
    "code_map": ("map an unfamiliar repo or folder, keep notes on it, limit work to a task scope",
                 r"\b(?:repo|repos|repository|code ?base|projects?|folders?|director(?:y|ies)|map|scope"
                 r"|refactor|architecture|structure)\b"),
    "run_checks": ("run tests, builds and installs (run_command)",
                   r"\b(?:run|runs|running|re-?run|tests?|pytest|unittest|install|build|compile|lint|npm|cargo|tsc|pip)\b"),
}
_COMMANDER_GROUPS = {"repo_map": "code_map", "repo_note": "code_map", "set_task_scope": "code_map",
                     "clear_task_scope": "code_map", "run_command": "run_checks"}
_GROUP_RE = {group: re.compile(words, re.I) for group, (_, words) in TOOL_GROUPS.items()}


def tool_group(server_name, tool_name):
    """Group of a tool. None means: always sent (a core tool, or a server Atlas has no group for)."""
    if server_name == _COMMANDER:
        if (server_name, tool_name) in CORE_TOOLS:
            return None
        if tool_name in _ALIAS_TOOLS:
            return "aliases"
        if tool_name in _COMMANDER_GROUPS:
            return _COMMANDER_GROUPS[tool_name]
        return "books" if str(tool_name).startswith("book_") else "atlas"
    return server_name if server_name in TOOL_GROUPS else None


def _recent_text(messages, role="user", count=3):
    """Lower-case text of the last `count` messages of a role (a short follow-up keeps the group of the question)."""
    parts = []
    for message in reversed(messages or []):
        if not isinstance(message, dict) or message.get("role") != role:
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(str(item.get("text", "")) for item in content
                               if isinstance(item, dict) and item.get("type") == "text")
        parts.append(str(content or "")[:8000])
        if len(parts) >= count:
            break
    return "\n".join(parts).lower()


def _server_mode(modes, server_name):
    mode = str((modes or {}).get(server_name) or "auto").strip().lower() if isinstance(modes, dict) else "auto"
    return mode if mode in ("on", "off") else "auto"


def pick_tools(available, lookup, messages, modes=None, used=None):
    """Split the full tool list for one request. Returns (sent, deferred, lookup).

    sent: definitions for the first model call, in the original order.
    deferred: {group: [definitions]} not sent yet. The model can still load them.
    lookup: the name map without the tools of servers the user set to "off". Those cannot be called.
    modes: {server name: "auto" | "on" | "off"} from the chat. used: [{"server", "tool"}] of earlier replies."""
    text = _recent_text(messages)
    wanted = {group for group, pattern in _GROUP_RE.items() if pattern.search(text)}
    named = text + " " + _recent_text(messages, "system")  # a bot prompt can name a tool: exact names only
    for item in (used if isinstance(used, list) else [])[:200]:
        if isinstance(item, dict):
            group = tool_group(str(item.get("server") or ""), str(item.get("tool") or ""))
            if group:
                wanted.add(group)
    rows = []
    for definition in available:
        name = definition["function"]["name"]
        server_name, tool_name = lookup[name]
        mode = _server_mode(modes, server_name)
        if mode == "off":
            continue
        group = None if mode == "on" else tool_group(server_name, tool_name)
        if group and tool_name.lower() in named:
            wanted.add(group)
        rows.append((definition, name, group))
    sent, deferred, kept = [], {}, {}
    for definition, name, group in rows:
        kept[name] = lookup[name]
        if group is None or group in wanted:
            sent.append(definition)
        else:
            deferred.setdefault(group, []).append(definition)
    return sent, deferred, kept


def _load_tool_definition(deferred):
    """The one small tool that lets the model load a deferred group."""
    names = [group for group in deferred if group in TOOL_GROUPS]
    groups = "; ".join(f"{group} = {TOOL_GROUPS[group][0]}" for group in names)
    return {"type": "function", "function": {
        "name": LOAD_TOOL,
        "description": ("Load more tools into this chat. Call it first when the task needs a tool that is not "
                        "in your list. Then call the new tool. Groups: " + groups + "."),
        "parameters": {"type": "object", "properties": {"group": {"type": "string", "enum": names}},
                       "required": ["group"]},
    }}


def tools_chars(tools):
    """Size of a tool list as it is sent (same count as chat_timing.breakdown)."""
    return len(json.dumps(tools or [], separators=(",", ":")))


TOOLS_IGNORED_NOTE = (
    "This model never saw the tool list: its chat template does not support tools, so it cannot run tools "
    "or ask for approval here. When it says it will do something, nothing was done. Pick a model that supports "
    "tools (coder, assist or tasks) for tool work.")


def prompt_total(completion):
    """Prompt tokens the model read in one call (new plus cached), or 0 when the server did not say."""
    comp = completion if isinstance(completion, dict) else {}
    timings = comp.get("timings") if isinstance(comp.get("timings"), dict) else {}
    usage = comp.get("usage") if isinstance(comp.get("usage"), dict) else {}
    try:
        if isinstance(timings.get("prompt_n"), (int, float)):
            return int(timings["prompt_n"]) + int(timings.get("cache_n") or 0)
        return int(usage.get("prompt_tokens") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def tools_ignored(prompt_tokens, messages, tools):
    """True when a local prompt is too small to hold the tool list that was sent.

    A llama.cpp chat template that has no tool support (some DeepSeek builds) silently leaves the tools
    out: the model then answers in plain text and no approval card can ever appear. Measured on the
    PC (chat-timing.jsonl): models that take tools read at least 1.2x (message chars + half the tool
    chars) / 6 tokens, the DeepSeek builds that drop them read 0.5x to 0.7x.
    """
    size = tools_chars(tools)
    if size < 3000 or prompt_tokens <= 0:
        return False
    text = sum(len(_content_text(m)) for m in messages if isinstance(m, dict))
    return prompt_tokens < (text + size / 2) / 6


def _content_text(message):
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return "\n".join(part for part in parts if part).strip()
    return ""


def _strip_private_reasoning(completion):
    if not isinstance(completion, dict):
        return completion
    choices = completion.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict) and isinstance(choice.get("message"), dict):
                choice["message"].pop("reasoning_content", None)
    return completion


def _ensure_text_only(completion, fallback):
    """Never return a final response that still contains unexecuted tool calls."""
    choices = completion.get("choices") if isinstance(completion, dict) else None
    if not isinstance(choices, list) or not choices:
        completion = dict(completion) if isinstance(completion, dict) else {}
        choices = [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": fallback}}]
        completion["choices"] = choices
    choice = choices[0] if isinstance(choices[0], dict) else {}
    message = choice.get("message")
    if not isinstance(message, dict):
        message = {"role": "assistant", "content": fallback}
    else:
        message = dict(message)
    message.pop("tool_calls", None)
    message.pop("function_call", None)
    message.pop("reasoning_content", None)
    if not _content_text(message):
        message["content"] = fallback
    choice["message"] = message
    choice["finish_reason"] = "stop"
    choices[0] = choice
    completion["choices"] = choices
    return completion


def normalize_system_messages(messages):
    """Return a copy of messages with ALL system content merged into ONE leading system message.

    Strict chat templates (Qwen and others, served through llama-swap) raise
    "System message must be at the beginning" if a system message is not first or
    if there is more than one. Every place that injects system text calls this last.
    """
    system_parts, rest = [], []
    for item in messages:
        if isinstance(item, dict) and item.get("role") == "system":
            system_parts.append(item.get("content"))
        else:
            rest.append(item)
    if not system_parts:
        return list(messages)
    if all(isinstance(part, str) or part is None for part in system_parts):
        merged = "\n\n".join(part for part in system_parts if part)
    else:
        merged = []
        for part in system_parts:
            if isinstance(part, list):
                merged.extend(part)
            elif part:
                merged.append({"type": "text", "text": str(part)})
    return [{"role": "system", "content": merged}] + rest


def _finalize_empty_answer(request, messages, completion, choices, events, host, port, on_delta=None, complete=None):
    """Make one bounded text-only retry if the model returned no user-facing text.

    complete(payload), when given, makes the retry call in place of the local server at host:port.
    """
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message")
    if not isinstance(message, dict):
        message = {}
    if _content_text(message):
        return _strip_private_reasoning(completion), events
    if message.get("tool_calls"):
        return _ensure_text_only(completion, "Execution stopped before a user-facing answer was produced."), events

    clean_messages = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        if item.get("role") == "assistant" and not item.get("tool_calls") and not _content_text(item):
            continue
        clean_messages.append({key: value for key, value in item.items() if key != "reasoning_content"})

    # Sent as a user turn, not "system": strict chat templates (Qwen etc.) raise
    # "System message must be at the beginning" for a system message after turn 0.
    clean_messages.append({
        "role": "user",
        "content": (
            "Produce the user-facing final answer now. Do not call tools. "
            "Do not reveal private reasoning. Summarize only the conversation and tool results."
        ),
    })
    retry = dict(request)
    retry.pop("tools", None)
    retry.pop("tool_choice", None)
    retry["stream"] = False
    retry["messages"] = clean_messages
    try:
        requested_tokens = int(retry.get("max_tokens") or 2048)
    except (TypeError, ValueError, OverflowError):
        requested_tokens = 2048
    retry["chat_template_kwargs"] = {**(retry.get("chat_template_kwargs") or {}), "enable_thinking": False}
    retry["max_tokens"] = max(1024, min(requested_tokens, 4096))  # thinking is off for this retry

    if complete is not None:
        recovered = complete(retry)
    else:
        recovered = _complete_streaming(host, port, retry, on_delta) if on_delta is not None else _complete(host, port, retry)
    return _ensure_text_only(
        recovered,
        "The model used its whole token budget on hidden reasoning and gave no answer, even after a retry with thinking off. Send the message again, or ask a shorter question.",
    ), events


def _tool_call_id(call, used_ids):
    candidate = str(call.get("id") or "").strip()
    if not candidate or candidate in used_ids:
        candidate = "call_atlas_" + uuid.uuid4().hex
        while candidate in used_ids:
            candidate = "call_atlas_" + uuid.uuid4().hex
        call["id"] = candidate
    used_ids.add(candidate)
    return candidate


_USAGE = threading.local()


def _complete(host, port, request):
    """_post_completion plus a running total of usage over all tool rounds of this request."""
    completion = _with_restart(host, port, lambda: _post_completion(host, port, request), handles=gpu_out_of_memory)
    usage = completion.get("usage") if isinstance(completion, dict) else None
    total = getattr(_USAGE, "total", None)
    if isinstance(usage, dict) and total is not None:
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(usage.get(key), (int, float)):
                total[key] = total.get(key, 0) + int(usage[key])
        total["rounds"] = total.get("rounds", 0) + 1
    return completion


def first_token_timeout():
    """Seconds to wait for the model server to start answering. A cold model load takes about 2 minutes."""
    try:
        return max(30.0, float(os.environ.get("ATLAS_FIRST_TOKEN_TIMEOUT", "300")))
    except ValueError:
        return 300.0


def thinking_enabled(request):
    kw = request.get("chat_template_kwargs")
    return not (isinstance(kw, dict) and kw.get("enable_thinking") is False)


def token_budget(request, requested, cap):
    """max_tokens for a request. A thinking model spends tokens on hidden reasoning before the answer,
    so a small budget (the UI sends 2048) ends with reasoning only and no answer. Give thinking a larger floor."""
    floor = 8192 if thinking_enabled(request) else 1024
    return max(floor, min(requested, cap))


def _forward_reasoning(delta):
    """Hand one streamed reasoning piece to the caller's on_reasoning (Live sidebar "Thinking" tab, or chat work block).

    The text is for display only. It is not added to the completion, so it never reaches the chat
    history or a later request. A failing callback never breaks the stream.
    """
    callback = getattr(_ACTIVE, "on_reasoning", None)
    if not callable(callback):
        return
    piece = reply_insights.reasoning_piece(delta)
    if piece:
        try:
            callback(piece)
        except Exception:
            pass


def _tool_title(tool):
    """Plain-language row title for a tool: its MCP title, or a short first sentence of its description."""
    annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
    for candidate in (tool.get("title"), annotations.get("title")):
        if isinstance(candidate, str) and candidate.strip():
            return " ".join(candidate.split())[:80]
    text = " ".join(str(tool.get("description") or "").split())
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0].rstrip(".!?: ")
    return first if 3 <= len(first) <= 72 else ""


def _stream_completion(host, port, request, on_delta=None):
    """Stream an OpenAI-compatible completion from upstream.

    Forwards each content delta to on_delta(text) as it arrives so the UI can show
    tokens live instead of waiting for the whole generation. Returns a completion dict
    shaped exactly like _post() (choices[0].message with content and/or tool_calls, plus
    usage/timings when the server sends them). Falls back to the proven non-streaming
    _post() when the stream cannot start, or fails before a single token was emitted.
    """
    req = dict(request)
    req["stream"] = True
    opts = req.get("stream_options") if isinstance(req.get("stream_options"), dict) else {}
    req["stream_options"] = {**opts, "include_usage": True}
    tok = _token()
    try:
        conn = http.client.HTTPConnection(host, port, timeout=first_token_timeout())
        if tok is not None:
            tok.attach(conn)
        body = json.dumps(req, ensure_ascii=False).encode("utf-8")
        conn.request(
            "POST", "/v1/chat/completions", body=body,
            headers=compute_peers.headers_for(host, port, {"Content-Type": "application/json", "Accept": "text/event-stream"}),
        )
        response = conn.getresponse()
        if getattr(conn, "sock", None) is not None:
            conn.sock.settimeout(900)  # the first-token limit is over; later gaps may be long
    except TimeoutError as exc:
        conn.close()
        if tok is not None:
            tok.check()
        raise RuntimeError(
            f"No first token from the model after {first_token_timeout():.0f} s. The model server may be stuck "
            "(model load, or an earlier request holding the only slot). Nothing was lost: send the message again. "
            "See logs\\llama-swap.log in the Atlas data folder.") from exc
    except (OSError, http.client.HTTPException):
        if tok is not None:
            tok.check()
        # Could not even open the stream: use the proven non-streaming transport.
        return _post(host, port, {**request, "stream": False})

    emitted = False
    try:
        if not 200 <= response.status < 300:
            raw = response.read().decode("utf-8", "replace")
            raise RuntimeError(f"llama-swap upstream HTTP {response.status}: {raw[:4000]}")

        ctype = (response.getheader("Content-Type") or "").lower()
        if "text/event-stream" not in ctype:
            # Upstream ignored stream=true (some peers / proxies answer with one JSON body):
            # parse it as a normal completion and surface the whole answer as a single delta.
            raw = response.read().decode("utf-8", "replace")
            try:
                completion = json.loads(raw)
            except (ValueError, TypeError) as exc:
                raise RuntimeError(f"Upstream returned invalid JSON: {raw[:1000]}") from exc
            if not isinstance(completion, dict):
                raise RuntimeError("Upstream returned a non-object completion")
            if callable(on_delta):
                choices = completion.get("choices")
                choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
                text = _content_text(choice.get("message")) if isinstance(choice.get("message"), dict) else ""
                if text:
                    try:
                        on_delta(text)
                    except Exception:
                        pass
            return completion

        content_parts = []
        reasoning_chars = 0
        tool_calls = {}
        finish_reason = None
        usage = None
        timings = None
        meta = {"id": None, "model": None, "created": None}
        buf = ""
        guard = output_guard.Guard(request.get("messages"))
        while not guard.reason:
            chunk = response.read1(8192) if hasattr(response, "read1") else response.read(8192)
            if tok is not None:
                tok.check()
            if not chunk:
                break
            buf += chunk.decode("utf-8", "replace")
            while "\n" in buf and not guard.reason:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    continue
                try:
                    j = json.loads(data)
                except (ValueError, TypeError):
                    continue
                if not isinstance(j, dict):
                    continue
                if j.get("error"):  # llama-swap / llama-server reports a failure inside the stream
                    err = j["error"]
                    text = err.get("message") if isinstance(err, dict) else err
                    raise RuntimeError(f"llama-swap upstream error: {str(text)[:500]}")
                for key in ("id", "model", "created"):
                    if j.get(key) and not meta[key]:
                        meta[key] = j.get(key)
                if isinstance(j.get("usage"), dict):
                    usage = j["usage"]
                if isinstance(j.get("timings"), dict):
                    timings = j["timings"]
                choices = j.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                ch0 = choices[0] if isinstance(choices[0], dict) else {}
                if ch0.get("finish_reason"):
                    finish_reason = ch0["finish_reason"]
                delta = ch0.get("delta") if isinstance(ch0.get("delta"), dict) else {}
                if isinstance(delta.get("reasoning_content"), str):
                    reasoning_chars += len(delta["reasoning_content"])
                _forward_reasoning(delta)
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    content_parts.append(piece)
                    if callable(on_delta):
                        on_delta(piece)
                        emitted = True
                dtc = delta.get("tool_calls")
                if isinstance(dtc, list):
                    for tc in dtc:
                        if not isinstance(tc, dict):
                            continue
                        slot = tool_calls.setdefault(
                            tc.get("index", 0),
                            {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        if tc.get("type"):
                            slot["type"] = tc["type"]
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        if fn.get("name"):
                            slot["function"]["name"] = fn["name"]
                        if isinstance(fn.get("arguments"), str):
                            slot["function"]["arguments"] += fn["arguments"]
                output_guard.feed_delta(guard, delta)  # a trip ends both loops; the finally closes the stream
    except RuntimeError:
        raise  # a real upstream error (non-2xx); surface it like _post() does
    except Exception:
        if tok is not None and tok.is_set():
            raise Cancelled("client disconnected")
        if emitted:
            raise  # mid-stream failure after tokens were shown: do not silently restart
        return _post(host, port, {**request, "stream": False})
    finally:
        conn.close()

    if guard.reason:
        # Closing the connection above stopped llama-server. Broken output must not run a tool.
        if callable(on_delta):
            on_delta("\n\n" + output_guard.NOTICES[guard.reason])
        content_parts, tool_calls, finish_reason = [guard.final_content()], {}, "stop"

    if not content_parts and not tool_calls and not reasoning_chars and not usage and not timings and not finish_reason:
        # The stream ended with nothing: no text, no tool call, no usage. Typical when llama-server exits
        # or llama-swap drops the request while the model loads. Never show this as a finished empty reply.
        raise RuntimeError("The model server closed the stream with no answer (the model may have failed to load "
                           "or crashed). See logs\\llama-swap.log in the Atlas data folder, then try again.")
    message = {"role": "assistant", "content": "".join(content_parts)}
    if tool_calls:
        message["tool_calls"] = [tool_calls[k] for k in sorted(tool_calls.keys())]
        message["content"] = "".join(content_parts) or None
    completion = {
        "id": meta["id"] or "chatcmpl-atlas",
        "object": "chat.completion",
        "created": meta["created"] or int(time.time()),
        "model": meta["model"] or req.get("model") or "atlas",
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason or ("tool_calls" if tool_calls else "stop"),
        }],
    }
    if isinstance(usage, dict):
        completion["usage"] = usage
    if isinstance(timings, dict):
        completion["timings"] = timings
    if reasoning_chars:
        completion["atlas_reasoning_chars"] = reasoning_chars  # diagnostics only: thinking text that never reaches the chat
    if guard.reason:
        completion["atlas_guard"] = guard.reason
    return completion


_RECOVER_LAST = [0.0]
# The Atlas web app (a separate program, port 5000) starts its own llama-server on port 8083 with
# "--alias atlas-web" on its command line. That server is not ours: it is never stopped from here,
# also not when its parent is gone. build-release.ps1, sync-live.ps1 and bench.ps1 use the same test.
# A llama-server whose command line Windows does not give may be that one, so it is never stopped either.
_OTHER_APP_PATTERN = "^(?:[^\\x22]|\\x22[^\\x22]*\\x22)*?\\s--alias\\s+(?:atlas-web|\\x22atlas-web\\x22)(?!\\S)"
_REAP_PS = ("$ids=(Get-Process).Id; Get-CimInstance Win32_Process -Filter \"Name='llama-server.exe'\" | "
            "Where-Object { ($ids -notcontains $_.ParentProcessId) -and $_.CommandLine -and ($_.CommandLine -cnotmatch '"
            + _OTHER_APP_PATTERN + "') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }")


def reap_orphan_llama_servers():
    """Windows only: stop llama-server.exe processes whose parent (llama-swap) is gone. They hold the port and
    the VRAM, and the next model start then fails. Returns the list of stopped process ids.
    A llama-server of the Atlas web app ("--alias atlas-web") is left alone, and so is one whose command
    line cannot be read."""
    if os.name != "nt" or os.environ.get("ATLAS_NO_REAP") == "1":
        return []
    import subprocess
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _REAP_PS],
                             capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        return []
    return [int(x) for x in out.split() if x.isdigit()]


_RESTART_FIXES = re.compile(
    r"closed the stream|exited prematurely|bad gateway|http 50[234]|50[234] upstream|outofdevicememory")


def gpu_out_of_memory(error) -> bool:
    """llama-server's Vulkan error. The process stays alive afterwards and may never answer again."""
    return "outofdevicememory" in str(error).lower()


def recover_model_server(host, port, reason=""):
    """After a failed model start or a graphics memory error: unload through llama-swap and stop orphan
    llama-server processes. Returns True when a retry is worth trying, at most once per 15 s.
    A graphics memory error always unloads, so the next message never meets the broken process."""
    if not _RESTART_FIXES.search(str(reason).lower()) or host not in ("127.0.0.1", "localhost", "::1"):
        return False
    retry = time.time() - _RECOVER_LAST[0] >= 15
    if not retry and not gpu_out_of_memory(reason):
        return False
    _RECOVER_LAST[0] = time.time()
    try:
        c = http.client.HTTPConnection(host, port, timeout=10)
        c.request("GET", "/unload")  # llama-swap has no POST /unload
        c.getresponse().read()
        c.close()
    except Exception:
        pass
    reap_orphan_llama_servers()
    time.sleep(2)
    return retry


def _with_restart(host, port, attempt, handles=lambda error: True, may_retry=lambda: True):
    """Run attempt(). After an error that a model restart fixes, restart and run it once more.
    The second failure also restarts after a graphics memory error."""
    for last in (False, True):
        try:
            return attempt()
        except RuntimeError as error:
            token = getattr(_ACTIVE, "cancel", None)
            if (token is not None and token.is_set()) or not handles(error):
                raise
            if last and not gpu_out_of_memory(error):
                raise
            if not recover_model_server(host, port, str(error)) or last or not may_retry():
                raise


def _complete_streaming(host, port, request, on_delta):
    """Streaming sibling of _complete(): forwards content deltas and keeps the usage total."""
    shown = []

    def forward(piece):
        shown.append(True)
        on_delta(piece)

    # A failed model start or a graphics memory error: restart the model, so the user does not have to
    # stop llama-server by hand. Retry only while no text is on screen, or the reply would repeat.
    completion = _with_restart(
        host, port,
        lambda: _stream_completion(host, port, request, on_delta=forward if callable(on_delta) else on_delta),
        may_retry=lambda: not shown)
    usage = completion.get("usage") if isinstance(completion, dict) else None
    total = getattr(_USAGE, "total", None)
    if isinstance(usage, dict) and total is not None:
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(usage.get(key), (int, float)):
                total[key] = total.get(key, 0) + int(usage[key])
        total["rounds"] = total.get("rounds", 0) + 1
    return completion


def _summarize_result(result, limit=1200):
    """Return a compact, UI-safe stdout/stderr/result preview string."""
    if result is None:
        return ""
    if isinstance(result, str):
        text = result.strip()
    elif isinstance(result, dict):
        parts = []
        if isinstance(result.get("stdout"), str) and result["stdout"].strip():
            parts.append("stdout:\n" + result["stdout"].strip())
        if isinstance(result.get("stderr"), str) and result["stderr"].strip():
            parts.append("stderr:\n" + result["stderr"].strip())
        if parts:
            text = "\n".join(parts)
        elif isinstance(result.get("content"), list):
            chunks = []
            for item in result["content"]:
                if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                    chunks.append(item["text"].strip())
                elif isinstance(item, str) and item.strip():
                    chunks.append(item.strip())
            text = "\n".join(chunks) if chunks else json.dumps(result, ensure_ascii=False, default=str)
        else:
            text = json.dumps(result, ensure_ascii=False, default=str)
    else:
        try:
            text = json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(result)
    if len(text) > limit:
        return text[:limit - 1] + "…"
    return text


def summarize_tool_events(events, titles=None):
    """Return a UI-safe compact list of executed/running tool calls for the live Action History card."""
    out = []
    now = time.time()
    if titles is None:
        titles = getattr(_ACTIVE, "titles", None)
    titles = titles if isinstance(titles, dict) else {}
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        dur = ev.get("duration_ms")
        if dur is None:
            dur = ev.get("adapter_duration_ms")
        started_at = ev.get("started_at")
        if isinstance(dur, (int, float)):
            dur_val = round(float(dur), 1)
            elapsed_val = dur_val
        else:
            dur_val = None
            elapsed_val = (
                round(max(0.0, (now - float(started_at)) * 1000.0), 1)
                if isinstance(started_at, (int, float)) else None
            )
        result_preview = ev.get("result_preview")
        if result_preview is None and "result" in ev:
            result_preview = _summarize_result(ev.get("result"))
        row_out = {
            "tool": str(ev.get("tool") or "tool")[:120],
            "server": str(ev.get("server") or "")[:80],
            "status": str(ev.get("status") or "UNKNOWN")[:40],
            "round": int(ev["round"]) if isinstance(ev.get("round"), int) else None,
            "started_at": round(float(started_at), 3) if isinstance(started_at, (int, float)) else None,
            "duration_ms": dur_val,
            "elapsed_ms": elapsed_val,
            "args_preview": str(ev.get("args_preview") or "")[:400],
            "result_preview": str(result_preview or "")[:1200] or None,
            "error": str(ev.get("error") or "")[:600] or None,
            "trace_id": str(ev.get("trace_id") or ev.get("call_id") or "")[:64] or None,
            # Strict bool so the client's `=== true` matches only a real backend skip, not a stray truthy value.
            "duplicate_suppressed": ev.get("duplicate_suppressed") is True,
        }
        title = titles.get((str(ev.get("server") or ""), str(ev.get("tool") or "")))
        if title:
            row_out["title"] = title
        if isinstance(ev.get("file_diff"), dict):
            row_out["file_diff"] = ev["file_diff"]
        out.append(row_out)
    return out


def has_live_tools(monitor, request=None):
    """Return True when at least one live MCP tool is available for this request."""
    existing = (request or {}).get("tools") or []
    if not isinstance(existing, list):
        existing = []
    reserved_names = {
        item.get("function", {}).get("name")
        for item in existing
        if isinstance(item, dict) and isinstance(item.get("function"), dict)
        and isinstance(item.get("function", {}).get("name"), str)
    }
    available, lookup = _tool_definitions(monitor, reserved_names)
    _ACTIVE.titles = None  # row titles belong to a running tool loop only
    modes = (request or {}).get("atlas_tool_modes")
    # A chat with every server switched "off" has no live tools: it takes the plain chat path.
    return any(_server_mode(modes, lookup[item["function"]["name"]][0]) != "off" for item in available)


def run_tool_loop(request, monitor, record, host, port, max_rounds=5, tool_timeout=60, on_event=None, on_delta=None,
                  cancel=None, trace_id=None, complete_fn=None, on_reasoning=None):
    """Bounded tool loop. The final completion carries atlas_usage_total and atlas_tool_events.

    When on_delta is given, the model's answer is produced with a streaming upstream call
    and each content token is forwarded to on_delta(text) as it arrives. on_reasoning(text) gets
    the raw reasoning pieces of those streamed calls, for display only.
    """
    _USAGE.total = {}
    _ACTIVE.cancel, _ACTIVE.trace_id = cancel, trace_id
    _ACTIVE.on_reasoning, _ACTIVE.titles = on_reasoning, None
    titles = None
    try:
        completion, events = _run_tool_loop(
            request, monitor, record, host, port, max_rounds, tool_timeout, on_event=on_event, on_delta=on_delta,
            complete_fn=complete_fn
        )
    finally:
        total, _USAGE.total = _USAGE.total, None
        titles = getattr(_ACTIVE, "titles", None)
        _ACTIVE.cancel = _ACTIVE.trace_id = _ACTIVE.on_reasoning = _ACTIVE.titles = None
    if isinstance(completion, dict) and total:
        completion["atlas_usage_total"] = total
    if isinstance(completion, dict) and events:
        completion["atlas_tool_events"] = summarize_tool_events(events, titles)
    return completion, events


def _room_track(ctx, items, tool, arguments, event, args_preview):
    """Remember the bot's room after a good room_post; collect its write steps as proof lines."""
    ok = str(event.get("status") or "").upper() not in ("FAILED", "DENIED")
    if tool == "room_post":
        if ok and isinstance(arguments, dict) and arguments.get("room"):
            ctx["room"], ctx["from"] = arguments.get("room"), arguments.get("from") or ctx.get("from")
        return
    if ctx.get("room") and tool_tier(tool) == "write":
        import swarm_room
        items.append(swarm_room.proof_item(tool, event, args_preview or ""))


def _room_flush(ctx, items):
    if ctx.get("room") and items:
        import swarm_room
        swarm_room.autopost(None, ctx, items)


def _run_tool_loop(request, monitor, record, host, port, max_rounds=5, tool_timeout=60, on_event=None, on_delta=None, complete_fn=None):
    def _do_complete(payload):
        # Stream the model call when the caller wants live tokens; the non-streaming
        # path (on_delta=None) stays byte-for-byte identical and keeps using _post_completion.
        tok = _token()
        if tok is not None:
            tok.check()
        t0, first, loaded = time.time(), [None], (True if complete_fn is not None else _is_loaded(host, port, payload.get("model")))

        def timed_delta(piece):
            if first[0] is None:
                first[0] = time.time()
            return on_delta(piece)

        completion, err = None, None
        try:
            if complete_fn is not None:
                completion = complete_fn(payload)
                usage = completion.get("usage") if isinstance(completion, dict) else None
                total = getattr(_USAGE, "total", None)
                if isinstance(usage, dict) and total is not None:
                    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                        if isinstance(usage.get(key), (int, float)):
                            total[key] = total.get(key, 0) + int(usage[key])
                    total["rounds"] = total.get("rounds", 0) + 1
            elif on_delta is not None:
                completion = _complete_streaming(host, port, payload, timed_delta)
            else:
                completion = _complete(host, port, payload)
            return completion
        except Exception as exc:
            err = f"error:{type(exc).__name__}:{str(exc)[:120]}"
            raise
        finally:
            t1 = time.time()
            chat_timing.write(chat_timing.entry(
                getattr(_ACTIVE, "trace_id", None), payload.get("model"), t0,
                first[0] or (t1 if on_delta is None else None), t1, completion, loaded,
                "cancelled" if (tok is not None and tok.is_set()) else err, chat_timing.breakdown(payload)))

    # With complete_fn (a cloud chat) every model call goes through it: none may reach the local server.
    cloud_complete = _do_complete if complete_fn is not None else None

    req = dict(request)
    req.pop("stream_options", None)
    req.pop("atlas_conversation_id", None)
    req.pop("atlas_live_harness", None)
    tool_modes, used_tools = req.pop("atlas_tool_modes", None), req.pop("atlas_used_tools", None)
    tool_pick_on = req.pop("atlas_tool_pick", True) is not False
    messages = list(req.get("messages") or [])
    events = []
    # Swarm Room: once the bot posts in a room (or the request names one), its write steps are posted
    # there by Atlas, one 'progress' message per round. No model tokens are spent on it.
    room_ctx = dict(request.get("atlas_room") or {}) if isinstance(request.get("atlas_room"), dict) else {}
    room_items = []
    if not messages or any(not isinstance(item, dict) for item in messages):
        raise ValueError("Chat completion requires a non-empty messages array of objects")
    messages = normalize_system_messages(messages)
    req["messages"] = messages

    existing = req.get("tools") or []
    if not isinstance(existing, list):
        existing = []
    reserved_names = {
        item.get("function", {}).get("name")
        for item in existing
        if isinstance(item, dict) and isinstance(item.get("function"), dict)
        and isinstance(item.get("function", {}).get("name"), str)
    }
    available, lookup = _tool_definitions(monitor, reserved_names | {LOAD_TOOL})
    tool_order = {item["function"]["name"]: index for index, item in enumerate(available)}
    deferred = {}
    if tool_pick_on:
        available, deferred, lookup = pick_tools(available, lookup, messages, tool_modes, used_tools)
    elif isinstance(tool_modes, dict):  # auto pick is off: "off" servers are still left out
        available, _, lookup = pick_tools(
            available, lookup, messages,
            {name: ("off" if _server_mode(tool_modes, name) == "off" else "on") for name, _tool in lookup.values()})
    if not available and not deferred:
        raise NoLiveTools("No live MCP tools are available")

    def _sent_tools():
        can_load = any(group in TOOL_GROUPS for group in deferred) and LOAD_TOOL not in reserved_names
        extra = [_load_tool_definition(deferred)] if can_load else []
        return existing + available + extra

    def _load_group(group):
        """Move a deferred group into the list the next model call gets. Returns the new tool names."""
        added = deferred.pop(group, [])
        available.extend(added)
        available.sort(key=lambda item: tool_order.get(item["function"]["name"], 0))
        req["tools"] = _sent_tools()
        return [item["function"]["name"] for item in added]

    req["stream"] = False
    try:
        requested_tokens = int(req.get("max_tokens") or 2048)
    except (TypeError, ValueError, OverflowError):
        requested_tokens = 2048
    req["max_tokens"] = token_budget(req, requested_tokens, 16384)
    if complete_fn is None:  # a llama-server field; cloud providers reject unknown ones
        output_guard.cap_thinking(req)
    req["messages"] = messages
    req["tools"] = _sent_tools()
    req["tool_choice"] = "auto"

    try:
        round_limit = max(1, min(12, int(max_rounds)))
    except (TypeError, ValueError, OverflowError):
        round_limit = 5
    try:
        timeout = max(1, min(120, int(tool_timeout)))
    except (TypeError, ValueError, OverflowError):
        timeout = 60

    attempted_operations = set()
    read_operations = set()  # the reads among them: they may run again after a change
    repeats_in_a_row = 0     # suppressed duplicate calls since the last call that ran
    poll_repeats = {}

    def _poll_again(target, key):
        """True when this repeat of a call may run. A status read on GitHub may repeat with the same arguments,
        because its answer changes with time and "call github_wait_for_review again" is that tool's own contract.
        Without this a bot cannot wait for a review inside one reply. The round limit still ends the loop."""
        if target[0] != GITHUB_SERVER or target[1] not in POLL_TOOLS or poll_repeats.get(key, 0) >= POLL_REPEAT_LIMIT:
            return False
        poll_repeats[key] = poll_repeats.get(key, 0) + 1
        return True
    live_reply_key = uuid.uuid4().hex[:8]  # one per reply, part of every live task id of this reply
    stop_reason = "The MCP tool-round limit was reached."
    for _round_no in range(round_limit):
        completion = _do_complete({**req, "messages": list(messages)})
        choices = completion.get("choices") if isinstance(completion, dict) else None
        if not isinstance(choices, list) or not choices:
            raise RuntimeError("Upstream returned no completion choices")
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message")
        if not isinstance(message, dict):
            raise RuntimeError("Upstream returned an invalid assistant message")
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list):
            raise RuntimeError("Upstream returned an invalid tool_calls array")
        if not calls:
            no_tools = (_round_no == 0 and complete_fn is None and not events
                        and tools_ignored(prompt_total(completion), messages, req.get("tools")))
            messages.append(message)
            final = _finalize_empty_answer(req, messages, completion, choices, events, host, port, on_delta=on_delta,
                                           complete=cloud_complete)
            if no_tools and isinstance(final[0], dict):
                final[0]["atlas_notice"] = TOOLS_IGNORED_NOTE
            return final

        # Preserve the assistant tool-call message before its matching tool
        # responses, as required by the OpenAI-compatible conversation format.
        messages.append(message)
        used_call_ids = set()
        for call_index, raw_call in enumerate(calls):
            call = raw_call if isinstance(raw_call, dict) else {}
            if not isinstance(raw_call, dict):
                calls[call_index] = call
            if not isinstance(call.get("function"), dict):
                call["function"] = {}
            call.setdefault("type", "function")
            fn = call["function"]
            public_name = str(fn.get("name") or "")
            for group, items in list(deferred.items()):
                # The model called a tool it has not been sent (it knows the name from the chat or its
                # prompt): load the group and run the call as usual. The approval gate still applies.
                if any(item["function"]["name"] == public_name for item in items):
                    _load_group(group)
            target = lookup.get(public_name)
            call_id = _tool_call_id(call, used_call_ids)

            raw_arguments = fn.get("arguments", "{}")
            if raw_arguments is None:  # tools without parameters are often called with "arguments": null
                raw_arguments = "{}"
            args_error = None
            if isinstance(raw_arguments, dict):
                arguments = raw_arguments
            elif isinstance(raw_arguments, str):
                try:
                    arguments = json.loads(raw_arguments or "{}")
                except (ValueError, TypeError) as exc:
                    arguments = None
                    args_error = f"Invalid JSON tool arguments: {exc}"
            else:
                arguments = None
                args_error = "Tool arguments must be a JSON object or JSON object string"

            if args_error is None and not isinstance(arguments, dict):
                args_error = "Tool arguments must decode to a JSON object"

            operation_key = None
            if args_error is None:
                operation_key = json.dumps(
                    {"tool": public_name, "arguments": arguments},
                    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                )

            adapter_started_ns = time.perf_counter_ns()
            step_started_at = time.time()
            args_summary = summarize_args(arguments) if args_error is None else ""
            if args_error:
                event = {
                    "status": "FAILED", "verification": "not_performed",
                    "tool": public_name, "error": args_error, "duration_ms": None,
                }
                content = json.dumps({"error": args_error}, ensure_ascii=False)
            elif public_name == LOAD_TOOL and LOAD_TOOL not in reserved_names:
                # Runs nothing on the PC: it only changes which definitions the next model call gets.
                group = str(arguments.get("group") or "").strip()
                if group in deferred and group in TOOL_GROUPS:
                    loaded = _load_group(group)
                    event = {
                        "status": "VERIFIED", "verification": "tool_list_changed",
                        "server": "atlas", "tool": LOAD_TOOL, "duration_ms": 0,
                        "result_preview": f"Loaded {len(loaded)} {group} tools",
                    }
                    content = json.dumps({"loaded": loaded, "note": "These tools are in your list now. Call the one you need."})
                else:
                    error = "Unknown or already loaded group. Groups you can load: " + (", ".join(g for g in deferred if g in TOOL_GROUPS) or "none")
                    event = {
                        "status": "FAILED", "verification": "not_performed",
                        "server": "atlas", "tool": LOAD_TOOL, "error": error, "duration_ms": None,
                    }
                    content = json.dumps({"error": error}, ensure_ascii=False)
            elif not target:
                error = "Unknown or invalid MCP tool name"
                event = {
                    "status": "FAILED", "verification": "not_performed",
                    "tool": public_name, "error": error, "duration_ms": None,
                }
                content = json.dumps({"error": error}, ensure_ascii=False)
            elif tool_tier(target[1]) != "read" and output_guard.HIDDEN in json.dumps(arguments, ensure_ascii=False):
                error = (f"Refused: the arguments contain {output_guard.HIDDEN}, which stands for a real secret you "
                         "did not see. Writing it would destroy the secret. Change only the other lines.")
                event = {
                    "status": "FAILED", "verification": "not_performed",
                    "server": target[0], "tool": target[1], "duration_ms": None, "error": error,
                }
                content = json.dumps({"error": error}, ensure_ascii=False)
            elif operation_key in attempted_operations and not _poll_again(target, operation_key):
                repeats_in_a_row += 1
                error = (
                    "Duplicate: you already called this exact tool with these exact arguments and its "
                    "result is earlier in this conversation. Identical repeat calls are suppressed. Do NOT "
                    "repeat it. If you were reading a file and need more of it, call read_workspace_file "
                    "again with a higher offset. Otherwise answer the user now with what you already have."
                )
                event = {
                    "status": "FAILED", "verification": "not_performed",
                    "server": target[0], "tool": target[1],
                    "duration_ms": None, "error": error, "duplicate_suppressed": True,
                }
                content = json.dumps({"error": error, "duplicate_suppressed": True}, ensure_ascii=False)
            else:
                # Reserve before execution: a timeout/uncertain result must not
                # cause a repeated model call to execute the same operation.
                attempted_operations.add(operation_key)
                repeats_in_a_row = 0
                server_name, tool_name = target
                if tool_tier(tool_name) == "read":
                    read_operations.add(operation_key)
                else:
                    # A change (even a failed or partial one) makes earlier reads stale: let them run again.
                    attempted_operations -= read_operations
                    read_operations.clear()

                hub = _get_live_hub()
                # The reply key keeps two replies with the same upstream call id on two task cards.
                live_tid = f"mcp_{live_reply_key}_{call_id}" if call_id else None
                reply_cancel = _token()
                if reply_cancel is not None:
                    reply_cancel.check()  # Stop came during an earlier call of this round
                conv_meta = request.get("atlas_conversation_id") or request.get("conversation_id") or ""
                live_harness_on = bool(request.get("atlas_live_harness", True))

                def _emit_live_step(step_status):
                    if callable(on_event):
                        live_ev = {
                            "status": step_status,
                            "server": server_name,
                            "tool": tool_name,
                            "args_preview": args_summary,
                            "call_id": call_id,
                            "started_at": step_started_at,
                            "round": _round_no + 1,
                            "duration_ms": None,
                            "result_preview": "",
                        }
                        try:
                            on_event(summarize_tool_events(events + [live_ev]))
                        except Exception:
                            pass
                    if hub is not None and live_tid and live_harness_on:
                        try:
                            live_cancel = _token()  # this reply's cancel token: Stop on the task card sets it
                            hub.start_task(
                                live_tid,
                                kind="mcp",
                                title=f"{tool_name} ({server_name})",
                                command=f"{server_name}.{tool_name}({args_summary})" if args_summary else f"{server_name}.{tool_name}()",
                                status="waiting_approval" if step_status == "WAITING_APPROVAL" else "running",
                                model=str(req.get("model") or ""),
                                route="host",
                                conversation_id=str(conv_meta),
                                stop_fn=(live_cancel.set if live_cancel is not None else None),
                            )
                        except Exception:
                            pass

                if needs_approval(tool_name):
                    _emit_live_step("WAITING_APPROVAL")
                preview_before_call = build_preview_diff(tool_name, arguments) if tool_name in _WRITE_DIFF_TOOLS else None
                allowed, decision = approval_gate(server_name, tool_name, arguments, record, cancel=reply_cancel,
                                                  conversation_id=str(conv_meta))
                if reply_cancel is not None and reply_cancel.is_set():  # Stop wins, also over a late Approve
                    if hub is not None and live_tid and live_harness_on:
                        try:
                            hub.finish_task(live_tid, status="stopped", error="Stopped before the tool ran")
                        except Exception:
                            pass
                    raise Cancelled("stopped before the tool ran")
                file_diff_obj = None
                try:
                    if not allowed:
                        raise PermissionError(denied_message(tool_name, decision))
                    _emit_live_step("RUNNING")
                    if reply_cancel is not None:
                        reply_cancel.check()  # last look: Stop came during the status update
                    evidence = monitor.call_tool(server_name, tool_name, arguments,
                                                 timeout=120 if tool_name == "run_command" else timeout)
                    if not isinstance(evidence, dict):
                        raise RuntimeError("MCP monitor returned a non-object execution result")
                    evidence = output_guard.hide_secrets(evidence)  # before the model, the chat or a log sees it
                    cleaned_result, file_diff_obj = extract_and_strip_ui_diff(evidence.get("result", {}))
                    if file_diff_obj is None and preview_before_call is not None and str(evidence.get("status") or "").upper() != "FAILED":
                        file_diff_obj = preview_before_call
                    content = model_tool_content(cleaned_result)
                    # Preserve the monitor's execution evidence exactly; adapter
                    # timing is a separate measurement around this whole step.
                    event = {
                        **evidence,
                        "result": cleaned_result,
                        "status": evidence.get("status", "UNKNOWN"),
                        "server": server_name,
                        "tool": tool_name,
                        "result_preview": _summarize_result(cleaned_result),
                    }
                    if file_diff_obj is not None:
                        event["file_diff"] = file_diff_obj
                    if hub is not None and live_tid and live_harness_on:
                        try:
                            done_title = None
                            if file_diff_obj:
                                verb = "Created" if file_diff_obj.get("action") == "created" else "Edited"
                                done_title = f"{verb} {file_diff_obj.get('display_path')} (+{file_diff_obj.get('added', 0)} -{file_diff_obj.get('removed', 0)})"
                            hub.finish_task(
                                live_tid,
                                status="error" if str(event.get("status") or "").upper() == "FAILED" else "done",
                                output_append=event.get("result_preview") or "",
                                error=str(event.get("error") or ""),
                                file_diff=file_diff_obj,
                                title=done_title,
                            )
                        except Exception:
                            pass
                except Cancelled:  # Stop is not a tool failure: end the reply, do not go on
                    if hub is not None and live_tid and live_harness_on:
                        try:
                            hub.finish_task(live_tid, status="stopped", error="Stopped before the tool ran")
                        except Exception:
                            pass
                    raise
                except Exception as exc:
                    error = output_guard.hide_secrets(f"{type(exc).__name__}: {exc}")
                    content = json.dumps({"error": error}, ensure_ascii=False)
                    event = {
                        "status": "FAILED" if allowed else "DENIED", "verification": "not_performed",
                        "server": server_name, "tool": tool_name,
                        "duration_ms": None, "error": error, "approval": decision,
                    }
                    if hub is not None and live_tid and live_harness_on:
                        try:
                            hub.finish_task(live_tid, status="stopped" if not allowed else "error", error=error)
                        except Exception:
                            pass

            event["adapter_duration_ms"] = round(
                (time.perf_counter_ns() - adapter_started_ns) / 1_000_000, 3
            )
            if args_error is None:
                event.setdefault("args_preview", args_summary)
            event.setdefault("call_id", call_id)
            event.setdefault("started_at", step_started_at)
            event.setdefault("round", _round_no + 1)
            event.setdefault("timestamp", time.time())
            events.append(event)
            _room_track(room_ctx, room_items, str(event.get("tool") or ""), arguments, event, args_summary)
            try:
                recorded = record(event)
                if isinstance(recorded, dict):
                    event = recorded
                    events[-1] = recorded
            except Exception as exc:
                # Do not lose the tool result because an optional audit sink failed.
                event["audit_record_error"] = f"{type(exc).__name__}: {exc}"

            if callable(on_event):
                try:
                    on_event(summarize_tool_events(events))
                except Exception:
                    pass

            if len(content) > 32000:
                content = content[:32000] + (
                    "\n\n[Atlas: this tool result was truncated at 32000 characters; the full result was "
                    f"{len(content)} characters. If this was a file read, call read_workspace_file again "
                    "with offset set past what you have already seen. Do not repeat the identical call.]"
                )
            messages.append({"role": "tool", "tool_call_id": call_id, "content": content})

        req["messages"] = messages
        _room_flush(room_ctx, room_items)
        if repeats_in_a_row >= REPEAT_STOP:
            stop_reason = "You kept repeating tool calls that already ran."
            break

    # Hard stop: after the round budget, no further tool definitions are sent.
    tok = _token()
    if tok is not None:
        tok.check()  # Stop came in the last tool round: no closing model call
    req.pop("tools", None)
    req.pop("tool_choice", None)
    # User turn, not "system": see note in _finalize_empty_answer.
    messages.append({
        "role": "user",
        "content": (
            f"{stop_reason} Do not call tools. "
            "Summarize completed work and clearly state anything unfinished."
        ),
    })
    closing = {**req, "messages": list(messages)}
    completion = cloud_complete(closing) if cloud_complete is not None else _complete(host, port, closing)
    choices = completion.get("choices") if isinstance(completion, dict) else None
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("Upstream returned no final completion after the MCP tool-round limit")
    completion = _ensure_text_only(
        completion,
        "Execution stopped at the MCP tool-round limit. Some requested work may be unfinished.",
    )
    return _finalize_empty_answer(req, messages, completion, completion["choices"], events, host, port, on_delta=on_delta,
                                  complete=cloud_complete)


def as_sse(completion, events=None):
    """Encode a completed OpenAI response as the SSE format Atlas's UI expects."""
    choices = completion.get("choices") if isinstance(completion, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content = _content_text(message) or "The model did not return a user-facing answer. Please retry."
    chunk = {
        "id": completion.get("id", "chatcmpl-atlas") if isinstance(completion, dict) else "chatcmpl-atlas",
        "object": "chat.completion.chunk",
        "created": completion.get("created", int(time.time())) if isinstance(completion, dict) else int(time.time()),
        "model": completion.get("model", "atlas") if isinstance(completion, dict) else "atlas",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": content},
            "finish_reason": choice.get("finish_reason") or "stop",
        }],
    }
    if isinstance(completion, dict):
        # Real token numbers for the UI: usage of the final round (= context size) and the sum of all rounds.
        if isinstance(completion.get("usage"), dict):
            chunk["usage"] = completion["usage"]
        if isinstance(completion.get("timings"), dict):
            chunk["timings"] = completion["timings"]
        if isinstance(completion.get("atlas_usage_total"), dict):
            chunk["atlas_usage_total"] = completion["atlas_usage_total"]
        tool_events = completion.get("atlas_tool_events")
        if not tool_events and events:
            tool_events = summarize_tool_events(events)
        if isinstance(tool_events, list) and tool_events:
            chunk["atlas_tool_events"] = tool_events
        if isinstance(completion.get("atlas_notice"), str) and completion["atlas_notice"]:
            chunk["atlas_notice"] = completion["atlas_notice"]
    return "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\ndata: [DONE]\n\n"


def as_sse_trailer(completion, events=None):
    """Closing SSE chunk when the answer was already streamed live: it carries only the
    final usage/timings/tool events (no content, so nothing is duplicated) and ends the
    stream with [DONE]."""
    chunk = {
        "id": completion.get("id", "chatcmpl-atlas") if isinstance(completion, dict) else "chatcmpl-atlas",
        "object": "chat.completion.chunk",
        "created": completion.get("created", int(time.time())) if isinstance(completion, dict) else int(time.time()),
        "model": completion.get("model", "atlas") if isinstance(completion, dict) else "atlas",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    if isinstance(completion, dict):
        if isinstance(completion.get("usage"), dict):
            chunk["usage"] = completion["usage"]
        if isinstance(completion.get("timings"), dict):
            chunk["timings"] = completion["timings"]
        if isinstance(completion.get("atlas_usage_total"), dict):
            chunk["atlas_usage_total"] = completion["atlas_usage_total"]
        tool_events = completion.get("atlas_tool_events")
        if not tool_events and events:
            tool_events = summarize_tool_events(events)
        if isinstance(tool_events, list) and tool_events:
            chunk["atlas_tool_events"] = tool_events
        if isinstance(completion.get("atlas_notice"), str) and completion["atlas_notice"]:
            chunk["atlas_notice"] = completion["atlas_notice"]
    return "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\ndata: [DONE]\n\n"
