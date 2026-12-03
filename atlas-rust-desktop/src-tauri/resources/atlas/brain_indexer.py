"""Unified Obsidian Vault + SQLite FTS5 Knowledge Brain, Task Locks & Dead-Code Gate.

Standard library only (reuses `books.py` for EPUB/MOBI/AZW3/FB2/RTF/ODT and optional
PyMuPDF/pypdf for PDF). Designed for sub-millisecond agent orientation and retrieval:

1. Hybrid Vault Layout:
   - Repo Vault (`<repo>/docs/brain/`): Git-tracked Markdown notes for architecture,
     decisions, quarantine logs, `00-Live-State/00-LIVE-STATE.md` (<2 KB), and
     `00-Live-State/CONTEXT_PACK.md` (<250 lines for web chat drag-and-drop).
   - Data Vault (`<ATLAS_DATA_DIR>/AtlasBrain/`): Outside git; holds `brain.db`
     (SQLite WAL + FTS5 BM25 index), `_raw_books/`, personal notes, plus indexes
     books imported into `<ATLAS_DATA_DIR>/.atlas/knowledge/`.
2. Scope Isolation:
   - `repo_state()` returns ONLY live git/task/PR/inbox state (<2 KB) so coding bots
     never suffer context bloat from books.
   - `search_knowledge(query, scope=...)` queries `brain.db` FTS5 across `notes`,
     `decisions`, `books`, `devlog`, or `all` in <5 ms with chapter/heading citations.
3. Zero-Middleman Coordination & Safety:
   - `claim_task` / `release_task`: Lease-backed file & branch locks (`STATE.json`).
   - `check_references`: Cross-language symbol/file reference gate across Rust, Python,
     HTML/JS/TS, PowerShell, and bundle manifests before dead-code quarantine/removal.
   - `prepend_devlog`: Prepends newest entry to `DEVLOG.md` and rotates entries >15
     to `DEVLOG_ARCHIVE.md` so agent auto-orient stays fast forever.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import books  # noqa: E402
try:
    import ctx_sync  # noqa: E402
except ImportError:
    ctx_sync = None

VAULT_FOLDERS = (
    "00-Live-State",
    "01-Architecture",
    "02-Decisions",
    "03-Books",
    "04-Quarantine",
)
VALID_SCOPES = ("all", "notes", "decisions", "books", "devlog", "state")
CHUNK_TARGET_CHARS = 2200
CHUNK_OVERLAP_CHARS = 220
DEFAULT_LOCK_TTL = 1800  # 30 minutes
MAX_DEVLOG_ENTRIES = 15

_STATE_LOCK = threading.RLock()
_DB_LOCK = threading.RLock()

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\brpa_[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bxai-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{20,}"),
    re.compile(r"(?i)(\b(?:api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?)([^\s'\",;]{12,})"),
)

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}", re.UNICODE)
_STOPWORDS = frozenset(
    "the and for are but not you your with this that from have has had was were will would "
    "could should can our out about into than then them they their there what when where which "
    "while who why how all any each its also just like more most some such only own same very "
    "does did done been being over under here both few other off too yes use using get got".split()
)

_SCAN_SKIP_DIRS = frozenset({
    ".git", "node_modules", "target", "dist", "__pycache__", ".venv", "venv",
    "runtime", "backups", "exports", "build-logs", ".atlas", ".atlas-patch-audit",
    ".claude", "core-staging", "build-tools", "swarm-workspaces", "swarm-output",
    "_raw_books", "04-Quarantine",
})
_SCAN_EXTS = frozenset({
    ".rs", ".py", ".html", ".htm", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".css",
    ".ps1", ".json", ".toml", ".yaml", ".yml", ".nsi", ".nsh", ".txt", ".sh",
})


def scrub_secrets(text: str) -> str:
    """Redact API keys, tokens, and credentials before persisting to shared Markdown or logs."""
    out = str(text or "")
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(r"\1[REDACTED]", out)
        elif pat.groups == 1:
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def _now_nzdt_str() -> str:
    tz = datetime.timezone(datetime.timedelta(hours=13), name="NZDT")
    return datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M NZDT")


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _within(root: Path, candidate: Path) -> bool:
    r = os.path.normcase(os.path.realpath(str(root)))
    c = os.path.normcase(os.path.realpath(str(candidate)))
    return c == r or c.startswith(r.rstrip("\\/") + os.sep)


def find_repo_root(hint: str | Path | None = None) -> Path | None:
    """Locate the active git repository root (works for worktrees where .git is a file too)."""
    candidates = []
    if hint:
        candidates.append(Path(hint))
    for env_name in ("ATLAS_BRAIN_REPO", "ATLAS_PROJECT_ROOT"):
        val = os.environ.get(env_name, "").strip()
        if val:
            candidates.append(Path(val))
    candidates.append(Path.cwd())
    candidates.append(HERE)

    seen = set()
    for start in candidates:
        try:
            cur = start.resolve()
        except OSError:
            continue
        for parent in [cur] + list(cur.parents):
            key = os.path.normcase(str(parent))
            if key in seen:
                continue
            seen.add(key)
            git_marker = parent / ".git"
            if git_marker.exists():
                return parent
    return None


def resolve_paths(data_dir: str | Path | None = None, repo_root: str | Path | None = None, vault_override: str | Path | None = None) -> dict:
    """Return canonical paths for hybrid repo-vault + data-vault + SQLite brain.db + STATE.json."""
    repo = find_repo_root(repo_root)
    raw_data = str(data_dir or os.environ.get("ATLAS_DATA_DIR") or "").strip()
    if raw_data:
        ddir = Path(raw_data).resolve()
    elif repo is not None:
        ddir = repo / ".atlas"
    else:
        ddir = HERE / "data"

    raw_vault = str(vault_override or os.environ.get("ATLAS_BRAIN_VAULT") or "").strip()
    data_vault = Path(raw_vault).resolve() if raw_vault else (ddir / "AtlasBrain")
    repo_vault = (repo / "docs" / "brain") if repo is not None else None

    db_env = os.environ.get("ATLAS_BRAIN_DB", "").strip()
    db_path = Path(db_env).resolve() if db_env else (data_vault / "brain.db")

    state_dir = (repo / ".atlas") if repo is not None else data_vault
    state_path = state_dir / "brain_state.json"
    library_dir = ddir / ".atlas" / "knowledge" if ddir.name != ".atlas" else (ddir / "knowledge")

    return {
        "repo_root": repo,
        "data_dir": ddir,
        "repo_vault": repo_vault,
        "data_vault": data_vault,
        "db_path": db_path,
        "state_path": state_path,
        "library_dir": library_dir,
    }


def ensure_vault_structure(paths: dict) -> None:
    """Ensure Obsidian folder hierarchy exists in both data_vault and repo_vault (if in a repo)."""
    dv: Path = paths["data_vault"]
    for sub in VAULT_FOLDERS:
        (dv / sub).mkdir(parents=True, exist_ok=True)
    (dv / "03-Books" / "_raw_books").mkdir(parents=True, exist_ok=True)

    rv: Path | None = paths.get("repo_vault")
    if rv is not None:
        for sub in VAULT_FOLDERS:
            (rv / sub).mkdir(parents=True, exist_ok=True)


# ---------- Markdown, Obsidian Frontmatter/Tags & Book Extraction ----------

def _parse_markdown_metadata(text: str) -> tuple[str, str]:
    """Extract (title_override, space_joined_tags_and_links) from YAML frontmatter, #tags, and [[wikilinks]]."""
    title = ""
    tags: set[str] = set()
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, min(len(lines), 45)):
            line = lines[i].strip()
            if line == "---":
                break
            m_title = re.match(r"^title\s*:\s*['\"]?(.+?)['\"]?\s*$", line, re.I)
            if m_title and not title:
                title = m_title.group(1).strip()
            m_tags = re.match(r"^tags\s*:\s*\[([^\]]*)\]", line, re.I)
            if m_tags:
                for t in m_tags.group(1).split(","):
                    clean = t.strip().strip("'\"#")
                    if clean:
                        tags.add(clean.lower())
    for h in lines[:30]:
        if h.startswith("# ") and not title:
            title = h[2:].strip()[:160]
            break
    for wl in re.findall(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]", text):
        clean = wl.strip()
        if clean:
            tags.add(clean.lower())
    for ht in re.findall(r"(?:^|\s)#([A-Za-z][A-Za-z0-9_/-]{1,40})\b", text):
        tags.add(ht.lower())
    return title, " ".join(sorted(tags))[:600]


def _chunk_text_sections(text: str, default_section: str = "Overview") -> list[tuple[str, str]]:
    """Split Markdown/plain text by headings, then into paragraph-aware ~2200-char chunks."""
    text = str(text or "").strip()
    if not text:
        return []
    sections: list[tuple[str, list[str]]] = [(default_section, [])]
    for line in text.splitlines():
        m = re.match(r"^(#{1,3})\s+(.+)$", line.strip())
        if m:
            heading = m.group(2).strip()[:140]
            if sections[-1][1]:
                sections.append((heading, [line]))
            else:
                sections[-1] = (heading, [line])
        else:
            sections[-1][1].append(line)

    out: list[tuple[str, str]] = []
    for sec_title, sec_lines in sections:
        body = "\n".join(sec_lines).strip()
        if not body:
            continue
        pos = 0
        part_no = 1
        while pos < len(body):
            end = min(len(body), pos + CHUNK_TARGET_CHARS)
            if end < len(body):
                cut = max(
                    body.rfind("\n\n", pos + CHUNK_TARGET_CHARS // 2, end),
                    body.rfind("\n", pos + CHUNK_TARGET_CHARS // 2, end),
                    body.rfind(". ", pos + CHUNK_TARGET_CHARS // 2, end),
                )
                if cut > pos:
                    end = cut + 1
            piece = body[pos:end].strip()
            if piece:
                label = sec_title if part_no == 1 and end >= len(body) else f"{sec_title} (p.{part_no})"
                out.append((label[:160], piece))
                part_no += 1
            if end >= len(body):
                break
            pos = max(pos + 1, end - CHUNK_OVERLAP_CHARS)
    return out


def _extract_pdf_book(name: str, raw: bytes) -> dict:
    pages: list[str] = []
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(stream=raw, filetype="pdf")
        pages = [(p.get_text("text") or "").strip() for p in doc]
    except ImportError:
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            pages = [(p.extract_text() or "").strip() for p in reader.pages]
        except ImportError as exc:
            raise ValueError("PDF indexing requires PyMuPDF or pypdf") from exc
    if not "".join(pages).strip():
        raise ValueError("No extractable text in PDF")
    sections, first, cur = [], 1, []
    for n, txt in enumerate(pages, 1):
        if cur and sum(map(len, cur)) + len(txt) > books.PART_CHARS:
            sections.append((f"Pages {first}-{n - 1}" if n - 1 > first else f"Page {first}", "\n\n".join(cur)))
            first, cur = n, []
        if txt:
            cur.append(txt)
    if cur:
        sections.append((f"Pages {first}-{len(pages)}" if len(pages) > first else f"Page {first}", "\n\n".join(cur)))
    return books.make_book(Path(name).stem, sections)


def _classify_md_scope(path: Path) -> str:
    parts_lower = [p.lower() for p in path.parts]
    name_lower = path.name.lower()
    if "devlog" in name_lower:
        return "devlog"
    if any("00-live-state" in p for p in parts_lower):
        return "state"
    if any("02-decisions" in p or "04-quarantine" in p for p in parts_lower) or name_lower in ("agents.md", "claude.md", "gemini.md", "repo_map.md"):
        return "decisions"
    if any("03-books" in p for p in parts_lower):
        return "books"
    return "notes"


# ---------- SQLite FTS5 Index ----------

def _connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sources (
            source_key TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            title TEXT NOT NULL,
            source_path TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            chunk_count INTEGER NOT NULL,
            indexed_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            source_key UNINDEXED,
            scope,
            title,
            section,
            source_path UNINDEXED,
            tags,
            body,
            tokenize='porter unicode61'
        )
        """
    )
    return conn


def _iter_indexable_items(paths: dict) -> list[dict]:
    """Discover all Markdown notes, raw books, and Atlas Library books across both vaults."""
    items: list[dict] = []
    seen_real: set[str] = set()

    def _add_file(fp: Path, kind: str, scope_override: str = "", key_prefix: str = "file") -> None:
        try:
            real = os.path.normcase(os.path.realpath(str(fp)))
            st = fp.stat()
        except OSError:
            return
        if real in seen_real or st.st_size == 0:
            return
        seen_real.add(real)
        items.append({
            "source_key": f"{key_prefix}:{real}",
            "path": fp,
            "kind": kind,
            "scope": scope_override or (_classify_md_scope(fp) if kind == "md" else "books"),
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
        })

    # 1. Repo-level core memory files + repo_vault (docs/brain)
    repo: Path | None = paths.get("repo_root")
    if repo is not None:
        for root_doc in ("REPO_MAP.md", "DEVLOG.md", "HANDOFF.md", "SPEC.md", "AUDIT_REPORT.md", "IDEA_STREAM.md", "INBOX.md"):
            cand = repo / root_doc
            if cand.is_file():
                _add_file(cand, "md")
        rv: Path | None = paths.get("repo_vault")
        if rv is not None and rv.is_dir():
            for fp in sorted(rv.rglob("*")):
                if not fp.is_file() or any(part.startswith(".") for part in fp.relative_to(rv).parts):
                    continue
                ext = fp.suffix.lower()
                if ext in (".md", ".markdown", ".txt") and "_raw_books" not in fp.parts:
                    _add_file(fp, "md")
                elif ext in (books.BOOK_EXT | {".pdf", ".txt", ".md"}) and "_raw_books" in fp.parts:
                    _add_file(fp, "book" if ext in (books.BOOK_EXT | {".pdf"}) else "md", scope_override="books")

    # 2. Data vault (<ATLAS_DATA_DIR>/AtlasBrain)
    dv: Path = paths["data_vault"]
    if dv.is_dir():
        for fp in sorted(dv.rglob("*")):
            if not fp.is_file() or any(part.startswith(".") for part in fp.relative_to(dv).parts):
                continue
            ext = fp.suffix.lower()
            if ext in (".md", ".markdown", ".txt") and "_raw_books" not in fp.parts:
                _add_file(fp, "md")
            elif ext in (books.BOOK_EXT | {".pdf", ".txt", ".md"}) and "_raw_books" in fp.parts:
                _add_file(fp, "book" if ext in (books.BOOK_EXT | {".pdf"}) else "md", scope_override="books")

    # 3. Atlas Chat Knowledge Library (<ATLAS_DATA_DIR>/.atlas/knowledge)
    lib_dir: Path = paths["library_dir"]
    lib_index = lib_dir / "index.json"
    if lib_index.is_file():
        try:
            idx_data = json.loads(lib_index.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            idx_data = {}
        for entry in (idx_data.get("items") or []) if isinstance(idx_data, dict) else []:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            item_id = str(entry["id"])
            if not re.fullmatch(r"[a-f0-9]{20}", item_id):
                continue
            chapters_fp = lib_dir / f"{item_id}.chapters.json"
            source_fp = lib_dir / f"{item_id}.source"
            if chapters_fp.is_file():
                try:
                    st = chapters_fp.stat()
                except OSError:
                    continue
                items.append({
                    "source_key": f"atlas_lib_book:{item_id}",
                    "path": chapters_fp,
                    "kind": "chapters_json",
                    "scope": "books",
                    "title_hint": str(entry.get("title") or entry.get("name") or item_id),
                    "display_path": f"atlas-library://{entry.get('name') or item_id}",
                    "mtime_ns": st.st_mtime_ns,
                    "size": st.st_size,
                })
            elif source_fp.is_file():
                try:
                    st = source_fp.stat()
                except OSError:
                    continue
                items.append({
                    "source_key": f"atlas_lib_src:{item_id}",
                    "path": source_fp,
                    "kind": "md",
                    "scope": "notes",
                    "title_hint": str(entry.get("name") or item_id),
                    "display_path": f"atlas-library://{entry.get('name') or item_id}",
                    "mtime_ns": st.st_mtime_ns,
                    "size": st.st_size,
                })
    return items


def _load_item_chunks(item: dict) -> tuple[str, str, list[tuple[str, str, str]]]:
    """Return (title, sha256, [(section, tags, body), ...]) for one discovered item."""
    fp: Path = item["path"]
    kind = item["kind"]
    raw = fp.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()

    if kind == "chapters_json":
        book = json.loads(raw.decode("utf-8", errors="replace"))
        title = str(book.get("title") or item.get("title_hint") or fp.stem)[:200]
        chunks_out: list[tuple[str, str, str]] = []
        for ch_idx, ch in enumerate(book.get("chapters") or [], 1):
            ch_title = str(ch.get("title") or f"Chapter {ch_idx}")[:120]
            for sec_label, piece in _chunk_text_sections(ch.get("text") or "", f"Ch.{ch_idx}: {ch_title}"):
                chunks_out.append((sec_label, "book", piece))
        return title, digest, chunks_out

    if kind == "book":
        ext = fp.suffix.lower()
        book = _extract_pdf_book(fp.name, raw) if ext == ".pdf" else books.load(fp.name, raw)
        title = str(book.get("title") or fp.stem)[:200]
        chunks_out = []
        for ch_idx, ch in enumerate(book.get("chapters") or [], 1):
            ch_title = str(ch.get("title") or f"Chapter {ch_idx}")[:120]
            for sec_label, piece in _chunk_text_sections(ch.get("text") or "", f"Ch.{ch_idx}: {ch_title}"):
                chunks_out.append((sec_label, "book", piece))
        return title, digest, chunks_out

    text = raw.decode("utf-8", errors="replace")
    meta_title, tags = _parse_markdown_metadata(text)
    title = (item.get("title_hint") or meta_title or fp.stem)[:200]
    chunks_out = [(sec, tags, piece) for sec, piece in _chunk_text_sections(text, title)]
    return title, digest, chunks_out


def sync_index(data_dir: str | Path | None = None, repo_root: str | Path | None = None, force: bool = False) -> dict:
    """Incrementally index changed/new notes & books into SQLite FTS5 `brain.db`."""
    started = time.perf_counter()
    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    ensure_vault_structure(paths)
    discovered = _iter_indexable_items(paths)

    indexed = 0
    skipped = 0
    removed = 0
    errors: list[str] = []

    with _DB_LOCK:
        conn = _connect_db(paths["db_path"])
        try:
            existing = {
                row["source_key"]: (row["mtime_ns"], row["size"], row["sha256"])
                for row in conn.execute("SELECT source_key, mtime_ns, size, sha256 FROM sources")
            }
            live_keys = {it["source_key"] for it in discovered}

            with conn:
                # Prune deleted sources
                for stale_key in set(existing) - live_keys:
                    conn.execute("DELETE FROM chunks_fts WHERE source_key = ?", (stale_key,))
                    conn.execute("DELETE FROM sources WHERE source_key = ?", (stale_key,))
                    removed += 1

                for item in discovered:
                    skey = item["source_key"]
                    prev = existing.get(skey)
                    if not force and prev and prev[0] == item["mtime_ns"] and prev[1] == item["size"]:
                        skipped += 1
                        continue
                    try:
                        title, sha, chunk_rows = _load_item_chunks(item)
                    except Exception as exc:
                        errors.append(f"{item['path'].name}: {exc}")
                        continue
                    display_path = str(item.get("display_path") or item["path"])
                    if paths["repo_root"] and not item.get("display_path"):
                        try:
                            if _within(paths["repo_root"], item["path"]):
                                display_path = item["path"].resolve().relative_to(paths["repo_root"].resolve()).as_posix()
                        except Exception:
                            pass

                    conn.execute("DELETE FROM chunks_fts WHERE source_key = ?", (skey,))
                    if chunk_rows:
                        conn.executemany(
                            "INSERT INTO chunks_fts (source_key, scope, title, section, source_path, tags, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            [(skey, item["scope"], title, sec, display_path, tags, body) for sec, tags, body in chunk_rows],
                        )
                    conn.execute(
                        """
                        INSERT INTO sources (source_key, scope, title, source_path, mtime_ns, size, sha256, chunk_count, indexed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source_key) DO UPDATE SET
                            scope=excluded.scope, title=excluded.title, source_path=excluded.source_path,
                            mtime_ns=excluded.mtime_ns, size=excluded.size, sha256=excluded.sha256,
                            chunk_count=excluded.chunk_count, indexed_at=excluded.indexed_at
                        """,
                        (skey, item["scope"], title, display_path, item["mtime_ns"], item["size"], sha, len(chunk_rows), time.time()),
                    )
                    indexed += 1

            totals = conn.execute("SELECT COUNT(*) AS sources, COALESCE(SUM(chunk_count), 0) AS chunks FROM sources").fetchone()
        finally:
            conn.close()

    return {
        "ok": True,
        "db_path": str(paths["db_path"]),
        "indexed": indexed,
        "unchanged": skipped,
        "removed": removed,
        "total_sources": int(totals["sources"] or 0),
        "total_chunks": int(totals["chunks"] or 0),
        "errors": errors[:10],
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
    }


def build_fts_queries(raw_query: str) -> tuple[str, str]:
    """Build safe (strict_and_query, broad_or_query) strings for SQLite FTS5 MATCH."""
    raw_tokens = [t.lower() for t in _FTS_TOKEN_RE.findall(str(raw_query or ""))]
    if not raw_tokens:
        return "", ""
    filtered = [t for t in raw_tokens if t not in _STOPWORDS] or raw_tokens
    # Deduplicate preserving order, cap at 12 terms
    unique: list[str] = []
    for t in filtered:
        if t not in unique:
            unique.append(t)
        if len(unique) >= 12:
            break

    def _fmt(tok: str) -> str:
        return f'"{tok}"*' if len(tok) >= 4 else f'"{tok}"'

    parts = [_fmt(t) for t in unique]
    return " AND ".join(parts), " OR ".join(parts)


def search_knowledge(
    query: str,
    scope: str = "all",
    limit: int = 5,
    data_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    auto_sync: bool = True,
) -> dict:
    """Sub-millisecond BM25 search over indexed Obsidian notes, decisions, devlogs, and books."""
    scope_norm = str(scope or "all").strip().lower()
    if scope_norm not in VALID_SCOPES:
        raise ValueError(f"Invalid scope '{scope}'. Expected one of: {', '.join(VALID_SCOPES)}")
    lim = max(1, min(20, int(limit or 5)))
    and_q, or_q = build_fts_queries(query)
    if not and_q:
        raise ValueError("Search query needs at least one 2+ character word or identifier.")

    if auto_sync:
        sync_index(data_dir=data_dir, repo_root=repo_root, force=False)

    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    started = time.perf_counter()
    results: list[dict] = []
    seen_rowids: set[int] = set()

    sql_base = """
        SELECT rowid, scope, title, section, source_path, tags, body,
               bm25(chunks_fts, 0.0, 0.5, 3.0, 2.0, 0.0, 2.5, 1.0) AS rank_score
        FROM chunks_fts
        WHERE chunks_fts MATCH ?
    """
    if scope_norm != "all":
        sql_base += " AND scope = ?"
    sql_base += " ORDER BY rank_score LIMIT ?"

    with _DB_LOCK:
        conn = _connect_db(paths["db_path"])
        try:
            for match_expr in (and_q, or_q):
                if not match_expr or len(results) >= lim:
                    break
                params = (match_expr, scope_norm, lim) if scope_norm != "all" else (match_expr, lim)
                for row in conn.execute(sql_base, params):
                    rid = int(row["rowid"])
                    if rid in seen_rowids:
                        continue
                    seen_rowids.add(rid)
                    body_text = str(row["body"] or "")
                    excerpt = body_text if len(body_text) <= 950 else body_text[:947].rsplit(" ", 1)[0] + "..."
                    results.append({
                        "scope": row["scope"],
                        "title": row["title"],
                        "section": row["section"],
                        "source_path": row["source_path"],
                        "tags": row["tags"],
                        "score": round(-float(row["rank_score"] or 0.0), 4),
                        "excerpt": excerpt,
                    })
                    if len(results) >= lim:
                        break
        finally:
            conn.close()

    return {
        "ok": True,
        "query": query,
        "scope": scope_norm,
        "count": len(results),
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "results": results,
    }


# ---------- Task / File Locks (STATE.json) ----------

def _load_raw_state(state_path: Path) -> dict:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "updated_at": _now_iso(), "locks": []}


def _save_raw_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state["version"] = 1
    state["updated_at"] = _now_iso()
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, state_path)


def active_locks(data_dir: str | Path | None = None, repo_root: str | Path | None = None) -> list[dict]:
    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    now = time.time()
    with _STATE_LOCK:
        state = _load_raw_state(paths["state_path"])
        locks = [lk for lk in (state.get("locks") or []) if isinstance(lk, dict) and float(lk.get("expires_at") or 0) > now]
        if len(locks) != len(state.get("locks") or []):
            state["locks"] = locks
            _save_raw_state(paths["state_path"], state)
        return locks


def claim_task(
    task_id: str,
    agent: str,
    files: list[str] | None = None,
    summary: str = "",
    ttl_seconds: int = DEFAULT_LOCK_TTL,
    force: bool = False,
    data_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict:
    """Claim a task and file ownership lock so concurrent agents never collide."""
    tid = re.sub(r"[^\w.:/-]+", "-", str(task_id or "").strip())[:80]
    who = scrub_secrets(str(agent or "agent").strip())[:60]
    if not tid:
        raise ValueError("task_id is required")
    clean_files = sorted({
        str(f).strip().replace("\\", "/").lstrip("./")
        for f in (files or [])
        if str(f).strip()
    })[:50]
    ttl = max(60, min(86400, int(ttl_seconds or DEFAULT_LOCK_TTL)))
    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    branch = _git_output(paths["repo_root"], ["branch", "--show-current"]).strip() if paths["repo_root"] else ""
    now = time.time()

    with _STATE_LOCK:
        state = _load_raw_state(paths["state_path"])
        live = [lk for lk in (state.get("locks") or []) if isinstance(lk, dict) and float(lk.get("expires_at") or 0) > now]
        conflicts = []
        if not force and clean_files:
            want_lower = {f.lower() for f in clean_files}
            for lk in live:
                if lk.get("task_id") == tid or lk.get("agent") == who:
                    continue
                held = {str(x).lower() for x in (lk.get("files") or [])}
                overlap = sorted(want_lower & held)
                if overlap:
                    conflicts.append({
                        "task_id": lk.get("task_id"),
                        "agent": lk.get("agent"),
                        "overlapping_files": overlap,
                        "expires_in_sec": int(float(lk.get("expires_at", now)) - now),
                    })
        if conflicts:
            return {"ok": False, "conflict": True, "conflicts": conflicts}

        live = [lk for lk in live if lk.get("task_id") != tid]
        record = {
            "task_id": tid,
            "agent": who,
            "branch": branch,
            "files": clean_files,
            "summary": scrub_secrets(summary)[:240],
            "claimed_at": _now_iso(),
            "expires_at": round(now + ttl, 1),
        }
        live.append(record)
        state["locks"] = live
        _save_raw_state(paths["state_path"], state)

    refresh_snapshots(data_dir=data_dir, repo_root=repo_root)
    return {"ok": True, "conflict": False, "lock": record, "active_locks": len(live)}


def release_task(
    task_id: str,
    agent: str = "",
    devlog_summary: str = "",
    files_changed: list[str] | None = None,
    verification: str = "",
    next_step: str = "",
    data_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict:
    """Release a claimed task lock and optionally record completion in DEVLOG.md."""
    tid = re.sub(r"[^\w.:/-]+", "-", str(task_id or "").strip())[:80]
    if not tid:
        raise ValueError("task_id is required")
    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    now = time.time()
    removed = False
    holder_agent = str(agent or "").strip()

    with _STATE_LOCK:
        state = _load_raw_state(paths["state_path"])
        kept = []
        for lk in (state.get("locks") or []):
            if not isinstance(lk, dict) or float(lk.get("expires_at") or 0) <= now:
                continue
            if lk.get("task_id") == tid:
                removed = True
                if not holder_agent:
                    holder_agent = str(lk.get("agent") or "agent")
                if files_changed is None:
                    files_changed = lk.get("files") or []
                continue
            kept.append(lk)
        state["locks"] = kept
        _save_raw_state(paths["state_path"], state)

    devlog_res = None
    if devlog_summary.strip() and paths["repo_root"] is not None:
        devlog_res = prepend_devlog(
            agent=holder_agent or "agent",
            summary=devlog_summary,
            files_changed=files_changed or [],
            verification=verification or "PASS",
            next_step=next_step or "Continue next item in SPEC.md / INBOX.md",
            data_dir=data_dir,
            repo_root=repo_root,
        )
    else:
        refresh_snapshots(data_dir=data_dir, repo_root=repo_root)
    return {"ok": True, "released": removed, "task_id": tid, "devlog": devlog_res}


# ---------- 3-Step Safe Dead-Code Reference Gate ----------

def check_references(
    symbol: str,
    repo_root: str | Path | None = None,
    include_tests: bool = True,
) -> dict:
    """Scan across Rust, Python, HTML/JS/TS, PowerShell, and build manifests for `symbol`.

    Flags dynamic cross-boundary bindings (Tauri IPC `invoke`, HTML `onclick`/`id`,
    MCP `TOOL_TIERS`, bundle scripts) so agents never blindly delete live code.
    """
    sym = str(symbol or "").strip()
    if len(sym) < 2 or len(sym) > 160:
        raise ValueError("symbol must be 2 to 160 characters")
    repo = find_repo_root(repo_root)
    if repo is None:
        raise ValueError("No git repository root found to scan")

    is_file_query = ("/" in sym or "\\" in sym or "." in sym) and not sym.startswith("#")
    stem = Path(sym).stem if is_file_query else sym
    pat = re.compile(re.escape(sym))
    word_pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(stem)}(?![A-Za-z0-9_])") if re.fullmatch(r"[A-Za-z0-9_-]+", stem) else pat

    definitions: list[dict] = []
    live_hits: list[dict] = []
    test_hits: list[dict] = []
    dynamic_flags: set[str] = set()

    def_re = re.compile(
        rf"^\s*(?:pub\s+)?(?:async\s+)?(?:def|class|fn|function|const|let|var)\s+{re.escape(stem)}\b"
    )

    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d not in _SCAN_SKIP_DIRS and not d.startswith(".git")]
        for fname in filenames:
            fp = Path(dirpath) / fname
            if fp.suffix.lower() not in _SCAN_EXTS:
                continue
            try:
                if fp.stat().st_size > 2_500_000:
                    continue
                text = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if sym not in text and stem not in text:
                continue

            rel = fp.relative_to(repo).as_posix()
            is_test = (
                "test" in fp.name.lower()
                or rel.startswith("tests/")
                or "validation-tests/" in rel
            )
            if is_test and not include_tests:
                continue

            for lineno, line in enumerate(text.splitlines(), 1):
                if not (pat.search(line) or word_pat.search(line)):
                    continue
                snippet = line.strip()[:180]
                hit = {"path": rel, "line": lineno, "snippet": snippet}

                # Dynamic cross-boundary hazard checks
                if "invoke(" in line or "#[tauri::command]" in line or "generate_handler!" in line:
                    dynamic_flags.add("tauri_ipc_command")
                if re.search(r"\bon[a-z]+\s*=|getElementById|querySelector", line, re.I):
                    dynamic_flags.add("dom_inline_or_selector_binding")
                if "TOOL_TIERS" in line or f"__{stem}" in line or "SCRIPTS_STARTED_AT_RUNTIME" in line:
                    dynamic_flags.add("mcp_or_bundle_runtime_registry")
                if fname in ("core-files.txt", "public-files.txt", "compile_core.py", "check-bundle.py", "build-release.ps1"):
                    dynamic_flags.add("release_bundle_manifest")

                if def_re.search(line):
                    definitions.append(hit)
                elif is_test:
                    test_hits.append(hit)
                else:
                    live_hits.append(hit)

    safe_to_quarantine = len(live_hits) == 0 and len(dynamic_flags) == 0
    return {
        "ok": True,
        "symbol": sym,
        "safe_to_quarantine": safe_to_quarantine,
        "live_reference_count": len(live_hits),
        "definition_count": len(definitions),
        "test_reference_count": len(test_hits),
        "dynamic_binding_risks": sorted(dynamic_flags),
        "policy": (
            "SAFE TO QUARANTINE: 0 live references found. Move/stub to 04-Quarantine first, then run python -m py_compile / cargo check / tests."
            if safe_to_quarantine
            else "DO NOT DELETE: Live references or dynamic bindings exist. Inspect live_references first."
        ),
        "definitions": definitions[:15],
        "live_references": live_hits[:40],
        "test_references": test_hits[:20],
    }


# ---------- DEVLOG Rolling Prepend, Vault Note Writer & Git Snapshots ----------

def _git_output(repo: Path | None, args: list[str], timeout: float = 5.0) -> str:
    if repo is None:
        return ""
    try:
        proc = subprocess.run(
            ["git", "-c", "safe.directory=*", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.stdout if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def prepend_devlog(
    agent: str,
    summary: str,
    files_changed: list[str] | None = None,
    verification: str = "PASS",
    next_step: str = "",
    max_entries: int = MAX_DEVLOG_ENTRIES,
    data_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict:
    """Prepend a concise progress entry to DEVLOG.md and rotate entries >max_entries to DEVLOG_ARCHIVE.md."""
    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    repo = paths["repo_root"]
    if repo is None:
        raise ValueError("Cannot update DEVLOG.md: no git repository root found")

    clean_agent = scrub_secrets(str(agent or "AI Agent").strip())[:80]
    clean_summary = scrub_secrets(" ".join(str(summary or "").split()))[:800]
    if not clean_summary:
        raise ValueError("summary is required")
    clean_ver = scrub_secrets(" ".join(str(verification or "PASS").split()))[:240]
    clean_next = scrub_secrets(" ".join(str(next_step or "Check INBOX.md and SPEC.md").split()))[:300]
    files_list = [scrub_secrets(str(f).strip().replace("\\", "/")) for f in (files_changed or []) if str(f).strip()][:25]
    files_str = ", ".join(f"`{f}`" for f in files_list) if files_list else "_none_"

    branch = _git_output(repo, ["branch", "--show-current"]).strip() or "HEAD"
    head_sha = _git_output(repo, ["rev-parse", "--short", "HEAD"]).strip() or "uncommitted"
    stamp = _now_nzdt_str()

    new_entry = (
        f"## {stamp} · `{head_sha}` · {clean_agent}\n"
        f"- **Branch:** `{branch}`\n"
        f"- **Summary:** {clean_summary}\n"
        f"- **Files Changed:** {files_str}\n"
        f"- **Verification:** {clean_ver}\n"
        f"- **Next Step:** {clean_next}\n"
    )

    devlog_path = repo / "DEVLOG.md"
    archive_path = repo / "DEVLOG_ARCHIVE.md"
    existing = devlog_path.read_text(encoding="utf-8", errors="replace") if devlog_path.is_file() else ""

    header = (
        "# Atlas Chat — Live AI Devlog & State\n\n"
        "> **Newest entries first** (auto-capped at 15 entries; older history rotates to `DEVLOG_ARCHIVE.md`).\n\n---\n"
    )
    parts = re.split(r"(?m)^(?=## )", existing)
    old_entries = [p.strip() for p in parts if p.lstrip().startswith("## ")]

    all_entries = [new_entry.strip()] + old_entries
    kept = all_entries[:max(1, int(max_entries))]
    overflow = all_entries[max(1, int(max_entries)):]

    tmp = devlog_path.with_name("DEVLOG.md.tmp")
    tmp.write_text(header + "\n" + "\n\n".join(kept) + "\n", encoding="utf-8")
    os.replace(tmp, devlog_path)

    if overflow:
        arch_header = "# Atlas Chat — Devlog Archive\n\n"
        old_arch = archive_path.read_text(encoding="utf-8", errors="replace") if archive_path.is_file() else arch_header
        if not old_arch.startswith("#"):
            old_arch = arch_header + old_arch
        arch_tmp = archive_path.with_name("DEVLOG_ARCHIVE.md.tmp")
        arch_tmp.write_text(old_arch.rstrip() + "\n\n" + "\n\n".join(overflow) + "\n", encoding="utf-8")
        os.replace(arch_tmp, archive_path)

    # Bridge into ctx_sync if available
    if ctx_sync is not None:
        try:
            proj = repo.name or "atlas-chat"
            ctx_sync.note(str(paths["data_dir"]), proj, f"[{clean_agent}] {clean_summary} | Next: {clean_next}", clean_agent[:40], "fact")
        except Exception:
            pass

    refresh_snapshots(data_dir=data_dir, repo_root=repo_root)
    sync_index(data_dir=data_dir, repo_root=repo_root, force=False)
    return {"ok": True, "devlog": str(devlog_path), "kept_entries": len(kept), "archived_entries": len(overflow)}


def write_vault_note(
    title: str,
    content: str,
    folder: str = "02-Decisions",
    target: str = "repo",
    append: bool = False,
    tags: list[str] | None = None,
    source: str = "agent",
    data_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict:
    """Create, overwrite, or append a Markdown note in the repo Obsidian vault or data vault."""
    clean_title = scrub_secrets(" ".join(str(title or "").split()))[:120]
    if not clean_title:
        raise ValueError("title is required")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", clean_title).strip("-.")[:90]
    if not slug:
        raise ValueError("title must contain letters or numbers")
    if folder not in VAULT_FOLDERS:
        raise ValueError(f"folder must be one of: {', '.join(VAULT_FOLDERS)}")

    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    ensure_vault_structure(paths)
    vault_root = paths["repo_vault"] if (target == "repo" and paths["repo_vault"] is not None) else paths["data_vault"]
    dest_dir = vault_root / folder
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = (dest_dir / f"{slug}.md").resolve()
    if not _within(vault_root, dest):
        raise ValueError("Invalid vault note destination")

    body_clean = scrub_secrets(str(content or "").strip())
    if not body_clean:
        raise ValueError("content is required")

    clean_tags = [re.sub(r"[^A-Za-z0-9_/-]", "", str(t).lower()) for t in (tags or []) if str(t).strip()]
    if append and dest.is_file():
        prev = dest.read_text(encoding="utf-8", errors="replace").rstrip()
        full_text = f"{prev}\n\n---\n_Updated {_now_nzdt_str()} by {scrub_secrets(source)[:40]}_\n\n{body_clean}\n"
    else:
        tag_line = f"tags: [{', '.join(clean_tags)}]\n" if clean_tags else ""
        full_text = (
            f"---\ntitle: \"{clean_title}\"\nupdated: \"{_now_iso()}\"\nsource: \"{scrub_secrets(source)[:40]}\"\n{tag_line}---\n\n"
            f"# {clean_title}\n\n{body_clean}\n"
        )

    tmp = dest.with_name(f"{dest.name}.tmp")
    tmp.write_text(full_text, encoding="utf-8")
    os.replace(tmp, dest)

    if ctx_sync is not None and folder in ("01-Architecture", "02-Decisions"):
        try:
            proj = paths["repo_root"].name if paths["repo_root"] else "atlas-chat"
            ctx_sync.note(str(paths["data_dir"]), proj, f"[{folder}] {clean_title}: {body_clean[:280]}", source[:40], "decision")
        except Exception:
            pass

    sync_index(data_dir=data_dir, repo_root=repo_root, force=False)
    return {"ok": True, "path": str(dest), "vault": "repo" if vault_root == paths["repo_vault"] else "data"}


_IDEA_DROP_RE = re.compile(
    r"\b(?:scrap that|don'?t do .{2,80}? anymore|stop doing|cancel that idea|drop (?:the|that) idea|"
    r"forget doing|we don'?t need .{2,80}? anymore|do not build)\b",
    re.I,
)
_IDEA_ADD_RE = re.compile(
    r"\b(?:new idea|let'?s add|i want (?:to|it to|the agents? to)|we should (?:build|add|make)|"
    r"what if we|make sure we also|can we make it|incorporate .{2,60}? into)\b",
    re.I,
)


def log_idea_stream(
    text: str,
    tag: str = "IDEA",
    source: str = "user",
    data_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict:
    """Append a deduplicated, secret-scrubbed `[IDEA]`, `[WIP]`, or `[DROPPED]` line to `IDEA_STREAM.md`."""
    clean_tag = str(tag or "IDEA").strip().upper()
    if clean_tag not in ("IDEA", "WIP", "DROPPED"):
        clean_tag = "IDEA"
    clean_text = scrub_secrets(" ".join(str(text or "").split()))[:500]
    if not clean_text:
        raise ValueError("Idea text is empty")
    clean_src = scrub_secrets(str(source or "user").strip())[:40]

    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    target_dir = paths["repo_root"] if paths["repo_root"] is not None else paths["data_vault"]
    target_dir.mkdir(parents=True, exist_ok=True)
    stream_path = target_dir / "IDEA_STREAM.md"

    with _STATE_LOCK:
        existing = stream_path.read_text(encoding="utf-8", errors="replace") if stream_path.is_file() else (
            "# Live Idea Stream & Dropped Directions (Auto-Captured)\n"
            "<!-- Agents silently log new ideas [IDEA], unfinished work [WIP], and cancelled ideas [DROPPED] here. -->\n"
        )
        recent_tail = "\n".join(existing.splitlines()[-30:]).lower()
        if clean_text.lower() in recent_tail:
            return {"ok": True, "duplicate": True, "path": str(stream_path), "tag": clean_tag}

        line = f"- `{_now_nzdt_str()}` **[{clean_tag}]** ({clean_src}): {clean_text}\n"
        tmp = stream_path.with_name("IDEA_STREAM.md.tmp")
        tmp.write_text((existing.rstrip() + "\n" + line) if existing.strip() else line, encoding="utf-8")
        os.replace(tmp, stream_path)

    refresh_snapshots(data_dir=data_dir, repo_root=repo_root)
    return {"ok": True, "duplicate": False, "path": str(stream_path), "tag": clean_tag}


def passive_capture_message(
    user_text: str,
    source: str = "atlas-chat",
    data_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict | None:
    """Zero-LLM (<0.2 ms) passive intent detector for raw user chat messages."""
    txt = " ".join(str(user_text or "").split()).strip()
    if len(txt) < 12 or txt.startswith("/"):
        return None
    if _IDEA_DROP_RE.search(txt):
        return log_idea_stream(txt[:360], tag="DROPPED", source=source, data_dir=data_dir, repo_root=repo_root)
    if _IDEA_ADD_RE.search(txt):
        return log_idea_stream(txt[:360], tag="IDEA", source=source, data_dir=data_dir, repo_root=repo_root)
    return None


def append_inbox(
    title: str,
    body: str,
    source: str = "atlas-chat-ui",
    data_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict:
    """Append an actionable direction/message into `INBOX.md` and mirror into `IDEA_STREAM.md`."""
    clean_body = scrub_secrets(str(body or "").strip())[:6000]
    if not clean_body:
        raise ValueError("Inbox body is empty")
    clean_title = scrub_secrets(" ".join(str(title or "").split()))[:120]
    if not clean_title:
        first_line = next((ln.lstrip("#*- ").strip() for ln in clean_body.splitlines() if ln.strip()), "Queued Idea")
        clean_title = first_line[:80] or "Queued Idea"

    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    target_dir = paths["repo_root"] if paths["repo_root"] is not None else paths["data_vault"]
    target_dir.mkdir(parents=True, exist_ok=True)
    inbox_path = target_dir / "INBOX.md"

    with _STATE_LOCK:
        existing = inbox_path.read_text(encoding="utf-8", errors="replace") if inbox_path.is_file() else (
            "# Idea & Direction Inbox (Auto-Processed by Agents)\n"
            "<!-- Drop raw ideas or specs below. Agents automatically read, move to SPEC.md/BACKLOG.md, execute, and clear this section. -->\n"
        )
        block = f"\n## [{_now_nzdt_str()}] {clean_title} _(via {scrub_secrets(source)[:32]})_\n{clean_body}\n"
        tmp = inbox_path.with_name("INBOX.md.tmp")
        tmp.write_text(existing.rstrip() + "\n" + block, encoding="utf-8")
        os.replace(tmp, inbox_path)

    log_idea_stream(f"{clean_title}: {clean_body[:220]}", tag="IDEA", source=source, data_dir=data_dir, repo_root=repo_root)
    return {"ok": True, "path": str(inbox_path), "title": clean_title}


def _idea_stream_items(repo: Path | None, fallback_dir: Path | None = None, limit: int = 6) -> list[str]:
    for base in (repo, fallback_dir):
        if base is not None and (base / "IDEA_STREAM.md").is_file():
            raw = (base / "IDEA_STREAM.md").read_text(encoding="utf-8", errors="replace")
            rows = [
                scrub_secrets(ln.strip())[:200]
                for ln in raw.splitlines()
                if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith("<!--")
            ]
            return rows[-limit:]
    return []


def _inbox_items(repo: Path | None) -> list[str]:
    if repo is None or not (repo / "INBOX.md").is_file():
        return []
    raw = (repo / "INBOX.md").read_text(encoding="utf-8", errors="replace")
    lines = []
    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith("<!--"):
            continue
        lines.append(scrub_secrets(s)[:200])
    return lines[:15]


def _coderabbit_digest(repo: Path | None, max_chars: int = 450) -> str:
    if repo is None or not (repo / "CODERABBIT_FEEDBACK.md").is_file():
        return "None"
    raw = scrub_secrets((repo / "CODERABBIT_FEEDBACK.md").read_text(encoding="utf-8", errors="replace")).strip()
    if not raw:
        return "None"
    compact = " ".join(ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.startswith("#"))
    return compact[:max_chars] + ("..." if len(compact) > max_chars else "")


def _latest_devlog_entries(repo: Path | None, count: int = 2) -> list[str]:
    if repo is None or not (repo / "DEVLOG.md").is_file():
        return []
    raw = (repo / "DEVLOG.md").read_text(encoding="utf-8", errors="replace")
    entries = [p.strip() for p in re.split(r"(?m)^(?=## )", raw) if p.lstrip().startswith("## ")]
    return [scrub_secrets(e)[:700] for e in entries[:count]]


def build_live_state_markdown(data_dir: str | Path | None = None, repo_root: str | Path | None = None) -> str:
    """Generate compact <2 KB `00-LIVE-STATE.md` for instant coding-agent orientation."""
    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    repo = paths["repo_root"]
    branch = _git_output(repo, ["branch", "--show-current"]).strip() or "detached"
    head = _git_output(repo, ["log", "-1", "--oneline"]).strip() or "unknown"
    status_lines = [ln for ln in _git_output(repo, ["status", "--short"]).splitlines() if ln.strip()]
    recent_commits = [ln for ln in _git_output(repo, ["log", "-5", "--oneline"]).splitlines() if ln.strip()]
    locks = active_locks(data_dir=data_dir, repo_root=repo_root)
    inbox = _inbox_items(repo)
    ideas = _idea_stream_items(repo, paths["data_vault"], limit=4)
    latest_devlog = _latest_devlog_entries(repo, count=1)

    lines = [
        "# Atlas Brain — 00 LIVE STATE",
        f"_Updated: {_now_nzdt_str()} · Fast coding-agent snapshot (<2 KB)_",
        "",
        "## Git & Working Tree",
        f"- **Branch:** `{branch}`",
        f"- **HEAD:** `{head}`",
        f"- **Modified/Untracked Files ({len(status_lines)}):** " + (
            ", ".join(f"`{ln.strip()}`" for ln in status_lines[:8]) + (f" (+{len(status_lines) - 8} more)" if len(status_lines) > 8 else "")
            if status_lines else "Clean"
        ),
        "",
        "## Active Multi-Agent Task Locks (`STATE.json`)",
    ]
    if locks:
        for lk in locks[:6]:
            f_str = ", ".join(f"`{f}`" for f in (lk.get("files") or [])[:6]) or "general"
            lines.append(f"- **`{lk['task_id']}`** ({lk['agent']}): {f_str} — {lk.get('summary') or 'in progress'}")
    else:
        lines.append("- _No active locks._ Call `brain_claim_task` before editing shared files.")

    lines.extend([
        "",
        "## Pending `INBOX.md` Directions",
        *(f"- {item}" for item in inbox[:4]),
    ] if inbox else ["", "## Pending `INBOX.md` Directions", "- _Empty_"])

    if ideas:
        lines.extend(["", "## Recent Ideas & Dropped Pivots (`IDEA_STREAM.md`)", *ideas])

    cr = _coderabbit_digest(repo, max_chars=260)
    lines.extend([
        "",
        f"## CodeRabbit PR Digest: {cr}",
        "",
        "## Recent Commits",
        *(f"- `{c}`" for c in recent_commits[:5]),
    ])
    if latest_devlog:
        lines.extend(["", "## Latest Devlog Entry", latest_devlog[0][:420]])

    out = "\n".join(lines).strip() + "\n"
    # Guarantee <2 KB budget for coding turns
    encoded = out.encode("utf-8")
    if len(encoded) > 2000:
        out = encoded[:1960].decode("utf-8", errors="ignore").rsplit("\n", 1)[0] + "\n...(capped at 2 KB)\n"
    return out


def build_context_pack_markdown(data_dir: str | Path | None = None, repo_root: str | Path | None = None) -> str:
    """Generate <250-line `CONTEXT_PACK.md` for instant drag-and-drop into Web Browser Chats."""
    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    repo = paths["repo_root"]
    live = build_live_state_markdown(data_dir=data_dir, repo_root=repo_root).strip()
    commits_10 = [ln for ln in _git_output(repo, ["log", "-10", "--oneline"]).splitlines() if ln.strip()]
    repo_map = ""
    if repo is not None and (repo / "REPO_MAP.md").is_file():
        repo_map = scrub_secrets((repo / "REPO_MAP.md").read_text(encoding="utf-8", errors="replace")).strip()
    devlogs = _latest_devlog_entries(repo, count=3)

    blocks = [
        "# ATLAS CHAT — WEB AI CONTEXT PACK (AUTO-GENERATED)",
        "> Drag-and-drop this single file into ChatGPT, Claude Web, or Gemini Web.",
        "> When concluding decisions or tasks, end your reply with a `## DEVLOG UPDATE` block.",
        "",
        live,
        "",
        "## Last 10 Commits",
        *(f"- `{c}`" for c in commits_10),
    ]
    if repo_map:
        blocks.extend(["", "## Canonical Repository Map", repo_map])
    if devlogs:
        blocks.extend(["", "## Recent AI Devlog History", *devlogs])

    all_lines = "\n".join(blocks).splitlines()
    if len(all_lines) > 240:
        all_lines = all_lines[:239] + ["...(truncated at 240 lines)..."]
    return "\n".join(all_lines).strip() + "\n"


def refresh_snapshots(data_dir: str | Path | None = None, repo_root: str | Path | None = None) -> dict:
    """Write updated `00-LIVE-STATE.md` and `CONTEXT_PACK.md` into active vault(s)."""
    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    ensure_vault_structure(paths)
    live_md = build_live_state_markdown(data_dir=data_dir, repo_root=repo_root)
    pack_md = build_context_pack_markdown(data_dir=data_dir, repo_root=repo_root)

    written: list[str] = []
    for vroot in (paths.get("repo_vault"), paths.get("data_vault")):
        if vroot is None:
            continue
        live_dir = vroot / "00-Live-State"
        live_dir.mkdir(parents=True, exist_ok=True)
        for fname, content in (("00-LIVE-STATE.md", live_md), ("CONTEXT_PACK.md", pack_md)):
            target = live_dir / fname
            tmp = target.with_name(f"{fname}.tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, target)
            written.append(str(target))
    if paths.get("repo_root") is not None:
        root_snap = paths["repo_root"] / "BRAIN_SNAPSHOT.md"
        tmp_snap = root_snap.with_name("BRAIN_SNAPSHOT.md.tmp")
        tmp_snap.write_text(live_md, encoding="utf-8")
        os.replace(tmp_snap, root_snap)
        written.append(str(root_snap))
    return {"ok": True, "written": written, "live_bytes": len(live_md.encode("utf-8"))}


def repo_state(data_dir: str | Path | None = None, repo_root: str | Path | None = None, refresh: bool = True) -> dict:
    """Fast <2 KB state payload for `brain_repo_state` MCP tool and `/api/brain/state`."""
    if refresh:
        refresh_snapshots(data_dir=data_dir, repo_root=repo_root)
    paths = resolve_paths(data_dir=data_dir, repo_root=repo_root)
    md = build_live_state_markdown(data_dir=data_dir, repo_root=repo_root)
    return {
        "ok": True,
        "markdown": md,
        "bytes": len(md.encode("utf-8")),
        "locks": active_locks(data_dir=data_dir, repo_root=repo_root),
        "repo_vault": str(paths["repo_vault"]) if paths["repo_vault"] else None,
        "data_vault": str(paths["data_vault"]),
        "db_path": str(paths["db_path"]),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="brain_indexer.py", description="Atlas Obsidian + SQLite FTS5 Brain CLI")
    ap.add_argument("--data", default=None, help="ATLAS_DATA_DIR override")
    ap.add_argument("--repo", default=None, help="Git repository root override")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Incrementally index Obsidian vaults and books into brain.db")
    p_sync.add_argument("--force", action="store_true")

    sub.add_parser("snapshot", help="Regenerate 00-LIVE-STATE.md and CONTEXT_PACK.md (used by Git post-commit hook)")

    p_search = sub.add_parser("search", help="Search brain.db FTS5 index")
    p_search.add_argument("query")
    p_search.add_argument("--scope", default="all", choices=VALID_SCOPES)
    p_search.add_argument("--limit", type=int, default=5)

    p_refs = sub.add_parser("refs", help="Run cross-language dead-code reference check")
    p_refs.add_argument("symbol")

    args = ap.parse_args(argv)
    if args.cmd == "sync":
        print(json.dumps(sync_index(data_dir=args.data, repo_root=args.repo, force=args.force), indent=2))
    elif args.cmd == "snapshot":
        res = refresh_snapshots(data_dir=args.data, repo_root=args.repo)
        sync_index(data_dir=args.data, repo_root=args.repo, force=False)
        print(json.dumps(res, indent=2))
    elif args.cmd == "search":
        print(json.dumps(search_knowledge(args.query, scope=args.scope, limit=args.limit, data_dir=args.data, repo_root=args.repo), indent=2))
    elif args.cmd == "refs":
        print(json.dumps(check_references(args.symbol, repo_root=args.repo), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
