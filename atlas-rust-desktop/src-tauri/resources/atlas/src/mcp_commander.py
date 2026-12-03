#!/usr/bin/env python3
"""Atlas Commander: local, read-only MCP server (JSON-RPC over stdio).

WHAT IT IS
    The only MCP server Atlas launches by default (see settings.json "mcp_servers").
    mcp_monitor.py starts it; mcp_chat.py lets the model call its tools.

WHERE IT WORKS (the "root")
    1. env ATLAS_WORKSPACE      - the folder the user chose as the working directory
    2. env ATLAS_PROJECT_ROOT   - the Atlas install/project folder
    3. the parent of this file's folder
    Every path a tool receives is resolved against the root and must stay inside it.

HOW PATHS ARE ACCEPTED
    Relative ("server.py", "src\\mcp_commander.py") or absolute paths that are inside the root.
    Windows or POSIX separators both work. Anything outside the root is rejected with a
    message that tells the model what the root is.

HOW ERRORS ARE REPORTED (MCP spec)
    A tool that fails returns a normal result with "isError": true and a text message, so the
    model can read it and recover. JSON-RPC "error" is only used for protocol problems
    (unknown method, unknown tool).

WRITES
    write_file and write_project_file (same tool, two names) create or replace ONE text file inside the root.
    They refuse existing files unless overwrite=true, refuse protected files, never delete, never run commands.
    Set env ATLAS_COMMANDER_READONLY=1 to switch both off.
REPO MAP AND TASK SCOPE (repo_map.py)
    repo_map sorts and indexes a folder and keeps the result in the Atlas data folder. set_task_scope limits
    searches (by default) and file writes (always) to the folders of the goal; only clear_task_scope widens it.
CHECK COMMANDS (run_checks.py)
    run_command runs a fixed list of test, build and install commands, without a shell, after the user approves.
WEB SEARCH
    web_search returns title, url, snippet. It needs ONE of these (search sites block scripts without an API):
      env ATLAS_BRAVE_API_KEY   - Brave Search API key (brave.com/search/api)
      env ATLAS_SEARXNG_URL     - base URL of a SearXNG server with JSON output on, e.g. http://localhost:8888
    The query text leaves this computer for Brave. Set env ATLAS_COMMANDER_OFFLINE=1 to switch it off. Git tools run fixed read-only git commands.
"""
import difflib
import fnmatch
import hashlib
import html
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

_book_spec = importlib.util.spec_from_file_location("atlas_book_commander", Path(__file__).with_name("book_commander.py"))
if _book_spec is None or _book_spec.loader is None:
    raise ImportError("Atlas Commander book tools are missing.")
book_commander = importlib.util.module_from_spec(_book_spec)
_book_spec.loader.exec_module(book_commander)

_rif_spec = importlib.util.spec_from_file_location("atlas_replace_in_file", Path(__file__).with_name("replace_in_file.py"))
if _rif_spec is None or _rif_spec.loader is None:
    raise ImportError("Atlas Commander replace_in_file matcher is missing.")
replace_in_file = importlib.util.module_from_spec(_rif_spec)
_rif_spec.loader.exec_module(replace_in_file)

_map_spec = importlib.util.spec_from_file_location("atlas_repo_map", Path(__file__).with_name("repo_map.py"))
if _map_spec is None or _map_spec.loader is None:
    raise ImportError("Atlas Commander repo map is missing.")
repo_map = importlib.util.module_from_spec(_map_spec)
_map_spec.loader.exec_module(repo_map)

_run_spec = importlib.util.spec_from_file_location("atlas_run_checks", Path(__file__).with_name("run_checks.py"))
if _run_spec is None or _run_spec.loader is None:
    raise ImportError("Atlas Commander run_command is missing.")
run_checks = importlib.util.module_from_spec(_run_spec)
_run_spec.loader.exec_module(run_checks)

PROTOCOL = "2024-11-05"
VERSION = "0.4.0"
MAX_WRITE_BYTES = 1048576
WRITE_TOOLS = ("write_file", "write_project_file", "patch_file")
MAX_FILE_BYTES = 262144
READ_SLICE_BYTES = 24000  # big files come back in slices below the 32 KB tool-result cap in mcp_chat
MAX_LIST_ENTRIES = 200
# A read returns one window (a byte slice or a line range), so the file itself may be much larger than a
# window. The old 256 KiB file limit made server.py (298 KB) and index.html (582 KB) unreadable.
MAX_READ_FILE_BYTES = 8 * 1024 * 1024
DEFAULT_READ_LINES = 200
MAX_READ_LINES = 400
MAX_LINE_CHARS = 2000         # one very long line (minified code) is cut, so it cannot fill a whole window
SEARCH_MAX_FILE_BYTES = 2 * 1024 * 1024
SEARCH_MAX_MATCHES = 60
SEARCH_LINE_CHARS = 200
SEARCH_SECONDS = 8.0          # a search always answers well inside the 60 s tool limit of the chat loop
FIND_MAX_FILES = 200
# A regular expression from a model can backtrack for hours on one line, and Python cannot interrupt a match.
# So a regex search runs in a child process that is stopped after this many seconds.
REGEX_WORKER_SECONDS = SEARCH_SECONDS + 2.0
REDACTED_CONFIG_NAMES = ("settings.json", "config.json")  # read and searched only with credential values masked
EXCLUDED = {".git", "node_modules", "target", ".venv", "venv", "__pycache__"}
# Also not walked by search, find and repo_map (writes there stay allowed).
WALK_SKIP = EXCLUDED | {"dist", ".next", "site-packages", ".pytest_cache", ".mypy_cache"}
MAP_SECONDS = 20.0
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
# Files a model must never read through this server: they hold credentials.
SECRET_NAMES = {".npmrc", ".netrc", ".pypirc", "id_rsa", "id_ed25519", "id_ecdsa", "credentials"}
SECRET_SUFFIXES = (".pem", ".key", ".pfx", ".p12")


def _find_root():
    for name in ("ATLAS_WORKSPACE", "ATLAS_PROJECT_ROOT"):
        value = os.environ.get(name, "").strip()
        if value:
            return Path(value).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


ROOT = _find_root()


def log(message):
    """Diagnostics go to stderr; stdout is reserved for JSON-RPC."""
    sys.stderr.write(f"[atlas-commander] {message}\n")
    sys.stderr.flush()


def reply(request_id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def safe_path(value="."):
    """Resolve a model-supplied path to a location inside ROOT, or raise ValueError."""
    raw = str(value if value not in (None, "") else ".").strip().strip("\"'").replace("\\", "/")
    if raw.startswith("/") and not Path(raw).is_absolute():
        raw = raw.lstrip("/") or "."
    candidate = Path(raw)
    candidate = (candidate if candidate.is_absolute() else ROOT / candidate).resolve()
    if candidate != ROOT and ROOT not in candidate.parents:
        raise ValueError(
            f"Path '{value}' is outside the project root ({ROOT}). "
            "Use a path relative to the root, for example \"server.py\", or call list_workspace_files."
        )
    return candidate


def rel(path):
    return str(path.relative_to(ROOT)) if path != ROOT else "."


def is_secret(path):
    """True for git internals and credential files. Listing hides .git; reading must refuse it too."""
    try:
        parts = path.relative_to(ROOT).parts
    except ValueError:
        return True
    if ".git" in parts:
        return True
    name = path.name.lower()
    return (name == ".env" or name.startswith(".env.") or name in SECRET_NAMES
            or name.endswith(SECRET_SUFFIXES))


SECRET_KEY_HINTS = ("key", "token", "secret", "password", "passwd", "credential")


def _redact(value):
    """Mask the value of any JSON field whose name looks like a credential (settings.json has upstream_api_key)."""
    if isinstance(value, dict):
        return {k: ("***redacted***" if isinstance(v, (str, int, float)) and v not in ("", None)
                    and any(h in str(k).lower() for h in SECRET_KEY_HINTS) else _redact(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _refuse_secret(path, requested):
    if is_secret(path):
        raise ValueError(f"'{requested}' is a protected file (git internals or credentials) and cannot be read through Atlas.")


def _schema(properties=None, required=None):
    schema = {"type": "object", "properties": properties or {}, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


_PATH = {"type": "string", "description": f"Path relative to the project root {ROOT} (absolute paths inside it also work), e.g. \"server.py\"."}


def tool_definitions():
    # The model cannot see the filesystem, so every description states the root it works in.
    return _with_root_note(_tool_definitions())


def _with_root_note(tools):
    note = f" Project root: {ROOT}."
    return [{**tool, "description": tool["description"] + note} for tool in tools]


def _tool_definitions():
    # atlas_* names are kept as aliases of the *_workspace_* tools for older prompts/chats.
    return [
        {"name": "atlas_project_status", "description": "Show the project root and whether key Atlas files exist.", "inputSchema": _schema()},
        *_map_tool_definitions(),
        {"name": "search_files", "description": "Find text inside files under the project root (the task scope when one is set; .gitignore files are skipped). Use this FIRST to locate a function, a setting or an error message: it returns path, line number and the line. Then read around a hit with read_workspace_file start_line. Do not page through a big file to look for something.",
         "inputSchema": _schema({
             "query": {"type": "string", "description": "Text to find, e.g. \"def call_tool\". Plain text unless regex=true."},
             "path": {"type": "string", "description": "Optional file or folder to search in. Default: the task scope, else the whole project. \".\" = the whole project."},
             "glob": {"type": "string", "description": "Optional file name pattern, e.g. \"*.py\" or \"*.html\"."},
             "regex": {"type": "boolean", "description": "Treat query as a regular expression. Default false."},
             "case_sensitive": {"type": "boolean", "description": "Default false."}}, ["query"])},
        {"name": "find_files", "description": "Find files by name anywhere under the project root (searches all subfolders). Use it when you know a file name or extension but not its folder.",
         "inputSchema": _schema({
             "pattern": {"type": "string", "description": "File name or pattern, e.g. \"server.py\", \"*.ps1\" or \"test_*\". A word without * matches any name that contains it."},
             "path": {"type": "string", "description": "Optional folder to start in. Default: the project root."}}, ["pattern"])},
        {"name": "list_workspace_files", "description": "List files and folders in ONE directory under the project root (not its subfolders). To find a file by name use find_files; to find text use search_files.", "inputSchema": _schema({"path": _PATH})},
        {"name": "read_workspace_file", "description": "Read a UTF-8 text file under the project root. Best: pass start_line (a line number from search_files) to read that part: the result gives start_line, end_line and total_lines, and next_start_line when there is more. Without start_line the file comes back from the top in ~24 KB parts; continue with offset=next_offset. Never repeat the same call: move start_line or offset forward.",
         "inputSchema": _schema({"path": _PATH,
             "start_line": {"type": "integer", "description": "First line to read, counted from 1."},
             "max_lines": {"type": "integer", "description": f"How many lines to read. Default {DEFAULT_READ_LINES}, at most {MAX_READ_LINES}."},
             "offset": {"type": "integer", "description": "Byte offset to start reading from (default 0). Use the previous result's next_offset to continue. Ignored when start_line is given."}}, ["path"])},
        {"name": "verify_workspace_file", "description": "Check a file exists and return its size and SHA-256; optionally compare to an expected hash.",
         "inputSchema": _schema({"path": _PATH, "sha256": {"type": "string", "description": "Optional expected SHA-256."}}, ["path"])},
        {"name": "git_status", "description": "Read-only: current git branch and short status of the project root.", "inputSchema": _schema()},
        {"name": "git_diff", "description": "Read-only: git diff of the project root (truncated to 12 KB).", "inputSchema": _schema()},
        {"name": "atlas_list_files", "description": "Alias of list_workspace_files.", "inputSchema": _schema({"relative_path": _PATH, "path": _PATH})},
        *_write_tool_definitions(),
        *_swarm_tool_definitions(),
        *_web_tool_definitions(),
        *book_commander.tool_definitions(_schema, _offline()),
        {"name": "atlas_read_file", "description": "Alias of read_workspace_file.", "inputSchema": _schema({"relative_path": _PATH, "path": _PATH})},
    ]


def _offline():
    return os.environ.get("ATLAS_COMMANDER_OFFLINE", "").strip() in ("1", "true", "yes")


def _map_tool_definitions():
    folder = {"type": "string", "description": "Folder, relative to the project root. Default: the whole project."}
    tools = [
        {"name": "repo_map", "description": "Map an unfamiliar project or folder: file categories, folders, entry points, key symbols with line numbers, saved notes and the task scope. Saved; later calls only re-read changed files.",
         "inputSchema": _schema({"path": folder})},
        {"name": "repo_note", "description": "Save one short finding about a folder or file. repo_map shows it in later chats.",
         "inputSchema": _schema({"path": folder, "note": {"type": "string"}}, ["note"])},
        {"name": "set_task_scope", "description": "Name the folders or files the current goal covers. Searches then default to them and writes outside are refused. It can only narrow an existing scope.",
         "inputSchema": _schema({"paths": {"type": "array", "items": {"type": "string"}},
                                 "goal": {"type": "string"}}, ["paths", "goal"])},
        {"name": "clear_task_scope", "description": "Remove the task scope (the user must approve), before a wider or different one.",
         "inputSchema": _schema({"reason": {"type": "string", "description": "Shown to the user."}}, ["reason"])},
    ]
    if not _readonly():
        tools.append(run_checks.tool_definition(_schema))
    return tools


def _relative(path):
    return rel(path).replace("\\", "/")


def _section(arguments):
    requested = _requested_path(arguments) or "."
    folder = safe_path(requested)
    if not folder.exists() or is_secret(folder):
        raise ValueError(f"Folder not found: {requested}. Root is {ROOT}.")
    return folder


def _check_scope(path, requested):
    """A task scope only ever takes writes away: every other write check still applies."""
    current = repo_map.scope(ROOT)
    if current is None:
        return
    if not repo_map.in_scope(_relative(path), current) or repo_map.state_base().resolve() in path.parents:
        raise ValueError(f"'{requested}' is outside the task scope: {repo_map.describe(current)}. Nothing was "
                         "written. Write inside the scope, or call clear_task_scope (the user must approve).")


def _search_bases(arguments):
    """(folders to search, scope paths used). No path means the task scope; "." means the whole project."""
    requested = _plain(arguments.get("path"))
    current = repo_map.scope(ROOT)
    if requested or current is None or not current["paths"]:
        base = safe_path(requested or ".")
        if not base.exists():
            raise ValueError(f"Not found: {requested}. Leave path out to search the whole project, or call find_files to locate it.")
        return [base], []
    bases = [safe_path(p) for p in current["paths"]]
    return [b for b in bases if b.exists()], current["paths"]


def _walk_bases(bases, deadline):
    for base in bases:
        yield from _walk_files(base, deadline)


def _web_tool_definitions():
    if _offline():
        return []
    return [{"name": "web_search", "description": "Search the web. Returns title, url and snippet for each result. Needs ATLAS_BRAVE_API_KEY or ATLAS_SEARXNG_URL. The query leaves this computer.",
             "inputSchema": _schema({"query": {"type": "string", "description": "Search words."},
                                     "max_results": {"type": "integer", "description": "1 to 10, default 5."}}, ["query"])}]


def _get_json(url, headers=None):
    request = urllib.request.Request(url, headers={"User-Agent": "AtlasChat", "Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(request, timeout=15) as response:
        body = response.read(1 << 20).decode("utf-8", errors="replace")
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise ValueError("The search server did not answer with JSON. For SearXNG, add json to search.formats in "
                         "its settings.yml and check that ATLAS_SEARXNG_URL names the SearXNG server.")
    return payload


def parse_search_results(payload, limit):
    """Accepts a Brave ({"web": {"results": [...]}}) or SearXNG ({"results": [...]}) reply."""
    items = (payload.get("web") or {}).get("results") if isinstance(payload.get("web"), dict) else payload.get("results")
    clean = lambda t: html.unescape(re.sub(r"<[^>]+>", "", str(t or ""))).strip()
    return [{"title": clean(i.get("title")), "url": i.get("url", ""), "snippet": clean(i.get("description") or i.get("content"))}
            for i in (items or [])[:limit] if isinstance(i, dict)]


def _web_search(query, limit):
    key = os.environ.get("ATLAS_BRAVE_API_KEY", "").strip()
    searx = os.environ.get("ATLAS_SEARXNG_URL", "").strip().rstrip("/")
    if key:
        url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({"q": query, "count": limit})
        return parse_search_results(_get_json(url, {"X-Subscription-Token": key}), limit)
    if searx:
        return parse_search_results(_get_json(searx + "/search?" + urllib.parse.urlencode({"q": query, "format": "json"})), limit)
    raise ValueError("Web search is not set up. Set ATLAS_BRAVE_API_KEY (Brave Search API) or ATLAS_SEARXNG_URL (your SearXNG server).")


def _readonly():
    return os.environ.get("ATLAS_COMMANDER_READONLY", "").strip() in ("1", "true", "yes")


def _write_tool_definitions():
    if _readonly():
        return []
    props = {"path": _PATH, "content": {"type": "string", "description": "Full UTF-8 text of the file."},
             "overwrite": {"type": "boolean", "description": "Replace the file if it exists. Default false for write_file (true for write_project_file)."}}
    text = ("Write a UTF-8 text file under the project root (max 1 MiB). Creates folders. Refuses existing files "
            "unless overwrite=true. To change PART of an existing file, prefer replace_in_file over rewriting it whole.")
    tools = [{"name": n, "description": text, "inputSchema": _schema(props, ["path", "content"])}
             for n in ("write_file", "write_project_file")]
    tools.append({
        "name": "patch_file",
        "description": "Replace exact old_text with new_text in an existing UTF-8 text file under the project root (max 1 MiB) without rewriting the whole file. Copy old_text from a read_workspace_file result. When it is not found, the error names the closest line so you can read there and retry.",
        "inputSchema": _schema({
            "path": _PATH,
            "old_text": {"type": "string", "description": "Exact existing text to replace (first match)."},
            "new_text": {"type": "string", "description": "Replacement text."},
        }, ["path", "old_text", "new_text"]),
    })
    tools.append({
        "name": "replace_in_file",
        "description": (
            "Preferred way to edit an existing UTF-8 text file: apply one or more surgical "
            "SEARCH/REPLACE blocks instead of rewriting the whole file. Each block is\n"
            "<<<<<<< SEARCH\n(exact current lines)\n=======\n(replacement lines)\n>>>>>>> REPLACE\n"
            "Blocks apply top to bottom. SEARCH must copy the file's current lines exactly; "
            "if the only difference is indentation it still matches. On a miss the call fails "
            "with a message so you can re-read and retry; nothing is written partially."
        ),
        "inputSchema": _schema({
            "path": _PATH,
            "diff": {"type": "string", "description": "One or more <<<<<<< SEARCH / ======= / >>>>>>> REPLACE blocks."},
        }, ["path", "diff"]),
    })
    return tools


def _swarm_tool_definitions():
    tools = [
        {
            "name": "atlas_list_conversations",
            "description": "List lightweight conversation summaries (from /api/conversations or local data.json fallback) without loading full message histories.",
            "inputSchema": _schema({
                "kind": {"type": "string", "enum": ["all", "swarm", "chat"], "description": "Filter by conversation kind (default all)."},
                "archived": {"type": "string", "enum": ["all", "only", "exclude"], "description": "Filter by archive state (default all)."},
                "q": {"type": "string", "description": "Optional case-insensitive search substring."},
                "limit": {"type": "integer", "description": "Max items to return (1-1000, default 50)."},
                "offset": {"type": "integer", "description": "Pagination offset (default 0)."},
            }),
        },
        {
            "name": "atlas_swarm_runs",
            "description": "List lightweight swarm run summaries from /api/ops/swarm/runs?summary=1.",
            "inputSchema": _schema({
                "summary": {"type": "boolean", "description": "Omit verbose per-worker log lines/routes (default true)."},
                "category": {"type": "string", "description": "Optional category filter (code, research, writing, data, design, other)."},
                "state": {"type": "string", "description": "Optional state filter (queued, running, stalled, done, failed, timeout, cancelled)."},
                "limit": {"type": "integer", "description": "Max runs to return (1-200, default 40)."},
                "lines": {"type": "integer", "description": "Max log lines per worker when summary=false (0-200, default 40)."},
            }),
        },
    ]
    # Note: reading a run's saved files moved to the built-in 'swarm_workspace' MCP server (swarm_workspace_mcp.py).
    if not _readonly():
        tools.append({
            "name": "atlas_archive_item",
            "description": "Archive or unarchive a conversation or swarm run via the local Atlas server.",
            "inputSchema": _schema({
                "kind": {"type": "string", "enum": ["conversation", "swarm_run"], "description": "Target item type."},
                "item_id": {"type": "string", "description": "Conversation ID or swarm run_id."},
                "archived": {"type": "boolean", "description": "True to archive, false to unarchive (default true)."},
            }, ["kind", "item_id"]),
        })
    return tools


KEY_FILES = [
    "server.py", "settings.json", "mcp_monitor.py", "mcp_chat.py", "atlas_observability.py",
    "src/mcp_commander.py", "agents/atlas_agent_runtime.py",
]


def _git(args):
    if not (ROOT / ".git").exists():
        return {"available": False, "message": "The project root is not a git repository."}
    done = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=10, shell=False)
    # Keep the START of the output (the first hunks), and say when it was cut.
    return {"available": True, "exit_code": done.returncode,
            "stdout": done.stdout[:12000], "stderr": done.stderr[:4000],
            "truncated": len(done.stdout) > 12000}


_PATH_KEYS = ("path", "relative_path", "file_path", "filepath", "file", "filename", "name", "target", "directory", "dir")


def _plain(value):
    """Local models sometimes wrap an argument: {"path": {"path": "a.txt"}} or {"path": ["a.txt"]}.
    Unwrap it to the plain string instead of turning the wrapper into text ("{'path': 'a.txt'}")."""
    for _ in range(4):
        if isinstance(value, dict):
            inner = next((value[k] for k in _PATH_KEYS if value.get(k) not in (None, "")), None)
            if inner is None and len(value) == 1:
                inner = next(iter(value.values()))
            value = inner
        elif isinstance(value, (list, tuple)) and len(value) == 1:
            value = value[0]
        else:
            break
    return value


def _requested_path(arguments):
    for key in _PATH_KEYS:
        value = _plain(arguments.get(key))
        if value not in (None, ""):
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    return stripped
            else:
                return value
    return None


def _overwrite_allowed(arguments, tool_name):
    raw = arguments.get("overwrite")
    if raw is None:
        return tool_name == "write_project_file"
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes")


MAX_UI_DIFF_CHARS = 24 * 1024


def _build_file_diff(rel_path, before_text, after_text, *, created=False):
    """Compute a bounded unified diff + line counters for inline chat diff cards."""
    rel_norm = str(rel_path or "").replace("\\", "/")
    before_lines = [] if created else str(before_text or "").splitlines()
    after_lines = str(after_text or "").splitlines()
    from_label = "/dev/null" if created else f"a/{rel_norm}"
    to_label = f"b/{rel_norm}"
    diff_lines = list(difflib.unified_diff(before_lines, after_lines, fromfile=from_label, tofile=to_label, n=3, lineterm=""))
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    if created and not diff_lines and after_lines:
        # Handle edge case where unified_diff returns empty on blank-only files
        diff_lines = [f"--- /dev/null", f"+++ {to_label}", f"@@ -0,0 +1,{len(after_lines)} @@"] + [f"+{ln}" for ln in after_lines]
        added = len(after_lines)
    unified = "\n".join(diff_lines)
    truncated = False
    if len(unified) > MAX_UI_DIFF_CHARS:
        unified = unified[:MAX_UI_DIFF_CHARS] + "\n... [diff truncated]"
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


def _atomic_write_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.atlas-tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)  # atomic: a crash never leaves a half-written file
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _atlas_base_url():
    """Return the validated loopback Atlas server base URL."""
    raw = os.environ.get("ATLAS_SERVER_URL", "").strip().rstrip("/")
    if raw:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("ATLAS_SERVER_URL must be a loopback http(s) URL.")
        return raw
    port = 8090
    settings_path = ROOT / "settings.json"
    if settings_path.is_file():
        try:
            cfg = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cfg, dict) and isinstance(cfg.get("server_port"), int) and 1 <= cfg["server_port"] <= 65535:
                port = cfg["server_port"]
        except (OSError, ValueError):
            pass
    return f"http://127.0.0.1:{port}"


def _post_json(url, payload):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": "AtlasChat", "Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read(1 << 20).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read(4096).decode("utf-8", errors="replace")
        try:
            err = json.loads(body).get("error")
        except ValueError:
            err = body or str(exc)
        raise ValueError(f"Atlas server returned HTTP {exc.code}: {err}") from exc


def _summarize_local_chat(chat):
    """Build a lightweight conversation summary from a raw data.json chat entry."""
    cid = str(chat.get("id") or "")
    bot_id = str(chat.get("botId") or "")
    msgs = chat.get("messages") if isinstance(chat.get("messages"), list) else []
    is_swarm = bool(
        chat.get("swarmRun") or chat.get("swarm") or chat.get("swarmRole")
        or bot_id == "Swarm Lead" or re.match(r"^sw[0-9a-f]{6,}", cid)
    )
    kind = "swarm_lead" if (bot_id == "Swarm Lead" or cid.endswith("-final")) else ("swarm" if is_swarm else "chat")
    raw_title = str(chat.get("title") or "").strip()
    if not raw_title and msgs:
        first = next((m for m in msgs if isinstance(m, dict) and m.get("role") == "user"), msgs[0])
        if isinstance(first, dict):
            raw_title = str(first.get("content") or "").strip()
    title = re.sub(r"\s+", " ", raw_title)[:72] or "Untitled"
    preview = ""
    if msgs and isinstance(msgs[-1], dict):
        preview = re.sub(r"\s+", " ", str(msgs[-1].get("content") or "")).strip()[:120]
    updated = chat.get("updatedAt") or chat.get("updated_at") or chat.get("createdAt")
    run_id = chat.get("runId") or chat.get("run_id") or (cid.rsplit("-", 1)[0] if is_swarm and "-" in cid else None)
    summary = {
        "id": cid, "botId": bot_id, "title": title, "is_swarm": is_swarm, "kind": kind,
        "createdAt": chat.get("createdAt"), "updatedAt": updated, "message_count": len(msgs),
        "preview": preview, "status": chat.get("status") or ("done" if is_swarm and msgs else "idle"),
        "archived": bool(chat.get("archived", False)),
    }
    if run_id:
        summary["run_id"] = run_id
    return summary


def _atlas_list_conversations(arguments):
    kind = str(arguments.get("kind") or "all").strip().lower()
    archived = str(arguments.get("archived") or "all").strip().lower()
    query_text = str(arguments.get("q") or "").strip()
    if kind not in ("all", "swarm", "chat"):
        raise ValueError("kind must be one of: all, swarm, chat.")
    if archived not in ("all", "only", "exclude"):
        raise ValueError("archived must be one of: all, only, exclude.")
    try:
        limit = max(1, min(1000, int(arguments.get("limit") if arguments.get("limit") is not None else 50)))
        offset = max(0, int(arguments.get("offset") if arguments.get("offset") is not None else 0))
    except (TypeError, ValueError):
        raise ValueError("limit and offset must be integers.")

    params = {"kind": kind, "archived": archived, "limit": limit, "offset": offset}
    if query_text:
        params["q"] = query_text
    base_url = _atlas_base_url()
    try:
        payload = _get_json(f"{base_url}/api/conversations?{urllib.parse.urlencode(params)}")
        if isinstance(payload, dict) and isinstance(payload.get("conversations"), list):
            return {"source": "server", "total": payload.get("total", len(payload["conversations"])), "conversations": payload["conversations"]}
    except (OSError, ValueError):
        pass

    data_path = ROOT / "data.json"
    if not data_path.is_file():
        raise ValueError(f"Atlas server unreachable at {base_url} and no data.json found in {ROOT}.")
    try:
        raw = json.loads(data_path.read_text(encoding="utf-8", errors="replace"))
    except ValueError as exc:
        raise ValueError(f"Failed to parse data.json: {exc}") from exc
    chats = raw.get("chats", []) if isinstance(raw, dict) and isinstance(raw.get("chats"), list) else []
    q_lower = query_text.lower()
    items = []
    for chat in chats:
        if not isinstance(chat, dict):
            continue
        item = _summarize_local_chat(chat)
        if kind == "swarm" and not item["is_swarm"]:
            continue
        if kind == "chat" and item["is_swarm"]:
            continue
        if archived == "only" and not item["archived"]:
            continue
        if archived == "exclude" and item["archived"]:
            continue
        if q_lower and q_lower not in f"{item['title']} {item['preview']} {item['botId']}".lower():
            continue
        items.append(item)
    return {"source": "data.json", "total": len(items), "conversations": items[offset:offset + limit]}


def _atlas_swarm_runs(arguments):
    summary = True if arguments.get("summary") is None else bool(arguments.get("summary"))
    category = str(arguments.get("category") or "").strip().lower()
    state_filter = str(arguments.get("state") or "").strip().lower()
    try:
        limit = max(1, min(200, int(arguments.get("limit") if arguments.get("limit") is not None else 40)))
        lines = max(0, min(200, int(arguments.get("lines") if arguments.get("lines") is not None else 40)))
    except (TypeError, ValueError):
        raise ValueError("limit and lines must be integers.")

    params = {"summary": "1" if summary else "0", "limit": limit, "lines": lines}
    if category:
        params["category"] = category
    if state_filter:
        params["state"] = state_filter
    base_url = _atlas_base_url()
    try:
        return _get_json(f"{base_url}/api/ops/swarm/runs?{urllib.parse.urlencode(params)}")
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to fetch swarm runs from {base_url}: {exc}") from exc


def _atlas_archive_item(arguments):
    if _readonly():
        raise ValueError("Writing is switched off (ATLAS_COMMANDER_READONLY).")
    kind = str(arguments.get("kind") or "").strip().lower()
    item_id = str(arguments.get("item_id") or "").strip()
    archived = True if arguments.get("archived") is None else bool(arguments.get("archived"))
    if kind not in ("conversation", "swarm_run"):
        raise ValueError("kind must be 'conversation' or 'swarm_run'.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item_id):
        raise ValueError("Invalid item_id: expected 1-128 alphanumeric, '_' or '-' characters.")
    base_url = _atlas_base_url()
    path = f"/api/conversations/{item_id}/archive" if kind == "conversation" else f"/api/ops/swarm/runs/{item_id}/archive"
    try:
        return _post_json(base_url + path, {"archived": archived})
    except OSError as exc:
        raise ValueError(f"Atlas server unreachable at {base_url}: {exc}") from exc


def _int_arg(arguments, key, default=None):
    value = _plain(arguments.get(key))
    if isinstance(value, dict):  # some small models wrap each arg as {"offset": N}
        value = value.get(key, value.get("value"))
    if isinstance(value, bool) or value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _flag(arguments, key):
    value = _plain(arguments.get(key))
    return value is True or str(value).strip().lower() in ("true", "1", "yes")


def _is_redacted_config(path):
    return path.suffix.lower() == ".json" and path.name.lower() in REDACTED_CONFIG_NAMES


def _text_for_model(path, data):
    """File bytes as text. A config file comes back with its credential values masked, in every tool.
    None for a config file that is not valid JSON: its secrets cannot be found and masked, so it is not shown."""
    text = data.decode("utf-8-sig", errors="replace")
    if _is_redacted_config(path):
        try:
            return json.dumps(_redact(json.loads(text)), indent=2, ensure_ascii=False)
        except ValueError:
            return None
    return text


def _plain_folder(folder, base):
    """True for a real folder that stays under base. A link is refused, and so is a Windows junction: a
    junction is not a symlink, and os.walk would follow it out of the project."""
    if folder.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(folder):
        return False
    try:
        real = folder.resolve()
    except OSError:
        return False
    return base in real.parents


def _read_regular(item, limit):
    """Bytes of a regular file of at most limit bytes, else None. The file is opened once, and the type and
    size checks and the read all use that one descriptor, so a swap after the walk cannot change what is
    read. The open never follows a link (where the platform has O_NOFOLLOW; Windows has not) and never
    waits on a named pipe (O_NONBLOCK)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) \
        | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(item, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = None
            return handle.read(limit + 1)[:limit]
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _git_listed(base):
    """Files git knows or would add under base (so .gitignore is honoured), or None outside a git work tree."""
    try:
        done = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(base), "ls-files", "-z",
                               "--cached", "--others", "--exclude-standard"], capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=SEARCH_SECONDS, shell=False,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode:
        return None
    return sorted(set(done.stdout.decode("utf-8", errors="replace").split("\0")) - {""}) or None


def _is_worktree(folder):
    """True for a second checkout of a repository (git worktree): searching it only repeats every hit."""
    try:
        return "/worktrees/" in (folder / ".git").read_text(encoding="utf-8", errors="replace").replace("\\", "/")
    except OSError:
        return False


def _walk_files(base, deadline=None):
    """Every readable file under base (a folder or one file), skipping build folders, git and credentials.
    In a git repository the files come from git, so ignored folders are never walked; elsewhere, or inside an
    ignored folder, the folder is walked.
    A link is never followed: a file link could point at a credential file or outside the project root, and
    safe_path only checked the folder the walk started in. Yields None once when the deadline passed."""
    if base.is_file():
        if not is_secret(base):
            yield base
        return
    listed = _git_listed(base)
    if listed is None:
        yield from _walk_folder(base, deadline)
        return
    plain = {}
    for name in listed:
        if deadline is not None and time.monotonic() > deadline:
            yield None
            return
        if name.endswith("/"):
            continue  # another repository or a worktree inside this one
        item = base / name
        parents = item.relative_to(base).parts[:-1]
        if WALK_SKIP.intersection(parents) or is_secret(item):
            continue
        if item.parent != base and item.parent not in plain:
            plain[item.parent] = all(not is_secret(base.joinpath(*parents[:i])) and _plain_folder(base.joinpath(*parents[:i]), base)
                                     for i in range(1, len(parents) + 1))
        if not plain.get(item.parent, True) or item.is_symlink():
            continue
        if item.is_file():
            yield item
        elif item.is_dir() and _plain_folder(item, base):
            yield from _walk_folder(item, deadline)  # a submodule


def _walk_folder(base, deadline):
    for folder, dirs, files in os.walk(base):
        if deadline is not None and time.monotonic() > deadline:
            yield None
            return
        here = Path(folder)
        if here != base and ".git" in files and _is_worktree(here):
            dirs[:] = []
            continue
        dirs[:] = sorted(d for d in dirs if d not in WALK_SKIP and not is_secret(here / d) and _plain_folder(here / d, base)
                         and not (here.name == ".claude" and d == "worktrees"))
        for name in sorted(files):
            item = here / name
            if not is_secret(item) and not item.is_symlink():
                yield item


def _name_matches(path, pattern):
    """A file name pattern from a model: "*.py", "server.py", "src/*.py" or a plain word that the name contains."""
    pattern = str(pattern or "").strip().strip("\"'").replace("\\", "/").lower()
    if not pattern:
        return True
    name, relative = path.name.lower(), rel(path).replace("\\", "/").lower()
    if not any(ch in pattern for ch in "*?["):
        return pattern in (relative if "/" in pattern else name)
    if "/" in pattern:  # "web/*.html" also finds app/web/index.html
        return fnmatch.fnmatchcase(relative, pattern) or fnmatch.fnmatchcase(relative, "*/" + pattern)
    return fnmatch.fnmatchcase(name, pattern)


def _regex_search_in_child(arguments):
    """Run one regex search in a child process with a hard time limit. Returns the result dict."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        run = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--search-worker"],
                             input=json.dumps(arguments), capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=REGEX_WORKER_SECONDS, creationflags=flags)
    except subprocess.TimeoutExpired:
        raise ValueError("This regular expression took too long and was stopped. Use a simpler pattern, "
                         "or search for plain text (regex=false).") from None
    try:
        answer = json.loads(run.stdout)
    except ValueError:
        raise ValueError("The regex search failed to run. Search for plain text (regex=false).") from None
    if "error" in answer:
        raise ValueError(answer["error"])
    return answer["result"]


def _search_worker():
    """Child process entry: one search from stdin, the answer as one JSON line on stdout."""
    _use_utf8_stdio()
    try:
        answer = {"result": _search_files(json.loads(sys.stdin.read()), in_child=True)}
    except ValueError as exc:
        answer = {"error": str(exc)}
    sys.stdout.write(json.dumps(answer, ensure_ascii=False))


def _search_files(arguments, in_child=False):
    query = _plain(arguments.get("query"))
    if not isinstance(query, str) or not query.strip():
        raise ValueError('No text to search for. Pass {"query": "def call_tool"}.')
    query = query.strip("\n")
    bases, scoped = _search_bases(arguments)
    flags = 0 if _flag(arguments, "case_sensitive") else re.IGNORECASE
    try:
        finder = re.compile(query if _flag(arguments, "regex") else re.escape(query), flags)
    except re.error as exc:
        raise ValueError(f"'{query}' is not a valid regular expression ({exc}). Pass regex=false to search for it as plain text.") from exc
    if _flag(arguments, "regex") and not in_child:
        return _regex_search_in_child(arguments)  # the pattern compiled; now match it where it can be stopped
    glob = _plain(arguments.get("glob"))
    matches, searched, truncated, deadline = [], 0, "", time.monotonic() + SEARCH_SECONDS
    for item in _walk_bases(bases, deadline):
        if item is None or time.monotonic() > deadline:  # checked before the name filter, so no file skips it
            truncated = f"Stopped after {SEARCH_SECONDS:.0f} s. Narrow the search with path or glob."
            break
        if glob and not _name_matches(item, glob):
            continue
        data = _read_regular(item, SEARCH_MAX_FILE_BYTES)
        if data is None:
            continue  # too big, a link, a pipe or a device
        if b"\x00" in data[:4096]:
            continue  # binary
        searched += 1
        shown = _text_for_model(item, data)
        if shown is None:
            continue  # a broken config file: never searched as raw text
        for number, line in enumerate(shown.splitlines(), 1):
            if finder.search(line):
                hit = finder.search(line)
                start = max(0, hit.start() - SEARCH_LINE_CHARS // 2) if len(line) > SEARCH_LINE_CHARS else 0
                matches.append({"path": rel(item).replace("\\", "/"), "line": number,
                                "text": line[start:start + SEARCH_LINE_CHARS].strip()})
                if len(matches) >= SEARCH_MAX_MATCHES:
                    truncated = f"Showing the first {SEARCH_MAX_MATCHES} matches. Narrow the search with path, glob or a longer query."
                    break
        if truncated:
            break
    result = {"query": query, "matches": matches, "files_searched": searched, "truncated": bool(truncated)}
    if truncated:
        result["note"] = truncated
    if matches:
        first = matches[0]
        result["next"] = (f"To see the code around a match, call read_workspace_file with its path and start_line, "
                          f"e.g. path=\"{first['path']}\" start_line={max(1, first['line'] - 10)}.")
    else:
        result["next"] = ("No match. Try a shorter or different word, drop glob or path, "
                          "or call find_files if you are looking for a file name. Do not repeat this same search.")
    if scoped:
        result["scope"] = scoped
        if not matches:
            result["next"] = ("No match inside the task scope. Try another word, or pass path=\".\" to read-search "
                              "the whole project. Do not repeat this same search.")
    return result


def _find_files(arguments):
    pattern = _plain(arguments.get("pattern")) or _plain(arguments.get("name")) or _plain(arguments.get("query"))
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError('No file name given. Pass {"pattern": "server.py"} or {"pattern": "*.ps1"}.')
    requested = _plain(arguments.get("path"))
    if requested and not safe_path(requested).is_dir():
        raise ValueError(f"Folder not found: {requested}. Leave path out to search the whole project.")
    bases, scoped = _search_bases(arguments)
    files, truncated, deadline = [], False, time.monotonic() + SEARCH_SECONDS
    for item in _walk_bases(bases, deadline):
        if item is None or time.monotonic() > deadline:  # checked for every file, also when no name matches
            truncated = True
            break
        if _name_matches(item, pattern):
            if len(files) >= FIND_MAX_FILES:
                truncated = True
                break
            files.append(rel(item).replace("\\", "/"))
    result = {"pattern": pattern.strip(), "files": files, "truncated": truncated}
    if truncated:
        result["note"] = "The list is not complete. Narrow it with path or a longer pattern."
    if not files and not truncated:
        result["next"] = ("No file with that name. Try a shorter part of the name, e.g. \"*update*\", "
                          "or search_files for text you expect inside it. Files in .gitignore are only found when "
                          "path names their folder. Do not repeat this same call.")
    if scoped:
        result["scope"] = scoped
        if not files:
            result["next"] = ("Not in the task scope. Pass path=\".\" to look in the whole project. "
                              "Do not repeat this same call.")
    return result


def _read_lines(path, data, start_line, max_lines):
    """One window of whole lines, with the line numbers that search_files reports."""
    lines = data.decode("utf-8-sig", errors="replace").splitlines()
    total = len(lines)
    start = max(1, min(start_line, max(total, 1)))
    want = max(1, min(max_lines or DEFAULT_READ_LINES, MAX_READ_LINES))
    picked, used = [], 0
    for line in lines[start - 1:start - 1 + want]:
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + f" ...[line cut, {len(line)} characters]"
        if picked and used + len(line) + 1 > READ_SLICE_BYTES:
            break
        picked.append(line)
        used += len(line) + 1
    end = start + len(picked) - 1
    eof = end >= total
    result = {"path": rel(path), "content": "\n".join(picked), "start_line": start, "end_line": end,
              "total_lines": total, "eof": eof}
    if not eof:
        result["next_start_line"] = end + 1
        result["more"] = (f"Showed lines {start}-{end} of {total}. For the next part call read_workspace_file "
                          f"with start_line={end + 1}. Do not repeat start_line={start}.")
    return result


def _line_endings(text):
    """"\r\n" when every line break of the file is Windows style, else "\n" (a mixed file is left as it is)."""
    crlf = text.count("\r\n")
    return "\r\n" if crlf and crlf == text.count("\n") else "\n"


def _hint_without_text(path, message):
    """For a config file whose values are masked on read: keep the line number of a "closest text" hint and
    drop the quoted file text, which could be a credential line."""
    if not _is_redacted_config(path):
        return message
    return re.sub(r'(The closest text is at line \d+): ".*"\. Call', r"\1. Call", message, flags=re.S)


def _closest_line(text, wanted):
    """Where the model probably meant: the file line most like the first real line of the text it looked for."""
    target = next((ln.strip() for ln in str(wanted).splitlines() if ln.strip()), "")
    lines = text.splitlines()
    if not target or len(lines) > 20000:
        return ""
    stripped = [ln.strip() for ln in lines]
    best = difflib.get_close_matches(target, [s for s in stripped if s], n=1, cutoff=0.6)
    if not best:
        return ""
    number = stripped.index(best[0]) + 1
    return (f" The closest text is at line {number}: \"{best[0][:120]}\". Call read_workspace_file with "
            f"start_line={max(1, number - 5)} and copy the exact lines from the result.")


def call_tool(name, arguments):
    """Return a JSON-serialisable dict. Raise ValueError for bad input (reported as isError)."""
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be an object.")

    if name.startswith("book_"):
        if name == "book_download":
            _check_scope(ROOT / "downloads" / "books" / "book", "downloads/books")
        return book_commander.call_tool(name, arguments, ROOT)

    if name == "repo_map":
        folder = _section(arguments)
        deadline = time.monotonic() + MAP_SECONDS
        return repo_map.build(ROOT, _relative(folder), _walk_files(folder, deadline), _read_regular, deadline)

    if name == "repo_note":
        section = _relative(_section(arguments))
        count = repo_map.add_note(ROOT, section, arguments.get("note"))
        return {"saved": True, "path": section, "notes_kept": count}

    if name == "set_task_scope":
        paths = arguments.get("paths")
        paths = [paths] if isinstance(paths, str) else paths
        if not isinstance(paths, list) or not paths:
            raise ValueError('No folders given. Pass {"paths": ["src", "tests"], "goal": "fix the login bug"}.')
        resolved = [safe_path(_plain(p)) for p in paths[:20]]
        if any(is_secret(p) for p in resolved):
            raise ValueError("A scope cannot name git internals or credential files.")
        current = repo_map.set_scope(ROOT, list(dict.fromkeys(_relative(p) for p in resolved)), arguments.get("goal"))
        missing = [_relative(p) for p in resolved if not p.exists()]
        return {"task_scope": current["paths"], "goal": current["goal"],
                "note": "Searches default to these paths. Writes outside them are refused. run_command is not limited by the scope.",
                **({"not_created_yet": missing} if missing else {})}

    if name == "clear_task_scope":
        previous = repo_map.clear_scope(ROOT)
        return {"cleared": previous["paths"] if previous else [], "note": "No task scope is set now."}

    if name == "run_command":
        if _readonly():
            raise ValueError("Running commands is switched off (ATLAS_COMMANDER_READONLY).")
        folder = safe_path(_plain(arguments.get("cwd")) or ".")
        if not folder.is_dir() or is_secret(folder) or EXCLUDED.intersection(folder.relative_to(ROOT).parts):
            raise ValueError(f"cwd '{arguments.get('cwd')}' is not a project folder.")
        current = repo_map.scope(ROOT)
        # Inside the scope, or above it (a test run from the project root is normal).
        if current and not (repo_map.in_scope(_relative(folder), current)
                            or any(folder in safe_path(p).parents for p in current["paths"])):
            raise ValueError(f"cwd is outside the task scope: {repo_map.describe(current)}. Nothing ran.")
        return run_checks.run(arguments.get("argv"), ROOT, folder, _int_arg(arguments, "timeout"))

    if name == "atlas_project_status":
        return {"project_root": str(ROOT), "files": {item: (ROOT / item).is_file() for item in KEY_FILES}}

    if name == "search_files":
        return _search_files(arguments)

    if name == "find_files":
        return _find_files(arguments)

    if name in ("list_workspace_files", "atlas_list_files"):
        requested = _requested_path(arguments) or "."
        directory = safe_path(requested)
        if not directory.is_dir():
            raise ValueError(f"Folder not found: {requested}. Root is {ROOT}; call list_workspace_files with no path to see it.")
        entries, truncated = [], False
        for item in sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if item.name in EXCLUDED or is_secret(item):
                continue
            if len(entries) >= MAX_LIST_ENTRIES:
                truncated = True
                break
            entries.append({"name": item.name, "type": "directory" if item.is_dir() else "file"})
        return {"path": rel(directory), "entries": entries, "truncated": truncated}

    if name in ("read_workspace_file", "atlas_read_file"):
        requested = _requested_path(arguments)
        if not requested:
            raise ValueError('No file path given. Pass {"path": "server.py"} or call list_workspace_files first.')
        path = safe_path(requested)
        _refuse_secret(path, requested)
        if not path.is_file():
            raise ValueError(f"File not found: {requested}. Root is {ROOT}; call list_workspace_files to see what exists.")
        size = path.stat().st_size  # check before reading: a huge file must not be loaded into memory
        if size > MAX_READ_FILE_BYTES:
            raise ValueError(f"File is {size} bytes; the read limit is {MAX_READ_FILE_BYTES}. Use search_files to find the part you need.")
        data = path.read_bytes()
        if b"\x00" in data[:4096]:
            raise ValueError(f"'{requested}' looks like a binary file; only text files can be read. Use verify_workspace_file for its size and hash.")
        start_line = _int_arg(arguments, "start_line", _int_arg(arguments, "line"))
        if start_line is not None and not _is_redacted_config(path):  # a config file always takes the masked path below
            return _read_lines(path, data, start_line, _int_arg(arguments, "max_lines", _int_arg(arguments, "limit")))
        # Redacted config files are small and must be parsed whole, so never slice them.
        if _is_redacted_config(path):
            text = _text_for_model(path, data)
            if text is None:
                raise ValueError(f"'{requested}' is a settings file that is not valid JSON, so its secret values cannot "
                                 "be masked. It is not shown. Ask the user to repair the file.")
            return {"path": rel(path), "content": text, "total_bytes": len(data), "eof": True}
        # Large files are returned in slices so the context is not blown and the model
        # is told explicitly that there is more and exactly how to fetch it.
        offset = max(0, min(_int_arg(arguments, "offset", 0), size))
        chunk = data[offset:offset + READ_SLICE_BYTES]
        if offset + len(chunk) < size and b"\n" in chunk:
            chunk = chunk[:chunk.rindex(b"\n") + 1]  # end on a whole line, so no line is cut in two
        end = offset + len(chunk)
        eof = end >= size
        first_line = data.count(b"\n", 0, offset) + 1
        result = {"path": rel(path), "content": chunk.decode("utf-8-sig", errors="replace"),
                  "start_byte": offset, "end_byte": end, "total_bytes": size, "eof": eof,
                  "start_line": first_line, "end_line": first_line + max(0, len(chunk.splitlines()) - 1)}
        if not eof:
            result["next_offset"] = end
            result["more"] = (f"Showed bytes {offset}-{end} of {size}; this is NOT the whole file. "
                              f"Call read_workspace_file again with offset={end} for the next part. "
                              f"Do not repeat offset={offset}. To jump to a known place, use search_files "
                              f"and then start_line.")
        return result

    if name == "verify_workspace_file":
        requested = _requested_path(arguments)
        if not requested:
            raise ValueError('No file path given. Pass {"path": "server.py"}.')
        path = safe_path(requested)
        _refuse_secret(path, requested)
        if not path.is_file():
            return {"path": rel(path), "verified": False, "check": "file_exists"}
        hasher, size = hashlib.sha256(), 0
        with path.open("rb") as handle:  # stream: verifying a big file must not load it whole
            for block in iter(lambda: handle.read(1 << 20), b""):
                hasher.update(block)
                size += len(block)
        digest = hasher.hexdigest()
        expected = str(arguments.get("sha256") or "").strip().lower()
        return {"path": rel(path), "size_bytes": size, "sha256": digest,
                "check": "file_exists_and_sha256" if expected else "file_exists",
                "expected_sha256": expected or None, "verified": (not expected) or expected == digest}

    if name == "patch_file":
        if _readonly():
            raise ValueError("Writing is switched off (ATLAS_COMMANDER_READONLY).")
        requested = _requested_path(arguments)
        old_text = arguments.get("old_text")
        new_text = arguments.get("new_text")
        if not requested:
            raise ValueError('No file path given. Pass {"path": "server.py", "old_text": "...", "new_text": "..."}.')
        if not isinstance(old_text, str) or not old_text:
            raise ValueError("'old_text' must be a non-empty string.")
        if not isinstance(new_text, str):
            raise ValueError("'new_text' must be a string.")
        path = safe_path(requested)
        if path == ROOT:
            raise ValueError("Give a file path, not the project root.")
        if is_secret(path) or EXCLUDED.intersection(path.relative_to(ROOT).parts):
            raise ValueError(f"'{requested}' is protected (git, credentials or build folders) and cannot be written.")
        _check_scope(path, requested)
        if path.is_dir():
            raise ValueError(f"'{requested}' is a folder.")
        if not path.is_file():
            raise ValueError(f"File not found: {requested}. Root is {ROOT}; call list_workspace_files to see what exists.")
        raw_bytes = path.read_bytes()
        if len(raw_bytes) > MAX_WRITE_BYTES:
            raise ValueError(f"File is {len(raw_bytes)} bytes; the write limit is {MAX_WRITE_BYTES}.")
        if b"\x00" in raw_bytes[:4096]:
            raise ValueError(f"'{requested}' looks like a binary file; only text files can be patched.")
        src_text = raw_bytes.decode("utf-8-sig", errors="replace")
        # A model sends "\n" line breaks. In a Windows-style file match with "\n" and put "\r\n" back after.
        eol = _line_endings(src_text)
        work = src_text.replace("\r\n", "\n") if eol == "\r\n" else src_text
        if eol == "\r\n":
            old_text, new_text = old_text.replace("\r\n", "\n"), new_text.replace("\r\n", "\n")
        count = work.count(old_text)
        if not count:
            raise ValueError(f"'old_text' not found in '{requested}'. Nothing was written."
                             + _hint_without_text(path, _closest_line(work, old_text)))
        changed_line = work.count("\n", 0, work.index(old_text)) + 1
        updated = work.replace(old_text, new_text, 1)
        if eol == "\r\n":
            updated = updated.replace("\n", "\r\n")
        if updated == src_text:
            raise ValueError("The edit changes nothing (old_text and new_text are the same). Nothing was written.")
        data = updated.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            raise ValueError(f"Patched content is {len(data)} bytes; the write limit is {MAX_WRITE_BYTES}.")
        _atomic_write_bytes(path, data)
        rel_p = rel(path)
        file_diff = _build_file_diff(rel_p, src_text, updated, created=False)
        return {
            "path": rel_p,
            "bytes_written": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "patched": True,
            "line": changed_line,
            **({"note": f"old_text is in the file {count} times. The first one (line {changed_line}) was replaced. "
                        "Add more of the surrounding lines to old_text to change another one."} if count > 1 else {}),
            "added_lines": file_diff["added"],
            "removed_lines": file_diff["removed"],
            "_ui_diff": file_diff,
        }

    if name == "replace_in_file":
        if _readonly():
            raise ValueError("Writing is switched off (ATLAS_COMMANDER_READONLY).")
        requested = _requested_path(arguments)
        diff_text = arguments.get("diff")
        if not requested:
            raise ValueError('No file path given. Pass {"path": "server.py", "diff": "<<<<<<< SEARCH ... >>>>>>> REPLACE"}.')
        if not isinstance(diff_text, str) or not diff_text.strip():
            raise ValueError("'diff' must be a non-empty SEARCH/REPLACE string.")
        path = safe_path(requested)
        if path == ROOT:
            raise ValueError("Give a file path, not the project root.")
        if is_secret(path) or EXCLUDED.intersection(path.relative_to(ROOT).parts):
            raise ValueError(f"'{requested}' is protected (git, credentials or build folders) and cannot be written.")
        _check_scope(path, requested)
        if path.is_dir():
            raise ValueError(f"'{requested}' is a folder.")
        if not path.is_file():
            raise ValueError(f"File not found: {requested}. Root is {ROOT}; call list_workspace_files to see what exists.")
        raw_bytes = path.read_bytes()
        if len(raw_bytes) > MAX_WRITE_BYTES:
            raise ValueError(f"File is {len(raw_bytes)} bytes; the write limit is {MAX_WRITE_BYTES}.")
        if b"\x00" in raw_bytes[:4096]:
            raise ValueError(f"'{requested}' looks like a binary file; only text files can be edited.")
        src_text = raw_bytes.decode("utf-8-sig", errors="replace")
        eol = _line_endings(src_text)
        work = src_text.replace("\r\n", "\n") if eol == "\r\n" else src_text
        try:
            updated, notes = replace_in_file.apply_search_replace(work, diff_text.replace("\r\n", "\n"))
        except replace_in_file.ReplaceError as exc:
            raise ValueError(_hint_without_text(path, str(exc)))
        if eol == "\r\n":
            updated = updated.replace("\n", "\r\n")
        data = updated.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            raise ValueError(f"Edited content is {len(data)} bytes; the write limit is {MAX_WRITE_BYTES}.")
        _atomic_write_bytes(path, data)
        rel_p = rel(path)
        file_diff = _build_file_diff(rel_p, src_text, updated, created=False)
        return {
            "path": rel_p,
            "bytes_written": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "patched": True,
            "notes": notes,
            "added_lines": file_diff["added"],
            "removed_lines": file_diff["removed"],
            "_ui_diff": file_diff,
        }

    if name in WRITE_TOOLS:
        if _readonly():
            raise ValueError("Writing is switched off (ATLAS_COMMANDER_READONLY).")
        requested = _requested_path(arguments)
        content = arguments.get("content")
        if not requested:
            raise ValueError('No file path given. Pass {"path": "notes.txt", "content": "..."}.')
        if not isinstance(content, str):
            raise ValueError("'content' must be a string.")
        data = content.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            raise ValueError(f"Content is {len(data)} bytes; the write limit is {MAX_WRITE_BYTES}.")
        path = safe_path(requested)
        if path == ROOT:
            raise ValueError("Give a file path, not the project root.")
        if is_secret(path) or EXCLUDED.intersection(path.relative_to(ROOT).parts):
            raise ValueError(f"'{requested}' is protected (git, credentials or build folders) and cannot be written.")
        _check_scope(path, requested)
        existed = path.exists()
        if path.is_dir():
            raise ValueError(f"'{requested}' is a folder.")
        if existed and not _overwrite_allowed(arguments, name):
            raise ValueError(f"'{requested}' already exists. Pass overwrite=true to replace it.")
        before_text = ""
        if existed:
            try:
                old_raw = path.read_bytes()
                if len(old_raw) <= MAX_WRITE_BYTES and b"\x00" not in old_raw[:4096]:
                    before_text = old_raw.decode("utf-8-sig", errors="replace")
            except OSError:
                before_text = ""
        _atomic_write_bytes(path, data)
        rel_p = rel(path)
        file_diff = _build_file_diff(rel_p, before_text, content, created=(not existed))
        return {
            "path": rel_p,
            "bytes_written": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "created": not existed,
            "overwritten": existed,
            "added_lines": file_diff["added"],
            "removed_lines": file_diff["removed"],
            "_ui_diff": file_diff,
        }

    if name == "web_search":
        if _offline():
            raise ValueError("Web search is switched off (ATLAS_COMMANDER_OFFLINE).")
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError('No query given. Pass {"query": "search words"}.')
        try:
            limit = max(1, min(10, int(arguments.get("max_results") or 5)))
        except (TypeError, ValueError):
            raise ValueError("max_results must be a number from 1 to 10.")
        try:
            results = _web_search(query, limit)
        except (OSError, ValueError) as exc:
            raise ValueError(str(exc) if isinstance(exc, ValueError) else f"Web search failed: {exc}")
        return {"query": query, "results": results}

    if name == "git_status":
        out = _git(["status", "--short", "--branch"])
        if out.get("available"):
            out["branch"] = _git(["branch", "--show-current"]).get("stdout", "").strip()
        return out

    if name == "git_diff":
        return _git(["diff", "--no-ext-diff", "--", "."])

    if name == "atlas_list_conversations":
        return _atlas_list_conversations(arguments)

    if name == "atlas_swarm_runs":
        return _atlas_swarm_runs(arguments)

    if name == "atlas_archive_item":
        return _atlas_archive_item(arguments)

    raise LookupError("Unknown Atlas tool: " + str(name))


def tool_result(result, is_error=False):
    if isinstance(result, dict):
        # Keep the model-facing JSON text free of the UI diff blob so we spend zero LLM context tokens.
        llm_view = {k: v for k, v in result.items() if k != "_ui_diff"}
        text = json.dumps(llm_view, ensure_ascii=False)
    else:
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    out = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if not is_error and isinstance(result, dict):
        out["structuredContent"] = result
    return out


def handle(message):
    request_id = message.get("id")
    method = message.get("method")

    if not isinstance(method, str):
        if request_id is not None:
            reply(request_id, error={"code": -32600, "message": "Invalid Request: 'method' must be a string"})
        return
    if request_id is None:
        return  # JSON-RPC notification: never answer it (notifications/* and any other id-less message)
    if method == "initialize":
        params = message.get("params")
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        reply(request_id, {"protocolVersion": asked if asked in SUPPORTED_PROTOCOLS else PROTOCOL,
                           "capabilities": {"tools": {"listChanged": False}},
                           "serverInfo": {"name": "atlas-commander", "version": VERSION}})
    elif method == "ping":
        reply(request_id, {})
    elif method == "tools/list":
        reply(request_id, {"tools": tool_definitions()})
    elif method == "tools/call":
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            reply(request_id, error={"code": -32602, "message": "Invalid params: expected an object with 'name' and 'arguments'"})
            return
        try:
            reply(request_id, tool_result(call_tool(params.get("name"), params.get("arguments") or {})))
        except LookupError as exc:
            reply(request_id, error={"code": -32602, "message": str(exc)})
        except Exception as exc:  # tool failures are results, not protocol errors
            reply(request_id, tool_result(f"{type(exc).__name__}: {exc}", is_error=True))
    else:
        reply(request_id, error={"code": -32601, "message": "Method not found: " + str(method)})


def _use_utf8_stdio():
    """JSON-RPC is UTF-8. On Windows the default console code page (cp1252) garbles or rejects
    non-ASCII file content, so force UTF-8 on the stdio streams."""
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main():
    if sys.argv[1:2] == ["--search-worker"]:
        return _search_worker()
    _use_utf8_stdio()
    log(f"root = {ROOT}")
    for line in sys.stdin:
        if not line.strip():
            continue
        request_id = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("Expected a JSON-RPC object.")
            request_id = message.get("id")
            handle(message)
        except Exception as exc:
            log(f"request failed: {type(exc).__name__}: {exc}")
            if request_id is not None:
                reply(request_id, error={"code": -32603, "message": str(exc)})


if __name__ == "__main__":
    main()
