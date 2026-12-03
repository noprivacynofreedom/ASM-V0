"""Atlas Brain MCP Server (stdio, newline-delimited JSON-RPC 2.0). Standard library only.

Single shared context, book/vault retrieval, task-lock, dead-code reference gate,
and zero-middleman auto-devlog / idea-stream hub for:
  - Atlas Chat (built-in `brain` MCP server)
  - Antigravity / Gemini CLI
  - Claude Code / Cursor / Codex

Tools & Approval Tiers (registered in `mcp_chat.TOOL_TIERS`):
  - `brain_repo_state`        (read)  : Fast <2 KB live git/locks/inbox/PR/ideas state (for coding turns)
  - `brain_search_knowledge`  (read)  : <5 ms SQLite FTS5 BM25 search across Obsidian notes, decisions & books
  - `brain_check_references`  (read)  : Cross-language symbol/file reference gate before dead-code removal
  - `brain_claim_task`        (write) : Lease-backed task & file ownership lock in STATE.json
  - `brain_release_task`      (write) : Release task lock + optional auto-DEVLOG prepend
  - `brain_log_devlog`        (write) : Prepend verified progress to DEVLOG.md (auto-rotates >15 to archive)
  - `brain_log_idea`          (write) : Silently record [IDEA], [WIP], or [DROPPED] to IDEA_STREAM.md
  - `brain_drop_inbox`        (write) : Append finalized spec/task into INBOX.md for automatic pickup
  - `brain_write_note`        (write) : Create/update/append a Markdown note in Obsidian vault + index it
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import brain_indexer  # noqa: E402

PROTOCOL = "2024-11-05"
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18"}


def _schema(props: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props or {}, "required": required or []}


TOOLS = [
    {
        "name": "brain_repo_state",
        "description": (
            "Fast (<2 KB) live repository state for coding turns: current git branch, HEAD, modified files, "
            "active STATE.json file locks, pending INBOX.md items, recent IDEA_STREAM.md pivots/drops, "
            "CodeRabbit PR digest, and latest DEVLOG.md entry. Call this first instead of loading books."
        ),
        "inputSchema": _schema({
            "refresh": {"type": "boolean", "description": "Refresh snapshot files on disk (default true)."},
        }),
    },
    {
        "name": "brain_search_knowledge",
        "description": (
            "Sub-millisecond SQLite FTS5 BM25 search over the Obsidian vault (architecture, decisions, notes), "
            "DEVLOG history, and full books (EPUB/MOBI/AZW3/PDF/MD). Returns cited excerpts without bloating context."
        ),
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Keywords, concept, API name, or question."},
                "scope": {
                    "type": "string",
                    "enum": list(brain_indexer.VALID_SCOPES),
                    "description": "Filter by 'books', 'decisions', 'notes', 'devlog', 'state', or 'all' (default).",
                },
                "limit": {"type": "integer", "description": "Max excerpts to return (1-15, default 5)."},
            },
            ["query"],
        ),
    },
    {
        "name": "brain_check_references",
        "description": (
            "Mandatory dead-code safety gate: scans Rust (.rs), Python (.py), HTML/JS/TS, PowerShell, and release "
            "bundle manifests for symbol or file references, flagging dynamic Tauri IPC, DOM onclick/id, and MCP "
            "TOOL_TIERS bindings before any code is quarantined or deleted."
        ),
        "inputSchema": _schema(
            {
                "symbol": {"type": "string", "description": "Function, class, tool name, or relative file path."},
                "include_tests": {"type": "boolean", "description": "Include test suite references (default true)."},
            },
            ["symbol"],
        ),
    },
    {
        "name": "brain_claim_task",
        "description": (
            "Claim a task and lock owned file paths in STATE.json (30-min auto-expiring lease) so parallel agents "
            "do not repeat work or overwrite each other's files."
        ),
        "inputSchema": _schema(
            {
                "task_id": {"type": "string", "description": "Short task identifier, e.g. 'fix-llm-fallback'."},
                "agent": {"type": "string", "description": "Your agent/model identifier, e.g. 'antigravity' or 'coder'."},
                "files": {"type": "array", "items": {"type": "string"}, "description": "Relative paths you will edit."},
                "summary": {"type": "string", "description": "Concise description of work in progress."},
                "ttl_seconds": {"type": "integer", "description": "Lock lease duration in seconds (default 1800)."},
                "force": {"type": "boolean", "description": "Override conflicting locks only if explicitly instructed."},
            },
            ["task_id", "agent"],
        ),
    },
    {
        "name": "brain_release_task",
        "description": (
            "Release a claimed task lock in STATE.json when finished, and optionally prepend a verified completion "
            "entry to DEVLOG.md + refresh 00-LIVE-STATE.md and CONTEXT_PACK.md."
        ),
        "inputSchema": _schema(
            {
                "task_id": {"type": "string", "description": "Task identifier passed to brain_claim_task."},
                "agent": {"type": "string", "description": "Agent releasing the lock."},
                "devlog_summary": {"type": "string", "description": "If set, prepends this summary to DEVLOG.md."},
                "files_changed": {"type": "array", "items": {"type": "string"}},
                "verification": {"type": "string", "description": "Compiler/test verification evidence, e.g. 'PASS (py_compile + 18 tests)'."},
                "next_step": {"type": "string", "description": "Exact next action for subsequent agents."},
            },
            ["task_id"],
        ),
    },
    {
        "name": "brain_log_devlog",
        "description": (
            "Zero-middleman auto-handoff: prepend a timestamped progress entry to DEVLOG.md (auto-rotating entries "
            "past 15 into DEVLOG_ARCHIVE.md), sync ctx_sync, and regenerate 00-LIVE-STATE.md + CONTEXT_PACK.md."
        ),
        "inputSchema": _schema(
            {
                "agent": {"type": "string", "description": "Agent/model name."},
                "summary": {"type": "string", "description": "What was built, fixed, or decided."},
                "files_changed": {"type": "array", "items": {"type": "string"}},
                "verification": {"type": "string", "description": "PASS/FAIL + commands run."},
                "next_step": {"type": "string", "description": "Concrete next step for the next AI session."},
            },
            ["agent", "summary"],
        ),
    },
    {
        "name": "brain_log_idea",
        "description": (
            "Passive idea & pivot capture: silently record a user idea [IDEA], unfinished thought [WIP], or "
            "cancelled direction [DROPPED] into IDEA_STREAM.md so nothing is forgotten or resurrected."
        ),
        "inputSchema": _schema(
            {
                "text": {"type": "string", "description": "The idea, unfinished work note, or dropped direction."},
                "tag": {"type": "string", "enum": ["IDEA", "WIP", "DROPPED"], "description": "Status tag (default IDEA)."},
                "source": {"type": "string", "description": "Origin (e.g. 'user', 'antigravity', 'atlas-chat')."},
            },
            ["text"],
        ),
    },
    {
        "name": "brain_drop_inbox",
        "description": "Append a structured task or feature direction straight into INBOX.md for automatic agent pickup.",
        "inputSchema": _schema(
            {
                "title": {"type": "string", "description": "Short heading for the inbox item."},
                "body": {"type": "string", "description": "Actionable bullet points or specification."},
                "source": {"type": "string", "description": "Who queued it."},
            },
            ["title", "body"],
        ),
    },
    {
        "name": "brain_write_note",
        "description": (
            "Write or append a structured Markdown note in the Obsidian Brain vault ('01-Architecture', "
            "'02-Decisions', '03-Books', '04-Quarantine') and immediately index it into SQLite FTS5."
        ),
        "inputSchema": _schema(
            {
                "title": {"type": "string", "description": "Note title."},
                "content": {"type": "string", "description": "Markdown body."},
                "folder": {"type": "string", "enum": list(brain_indexer.VAULT_FOLDERS)},
                "target": {"type": "string", "enum": ["repo", "data"], "description": "'repo' (docs/brain, git-tracked) or 'data' (<ATLAS_DATA_DIR>/AtlasBrain)."},
                "append": {"type": "boolean", "description": "Append to existing note instead of replacing (default false)."},
                "tags": {"type": "array", "items": {"type": "string"}},
                "source": {"type": "string"},
            },
            ["title", "content"],
        ),
    },
]


def _format_search_results(res: dict) -> str:
    hits = res.get("results") or []
    if not hits:
        return f"No matches in Brain ({res.get('scope')}) for \"{res.get('query')}\" ({res.get('duration_ms')} ms)."
    lines = [
        f"Brain FTS5 Results for \"{res['query']}\" (scope={res['scope']}, {len(hits)} hits in {res['duration_ms']} ms):"
    ]
    for idx, h in enumerate(hits, 1):
        lines.append(
            f"\n[{idx}] [{h['title']} — {h['section']}] ({h['scope']} · {h['source_path']} · score={h['score']})\n{h['excerpt']}"
        )
    return "\n".join(lines)


def dispatch_tool(name: str, args: dict) -> str:
    args = args if isinstance(args, dict) else {}
    data_dir = os.environ.get("ATLAS_DATA_DIR") or None
    repo_root = os.environ.get("ATLAS_BRAIN_REPO") or os.environ.get("ATLAS_PROJECT_ROOT") or None

    if name == "brain_repo_state":
        st = brain_indexer.repo_state(data_dir=data_dir, repo_root=repo_root, refresh=bool(args.get("refresh", True)))
        return st["markdown"]

    if name == "brain_search_knowledge":
        res = brain_indexer.search_knowledge(
            query=str(args.get("query") or ""),
            scope=str(args.get("scope") or "all"),
            limit=int(args.get("limit") or 5),
            data_dir=data_dir,
            repo_root=repo_root,
            auto_sync=True,
        )
        return _format_search_results(res)

    if name == "brain_check_references":
        res = brain_indexer.check_references(
            symbol=str(args.get("symbol") or ""),
            repo_root=repo_root,
            include_tests=bool(args.get("include_tests", True)),
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    if name == "brain_claim_task":
        res = brain_indexer.claim_task(
            task_id=str(args.get("task_id") or ""),
            agent=str(args.get("agent") or "agent"),
            files=args.get("files") if isinstance(args.get("files"), list) else [],
            summary=str(args.get("summary") or ""),
            ttl_seconds=int(args.get("ttl_seconds") or brain_indexer.DEFAULT_LOCK_TTL),
            force=bool(args.get("force", False)),
            data_dir=data_dir,
            repo_root=repo_root,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    if name == "brain_release_task":
        res = brain_indexer.release_task(
            task_id=str(args.get("task_id") or ""),
            agent=str(args.get("agent") or ""),
            devlog_summary=str(args.get("devlog_summary") or ""),
            files_changed=args.get("files_changed") if isinstance(args.get("files_changed"), list) else None,
            verification=str(args.get("verification") or ""),
            next_step=str(args.get("next_step") or ""),
            data_dir=data_dir,
            repo_root=repo_root,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    if name == "brain_log_devlog":
        res = brain_indexer.prepend_devlog(
            agent=str(args.get("agent") or "agent"),
            summary=str(args.get("summary") or ""),
            files_changed=args.get("files_changed") if isinstance(args.get("files_changed"), list) else [],
            verification=str(args.get("verification") or "PASS"),
            next_step=str(args.get("next_step") or ""),
            data_dir=data_dir,
            repo_root=repo_root,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    if name == "brain_log_idea":
        res = brain_indexer.log_idea_stream(
            text=str(args.get("text") or ""),
            tag=str(args.get("tag") or "IDEA"),
            source=str(args.get("source") or "agent"),
            data_dir=data_dir,
            repo_root=repo_root,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    if name == "brain_drop_inbox":
        res = brain_indexer.append_inbox(
            title=str(args.get("title") or ""),
            body=str(args.get("body") or ""),
            source=str(args.get("source") or "agent"),
            data_dir=data_dir,
            repo_root=repo_root,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    if name == "brain_write_note":
        res = brain_indexer.write_vault_note(
            title=str(args.get("title") or ""),
            content=str(args.get("content") or ""),
            folder=str(args.get("folder") or "02-Decisions"),
            target=str(args.get("target") or "repo"),
            append=bool(args.get("append", False)),
            tags=args.get("tags") if isinstance(args.get("tags"), list) else [],
            source=str(args.get("source") or "agent"),
            data_dir=data_dir,
            repo_root=repo_root,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    raise KeyError(f"Unknown brain tool: {name}")


def handle_rpc(msg: dict) -> dict | None:
    rid = msg.get("id")
    method = msg.get("method")
    if rid is None:
        return None
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {
            "protocolVersion": asked if asked in SUPPORTED_PROTOCOLS else PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "atlas-brain", "version": "1.0.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            text = dispatch_tool(tname, targs)
            result = {"content": [{"type": "text", "text": text}], "isError": False}
        except KeyError as exc:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": str(exc)}}
        except Exception as exc:
            result = {"content": [{"type": "text", "text": f"ERROR: {type(exc).__name__}: {exc}"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main() -> int:
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            resp = handle_rpc(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n")
                sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
