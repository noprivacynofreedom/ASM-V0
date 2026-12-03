"""Decide whether a local chat turn needs the MCP tool loop (plan A1: gate tool schemas on plain chat).

Every local chat used to go through the tool loop when an MCP server was online. The loop attaches
every live tool schema (about 49 tools, about 5.9k prompt tokens), also for "what is a GPU?".

needs_tools() answers one question: can this turn safely skip the tool loop?

The gate is conservative. Tools stay ON unless the latest user message is plainly conversational:
short plain text, no action word, no path, no URL, no code, no tool or server name. Any doubt keeps
tools on. Once a chat used tools, tools stay on for the rest of that chat, so the tool list (and
with it the llama.cpp prompt cache) stays fixed.

Switches:
- request "atlas_mcp_tools": true          -> tools always on for that request
- settings.json "mcp_plain_chat_gate": false -> gate off (old behaviour)
- env ATLAS_TOOL_GATE=off                    -> gate off (old behaviour)
"""
import os
import re

# A longer message may hold pasted material or a multi-step job. Unsure, so tools stay on.
MAX_PLAIN_CHARS = 600

# Words that can mean "do something with a file, the repo, the web, a program or a connected service".
# The list is wide on purpose: a false "on" costs tokens, a false "off" breaks the request.
_ACTION_WORDS = (
    # files and workspace
    "file", "files", "filename", "folder", "folders", "directory", "directories", "dir", "path", "paths",
    "workspace", "codebase", "project", "projects", "readme", "log", "logs", "config", "settings",
    "open", "read", "write", "save", "create", "make", "add", "edit", "modify", "change", "update",
    "delete", "remove", "rename", "move", "copy", "append", "replace", "patch", "attach", "upload",
    "import", "export", "list", "show", "print", "cat", "ls", "grep",
    # repo and code work
    "repo", "repos", "repository", "repositories", "git", "github", "branch", "branches", "commit",
    "commits", "diff", "merge", "rebase", "pr", "prs", "issue", "issues", "clone", "push", "pull",
    "fix", "debug", "implement", "refactor", "review", "audit", "lint", "compile", "build", "deploy",
    "install", "test", "tests", "pytest", "unittest", "script", "scripts", "bug", "bugs", "error", "errors",
    # run
    "run", "rerun", "execute", "exec", "launch", "start", "stop", "restart", "kill", "command", "commands",
    "terminal", "shell", "powershell", "bash", "cmd", "cli", "process",
    # search and web
    "search", "find", "locate", "lookup", "look", "check", "verify", "scan", "analyze", "analyse", "inspect",
    "google", "browse", "browser", "web", "website", "site", "url", "link", "links", "online", "internet",
    "download", "fetch", "scrape", "crawl", "navigate", "click", "screenshot", "page", "tab", "tabs",
    "latest", "newest", "recent", "current", "currently", "today", "tonight", "yesterday", "tomorrow", "now",
    "news", "weather", "price", "prices", "stock", "stocks", "score", "release", "version",
    # connected services and Atlas features
    "tool", "tools", "mcp", "server", "servers", "email", "emails", "mail", "gmail", "inbox", "draft",
    "calendar", "book", "books", "library", "document", "documents", "doc", "docs", "pdf", "note", "notes",
    "memory", "memories", "remember", "recall", "brain", "obsidian", "vault", "schedule", "remind",
    "reminder", "task", "tasks", "todo", "swarm", "agent", "agents", "queue", "model", "models",
    "screen", "desktop", "clipboard", "image", "images", "photo", "picture", "send", "post", "publish",
)
_ACTION_RE = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(sorted(set(_ACTION_WORDS), key=len, reverse=True)) + r")(?![A-Za-z0-9_])", re.I)
_PHRASE_RE = re.compile(r"pull request|look up|look at|look into|go to|log in|sign in|set up|carry on|keep going|try again|do it|go ahead", re.I)

_URL_RE = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(?:com|org|net|io|dev|ai|app|co|gov|edu|nz|uk|au)\b", re.I)
_EXT_RE = re.compile(r"\.(?:py|pyw|js|mjs|cjs|ts|tsx|jsx|rs|go|java|kt|c|h|cpp|hpp|cs|rb|php|swift|sh|ps1|bat|cmd|"
                     r"json|jsonl|ya?ml|toml|ini|cfg|conf|env|lock|md|txt|rst|csv|tsv|xml|html?|css|scss|sql|db|"
                     r"log|pdf|docx?|xlsx?|pptx?|epub|png|jpe?g|gif|svg|webp|zip|tar|gz|exe|dll|gguf)\b", re.I)
_PATH_RES = (
    re.compile(r"(?:^|\s)(?:~|\.{1,2})?/[\w.-]"),       # /abs, ./rel, ../rel, ~/home
    re.compile(r"\b[A-Za-z]:[\\/]"),                    # C:\ or C:/
    re.compile(r"\\[\w.-]"),                            # any backslash path
    re.compile(r"[\w.-]+/[\w.-]+/[\w.-]"),              # a/b/c
    re.compile(r"(?<![\w./-])[\w-]{2,}/[\w.-]{2,}"),    # assets/report: one separator, no extension
    re.compile(r"(?<![A-Za-z0-9_])(?:src|docs?|tests?|app|lib|bin|scripts?|agents|skills|prompts|resources)/", re.I),
    re.compile(r"\b\w+_\w+\b"),                         # snake_case: a code or tool identifier
    re.compile(r"\w\(\)|::|=>|\$\w|@\w"),               # code-like tokens, @mentions
)
_CODE_RE = re.compile(r"```|`[^`\n]+`")


def text_of(content):
    """Plain text of a message content. None means "not plain text" (image parts, unknown types)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                return None
            parts.append(part["text"])
        return "\n".join(parts)
    return None


def _norm(name):
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()


def message_reason(text, tool_names=()):
    """Why this user text needs tools, or None when it is plainly conversational."""
    if text is None:
        return "not_plain_text"
    stripped = text.strip()
    if not stripped:
        return "empty"
    if len(stripped) > MAX_PLAIN_CHARS:
        return "long_message"
    if stripped.startswith(("/", "!", "@", "#")):
        return "command"
    if _CODE_RE.search(stripped):
        return "code"
    if _URL_RE.search(stripped):
        return "url"
    if _EXT_RE.search(stripped):
        return "file_name"
    if any(rx.search(stripped) for rx in _PATH_RES):
        return "path_or_identifier"
    if _ACTION_RE.search(stripped) or _PHRASE_RE.search(stripped):
        return "action_word"
    flat = " " + _norm(stripped) + " "
    for name in tool_names or ():
        key = _norm(name)
        if len(key) >= 3 and (" " + key + " ") in flat:
            return "tool_name"
    return None


def names_from_status(status):
    """Server and tool names from an MCP monitor status dict. Used to spot an explicit tool mention."""
    names = []
    servers = status.get("servers") if isinstance(status, dict) else None
    for server in servers if isinstance(servers, list) else []:
        if not isinstance(server, dict):
            continue
        if server.get("name"):
            names.append(str(server["name"]))
        tools = server.get("tools")
        for tool in tools if isinstance(tools, list) else []:
            if isinstance(tool, dict) and tool.get("name"):
                names.append(str(tool["name"]))
    return names


def gate_enabled(settings=None):
    if str(os.environ.get("ATLAS_TOOL_GATE", "")).strip().lower() in ("off", "0", "false", "no"):
        return False
    return not (isinstance(settings, dict) and settings.get("mcp_plain_chat_gate", True) is False)


def decide(request, tool_names=(), settings=None):
    """Return (needs_tools, reason). needs_tools False only for a plainly conversational chat."""
    if not gate_enabled(settings):
        return True, "gate_off"
    if not isinstance(request, dict):
        return True, "bad_request"
    if request.get("atlas_mcp_tools") is True:
        return True, "forced_on"
    if request.get("tools") or request.get("tool_choice") not in (None, "auto", "none"):
        return True, "request_has_tools"
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        return True, "no_messages"
    users = []
    for message in messages:
        if not isinstance(message, dict):
            return True, "bad_message"
        role = message.get("role")
        if role == "tool" or message.get("tool_calls") or message.get("tool_call_id"):
            return True, "chat_used_tools"
        if role == "user":
            users.append(text_of(message.get("content")))
    if not users:
        return True, "no_user_message"
    reason = message_reason(users[-1], tool_names)
    if reason:
        return True, reason
    # Keep the tool list fixed inside a chat: an earlier tool turn keeps tools on.
    for earlier in users[:-1]:
        if message_reason(earlier, tool_names):
            return True, "earlier_turn_used_tools"
    return False, "plain_chat"


def needs_tools(request, tool_names=(), settings=None):
    return decide(request, tool_names, settings)[0]
