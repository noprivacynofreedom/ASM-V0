"""Permanent store for verified knowledge: one SQLite file (WAL) with an FTS5 index. No extra packages.

Only distilled, verified items are written here. Raw reasoning text is never written to this file:
the ledger table keeps a SHA-256 and a byte count of each purged trace, for audit, and nothing else.

Tables
  knowledge      one verified fact / rule / heuristic for the models (statement <= 280 chars)
  knowledge_fts  FTS5 index over statement + tags (BM25 search, well under 1 ms for thousands of rows)
  model_outcomes measured success and latency per (task category, model): the harness uses it for routing
  tool_outcomes  measured success and last error per tool: the harness tells the models about broken tools
  ledger         one row per trace that was learned from and purged (hash and counts only)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time

KINDS = ("fact", "rule", "heuristic")
MAX_STATEMENT = 280

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA secure_delete=ON;
CREATE TABLE IF NOT EXISTS knowledge(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('fact','rule','heuristic')),
  statement TEXT NOT NULL,
  tags TEXT NOT NULL DEFAULT '',
  statement_sha256 TEXT NOT NULL UNIQUE,
  verified_by TEXT NOT NULL,
  evidence_sha256 TEXT NOT NULL,
  source_model TEXT NOT NULL DEFAULT '',
  confirmations INTEGER NOT NULL DEFAULT 1,
  uses INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  last_used_at REAL
);
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
  statement, tags, content='knowledge', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS knowledge_ai AFTER INSERT ON knowledge BEGIN
  INSERT INTO knowledge_fts(rowid, statement, tags) VALUES (new.id, new.statement, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS knowledge_ad AFTER DELETE ON knowledge BEGIN
  INSERT INTO knowledge_fts(knowledge_fts, rowid, statement, tags) VALUES ('delete', old.id, old.statement, old.tags);
END;
CREATE TABLE IF NOT EXISTS model_outcomes(
  category TEXT NOT NULL, model TEXT NOT NULL,
  ok INTEGER NOT NULL DEFAULT 0, fail INTEGER NOT NULL DEFAULT 0,
  latency_ms_sum REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
  PRIMARY KEY(category, model));
CREATE TABLE IF NOT EXISTS tool_outcomes(
  tool TEXT PRIMARY KEY,
  ok INTEGER NOT NULL DEFAULT 0, fail INTEGER NOT NULL DEFAULT 0,
  fail_streak INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY, purged_at REAL NOT NULL, trace_sha256 TEXT NOT NULL, trace_bytes INTEGER NOT NULL,
  model TEXT NOT NULL DEFAULT '', candidates INTEGER NOT NULL, committed INTEGER NOT NULL, rejected INTEGER NOT NULL,
  reason TEXT NOT NULL DEFAULT '');
"""

_STOP = frozenset("a an and are as at be but by for from has have how i in is it its of on or that the this to was "
                  "what when where which who why will with you your can do does not no yes me my we our".split())


def sha256(text):
    return hashlib.sha256(str(text).encode("utf-8", "replace")).hexdigest()


def normalize(statement):
    return re.sub(r"\s+", " ", str(statement or "")).strip()


def fts_query(text, max_terms=12):
    """Turn free text into a safe FTS5 query: quoted terms joined with OR (so nothing in the text is FTS syntax)."""
    terms, seen = [], set()
    for word in re.findall(r"[A-Za-z0-9_]{3,}", str(text or "").lower()):
        if word in _STOP or word in seen:
            continue
        seen.add(word)
        terms.append('"' + word + '"')
        if len(terms) >= max_terms:
            break
    return " OR ".join(terms)


class LearnStore:
    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.Lock()
        folder = os.path.dirname(self.path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        self._db = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._db.commit()

    def close(self):
        with self._lock:
            self._db.close()

    # ---- verified knowledge ----
    def commit(self, kind, statement, tags, verified_by, evidence_sha256, source_model=""):
        """Insert one verified item. The same statement again only raises its confirmation count.
        Returns (id, created)."""
        statement = normalize(statement)[:MAX_STATEMENT]
        if kind not in KINDS or not statement or not verified_by:
            raise ValueError("commit needs a kind, a statement and at least one passed check")
        digest = sha256(statement.lower())
        tag_text = " ".join(sorted({re.sub(r"[^a-z0-9_-]", "", str(t).lower())[:32] for t in tags or []} - {""}))[:200]
        with self._lock, self._db:
            row = self._db.execute("SELECT id FROM knowledge WHERE statement_sha256=?", (digest,)).fetchone()
            if row:
                self._db.execute("UPDATE knowledge SET confirmations=confirmations+1 WHERE id=?", (row["id"],))
                return row["id"], False
            cur = self._db.execute(
                "INSERT INTO knowledge(kind, statement, tags, statement_sha256, verified_by, evidence_sha256, source_model, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (kind, statement, tag_text, digest, json.dumps(list(verified_by)), evidence_sha256, str(source_model)[:100], time.time()))
            return cur.lastrowid, True

    def search(self, text, k=5, touch=True):
        """Best-matching verified items for a text (BM25). touch=True counts the hit as a use."""
        query = fts_query(text)
        if not query:
            return []
        with self._lock, self._db:
            rows = self._db.execute(
                "SELECT k.id, k.kind, k.statement, k.tags, k.verified_by, k.confirmations, k.uses, k.source_model"
                " FROM knowledge_fts f JOIN knowledge k ON k.id = f.rowid"
                " WHERE knowledge_fts MATCH ? ORDER BY bm25(knowledge_fts) LIMIT ?", (query, int(k))).fetchall()
            if touch and rows:
                self._db.executemany("UPDATE knowledge SET uses=uses+1, last_used_at=? WHERE id=?",
                                     [(time.time(), r["id"]) for r in rows])
        return [dict(r) for r in rows]

    def recent(self, limit=50):
        with self._lock:
            rows = self._db.execute(
                "SELECT id, kind, statement, tags, verified_by, confirmations, uses, source_model, created_at"
                " FROM knowledge ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def retire(self, item_id):
        """Hard-delete one item (a human found it wrong). Returns True when a row was removed."""
        with self._lock, self._db:
            return self._db.execute("DELETE FROM knowledge WHERE id=?", (int(item_id),)).rowcount > 0

    # ---- measured outcomes (the harness learns from these; no model text involved) ----
    def record_model(self, category, model, ok, latency_ms=0.0):
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO model_outcomes(category, model, ok, fail, latency_ms_sum, updated_at) VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(category, model) DO UPDATE SET ok=ok+excluded.ok, fail=fail+excluded.fail,"
                " latency_ms_sum=latency_ms_sum+excluded.latency_ms_sum, updated_at=excluded.updated_at",
                (str(category)[:40], str(model)[:100], 1 if ok else 0, 0 if ok else 1, float(latency_ms or 0), time.time()))

    def record_tool(self, tool, ok, error=""):
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO tool_outcomes(tool, ok, fail, fail_streak, last_error, updated_at) VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(tool) DO UPDATE SET ok=ok+excluded.ok, fail=fail+excluded.fail,"
                " fail_streak=CASE WHEN excluded.ok=1 THEN 0 ELSE fail_streak+1 END,"
                " last_error=CASE WHEN excluded.ok=1 THEN last_error ELSE excluded.last_error END, updated_at=excluded.updated_at",
                (str(tool)[:120], 1 if ok else 0, 0 if ok else 1, 0 if ok else 1, "" if ok else str(error)[:200], time.time()))

    def rank_models(self, category, candidates, min_runs=5):
        """Order candidates by measured success rate for this category. Models with fewer than min_runs keep
        their given order after the measured ones that succeed more often than they fail."""
        candidates = list(candidates)
        with self._lock:
            rows = {r["model"]: r for r in self._db.execute(
                "SELECT model, ok, fail FROM model_outcomes WHERE category=?", (str(category)[:40],))}

        def rate(model):
            r = rows.get(model)
            if not r or r["ok"] + r["fail"] < min_runs:
                return 0.5  # unknown: neutral
            return r["ok"] / (r["ok"] + r["fail"])
        return sorted(candidates, key=lambda m: (-rate(m), candidates.index(m)))

    def failing_tools(self, min_streak=3, limit=5):
        with self._lock:
            rows = self._db.execute(
                "SELECT tool, fail_streak, last_error FROM tool_outcomes WHERE fail_streak>=? ORDER BY updated_at DESC LIMIT ?",
                (int(min_streak), int(limit))).fetchall()
        return [dict(r) for r in rows]

    # ---- purge ledger ----
    def log_purge(self, trace_sha256, trace_bytes, model, candidates, committed, rejected, reason=""):
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO ledger(purged_at, trace_sha256, trace_bytes, model, candidates, committed, rejected, reason)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (time.time(), trace_sha256, int(trace_bytes), str(model)[:100], int(candidates), int(committed), int(rejected), str(reason)[:120]))

    def stats(self):
        with self._lock:
            one = lambda sql: self._db.execute(sql).fetchone()[0]  # noqa: E731
            return {
                "knowledge": one("SELECT COUNT(*) FROM knowledge"),
                "traces_purged": one("SELECT COUNT(*) FROM ledger"),
                "trace_bytes_purged": one("SELECT COALESCE(SUM(trace_bytes),0) FROM ledger"),
                "committed": one("SELECT COALESCE(SUM(committed),0) FROM ledger"),
                "rejected": one("SELECT COALESCE(SUM(rejected),0) FROM ledger"),
            }
