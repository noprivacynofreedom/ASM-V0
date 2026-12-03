"""Atlas ARTIFACTS MCP server (stdio, newline-delimited JSON-RPC).

A thin wrapper over artifact_vault.Vault so every bot and every chat reads and
writes one shared file store through five tools. Standard library only (plus the
sibling artifact_vault), so the same file runs on the PC and, later, on the Pi.

Run:  python artifact_mcp.py

Env:
  ATLAS_ARTIFACT_VAULT_DIR   the vault folder. Default: ATLAS_DATA_DIR/ARTIFACTS,
                             else <this folder>/data/ARTIFACTS.
  ATLAS_ARTIFACT_AUTHOR      who the log credits for a write (each client names
                             itself). Default 'atlas'.

Approval tiers live in mcp_chat.TOOL_TIERS (list/read/history = read, write/edit = write).
A write must carry if_version: the 12-char version the caller read, or "new" for a
file that must not exist. A wrong version is an isError result that names the
current version, so the model reads again and retries.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import artifact_vault

HERE = Path(__file__).resolve().parent


def vault_dir(env=None):
    env = os.environ if env is None else env
    chosen = env.get("ATLAS_ARTIFACT_VAULT_DIR")
    if chosen:
        return Path(chosen)
    data = env.get("ATLAS_DATA_DIR")
    if data:
        return Path(data) / "ARTIFACTS"
    return HERE / "data" / "ARTIFACTS"


def author(env=None):
    env = os.environ if env is None else env
    return (env.get("ATLAS_ARTIFACT_AUTHOR") or "atlas").strip() or "atlas"


def log(msg):
    sys.stderr.write(f"[artifact_mcp] {msg}\n")
    sys.stderr.flush()


class Store:
    def __init__(self, root, who="atlas"):
        self.v = artifact_vault.Vault(root)
        self.who = who

    def artifact_list(self, a):
        return json.dumps(self.v.list(a.get("folder"), a.get("query")), ensure_ascii=False)

    def artifact_read(self, a):
        r = self.v.read(self._need(a, "path"), a.get("version"))
        return f"path: {r['path']}\nversion: {r['version']}\n\n{r['text']}"

    def artifact_write(self, a):
        if_version = a.get("if_version")
        if not if_version:
            raise artifact_vault.VaultError(
                "bad_request", "if_version is required: pass \"new\" for a new file, "
                "else the 12-char version you read")
        out = self.v.write(self._need(a, "path"), a.get("content", ""), if_version, self.who)
        return json.dumps(out, ensure_ascii=False)

    def artifact_edit(self, a):
        if_version = a.get("if_version")
        if not if_version:
            raise artifact_vault.VaultError(
                "bad_request", "if_version is required: the 12-char version you read")
        out = self.v.edit(self._need(a, "path"), self._need(a, "find"),
                          a.get("replace", ""), if_version, self.who)
        return json.dumps(out, ensure_ascii=False)

    def artifact_history(self, a):
        return json.dumps(self.v.history(self._need(a, "path")), ensure_ascii=False)

    @staticmethod
    def _need(a, key):
        val = a.get(key)
        if val is None or val == "":
            raise artifact_vault.VaultError("bad_request", f"{key} is required")
        return val


def _s(props=None, required=None):
    return {"type": "object", "properties": props or {}, "required": required or []}


_STR = {"type": "string"}
TOOLS = [
    ("artifact_list",
     "List artifacts with path, size, date and version. Filter by folder or by words in the path.",
     _s({"folder": _STR, "query": _STR})),
    ("artifact_read",
     "Read an artifact's text and its version. Pass version to read an older saved version.",
     _s({"path": _STR, "version": _STR}, ["path"])),
    ("artifact_write",
     "Write a whole file. if_version is the version you read, or \"new\" for a file that must not exist yet.",
     _s({"path": _STR, "content": _STR, "if_version": _STR}, ["path", "content", "if_version"])),
    ("artifact_edit",
     "Replace one exact text match in a file. Needs if_version. Fails if the text is absent or appears twice.",
     _s({"path": _STR, "find": _STR, "replace": _STR, "if_version": _STR},
        ["path", "find", "replace", "if_version"])),
    ("artifact_history",
     "List the saved versions of a file.",
     _s({"path": _STR}, ["path"])),
]
_TOOL_NAMES = {t[0] for t in TOOLS}


def handle(store, msg):
    """Return a response dict, or None for notifications."""
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "atlas-artifacts", "version": "1.0"}}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s in TOOLS]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in _TOOL_NAMES:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
        try:
            out = getattr(store, name)(args)
            result = {"content": [{"type": "text", "text": str(out)}]}
        except artifact_vault.VaultError as exc:
            text = f"{exc.code}: {exc}"
            if exc.code in ("conflict", "exists") and exc.current:
                text += f" (current version: {exc.current}; read again and retry)"
            result = {"content": [{"type": "text", "text": text}], "isError": True}
        except Exception as exc:  # noqa: BLE001
            result = {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main():
    root = vault_dir()
    store = Store(root, author())
    log(f"vault={root} author={store.who}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        resp = handle(store, msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
