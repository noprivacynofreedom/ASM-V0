"""ARTIFACTS vault: a shared file store with optimistic-concurrency writes.

One rule, copied from Claude artifacts: a write must name the version it read.
The version of a file is the first 12 characters of the SHA-256 of its bytes, so
a hand edit in Obsidian changes the hash and a bot holding the old version is
refused. No plugin is needed.

Standard library only, and nothing is imported from Atlas, so this same file runs
on the PC and on the Pi.

  Vault(root).list(folder=None, query=None) -> [{path, size, mtime, version}]
  Vault(root).read(path, version=None)       -> {path, text, version}
  Vault(root).write(path, content, if_version, author=None) -> {path, version, created}
  Vault(root).edit(path, find, replace, if_version, author=None) -> {path, version}
  Vault(root).history(path)                  -> [{version, size, mtime}]

`if_version` is the 12-char version the caller read, or "new" for a file that must
not exist yet. A wrong version raises VaultError("conflict") carrying `.current`.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

# Version 1 takes text files only.
ALLOWED_EXT = {".md", ".html", ".svg", ".json", ".csv", ".txt", ".css", ".js"}
HISTORY_CAP = 20
META_DIR = ".artifacts"


class VaultError(Exception):
    """A refusal the caller can act on. `code` is a short machine word; `current`
    is the file's present version when the refusal is a version conflict."""

    def __init__(self, code, message="", current=None):
        super().__init__(message or code)
        self.code = code
        self.current = current


def version_of(content) -> str:
    if isinstance(content, str):
        content = content.encode("utf-8")
    return hashlib.sha256(content).hexdigest()[:12]


class Vault:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    # ---- paths ----
    def _rel(self, path):
        p = str(path or "").replace("\\", "/").strip()
        if not p:
            raise VaultError("bad_path", "empty path")
        if p.startswith("/") or (len(p) > 1 and p[1] == ":"):
            raise VaultError("bad_path", "absolute paths are not allowed")
        parts = [seg for seg in p.split("/") if seg not in ("", ".")]
        if not parts:
            raise VaultError("bad_path", "empty path")
        for seg in parts:
            if seg == "..":
                raise VaultError("bad_path", "'..' is not allowed")
            if seg.startswith("."):
                raise VaultError("bad_path", "dot files and folders are not allowed")
        rel = "/".join(parts)
        if os.path.splitext(parts[-1])[1].lower() not in ALLOWED_EXT:
            raise VaultError("bad_extension",
                             "version 1 stores text files only: " + ", ".join(sorted(ALLOWED_EXT)))
        return rel

    def _abs(self, rel):
        return self._contained(self.root / rel)

    def _contained(self, p):
        # Containment: a symlink placed inside the vault must not let a read or write escape root.
        if not Path(os.path.realpath(p)).is_relative_to(self.root):
            raise VaultError("bad_path", "path escapes the vault")
        return p

    def _meta(self):
        d = self._contained(self.root / META_DIR)
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---- cross-process lock (compare and write run together) ----
    @contextlib.contextmanager
    def _lock(self):
        lf = open(self._contained(self._meta() / ".lock"), "a+")
        try:
            lf.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                lf.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            finally:
                lf.close()

    # ---- current state ----
    def _read_bytes(self, rel):
        try:
            return self._abs(rel).read_bytes()
        except FileNotFoundError:
            return None

    def _current(self, rel):
        data = self._read_bytes(rel)
        if data is None:
            return None, None
        return data, version_of(data)

    # ---- history ----
    def _history_dir(self, rel):
        return self._contained(self._meta() / "history" / rel)

    def _save_history(self, rel, old_bytes):
        hd = self._history_dir(rel)
        hd.mkdir(parents=True, exist_ok=True)
        ext = os.path.splitext(rel)[1]
        self._contained(hd / f"{version_of(old_bytes)}{ext}").write_bytes(old_bytes)
        kept = sorted(hd.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in kept[HISTORY_CAP:]:
            stale.unlink()

    def history(self, path):
        rel = self._rel(path)
        hd = self._history_dir(rel)
        if not hd.is_dir():
            return []
        rows = []
        for p in sorted(hd.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            st = p.stat()
            rows.append({"version": p.stem, "size": st.st_size, "mtime": int(st.st_mtime)})
        return rows

    # ---- log (authorship; the server never writes front matter) ----
    def _log(self, op, rel, version, author):
        line = json.dumps({"ts": int(time.time()), "author": author or "",
                           "op": op, "path": rel, "version": version},
                          ensure_ascii=False)
        with open(self._contained(self._meta() / "log.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    # ---- atomic write ----
    def _atomic_write(self, rel, content, old_bytes):
        target = self._abs(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = target.stat().st_mode & 0o777
        except FileNotFoundError:
            mode = 0o644
        # mkstemp makes a new file with a random name, so a planted link cannot redirect the write.
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".atlas-tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content.encode("utf-8"))
            os.chmod(tmp, mode)
            # An editor does not take our lock. If it saved since we read the file, keep its bytes in
            # history. This runs last, just before the replace. A save inside that gap is still lost.
            latest = self._read_bytes(rel)
            if latest is not None and latest != old_bytes:
                self._save_history(rel, latest)
            os.replace(tmp, target)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)

    # ---- public operations ----
    def write(self, path, content, if_version, author=None):
        rel = self._rel(path)
        content = "" if content is None else str(content)
        with self._lock():
            old_bytes, cur = self._current(rel)
            if if_version == "new":
                if cur is not None:
                    raise VaultError("exists", f"{rel} already exists", current=cur)
            elif cur is None:
                raise VaultError("conflict", f"{rel} does not exist", current=None)
            elif cur != if_version:
                raise VaultError("conflict", f"{rel} changed since you read it", current=cur)
            if old_bytes is not None:
                self._save_history(rel, old_bytes)
            self._atomic_write(rel, content, old_bytes)
            new_version = version_of(content)
            self._log("write", rel, new_version, author)
            return {"path": rel, "version": new_version, "created": cur is None}

    def edit(self, path, find, replace, if_version, author=None):
        rel = self._rel(path)
        find = str(find or "")
        replace = "" if replace is None else str(replace)
        with self._lock():
            old_bytes, cur = self._current(rel)
            if cur is None:
                raise VaultError("conflict", f"{rel} does not exist", current=None)
            if cur != if_version:
                raise VaultError("conflict", f"{rel} changed since you read it", current=cur)
            text = old_bytes.decode("utf-8")
            n = text.count(find) if find else 0
            if n == 0:
                raise VaultError("no_match", "the text to replace was not found")
            if n > 1:
                raise VaultError("many_matches", f"the text to replace appears {n} times")
            new_text = text.replace(find, replace, 1)
            self._save_history(rel, old_bytes)
            self._atomic_write(rel, new_text, old_bytes)
            new_version = version_of(new_text)
            self._log("edit", rel, new_version, author)
            return {"path": rel, "version": new_version, "created": False}

    def read(self, path, version=None):
        rel = self._rel(path)
        if version:
            if not re.fullmatch(r"[0-9a-f]{1,64}", str(version)):
                # The version is only ever a SHA-256 hex prefix; reject anything else so it can
                # never be used to traverse out of the history directory.
                raise VaultError("not_found", f"no version {version} of {rel}")
            ext = os.path.splitext(rel)[1]
            hist = self._history_dir(rel) / f"{version}{ext}"
            if hist.is_file():
                # read_bytes().decode keeps the exact bytes the hash was taken over (no CRLF
                # translation), so historical and current reads agree for the same version.
                return {"path": rel, "text": hist.read_bytes().decode("utf-8"), "version": version}
            data, cur = self._current(rel)
            if data is not None and cur == version:
                return {"path": rel, "text": data.decode("utf-8"), "version": cur}
            raise VaultError("not_found", f"no version {version} of {rel}")
        data, cur = self._current(rel)
        if data is None:
            raise VaultError("not_found", f"{rel} does not exist")
        return {"path": rel, "text": data.decode("utf-8"), "version": cur}

    def list(self, folder=None, query=None):
        prefix = None
        if folder:
            prefix = "/".join(seg for seg in str(folder).replace("\\", "/").split("/") if seg not in ("", "."))
        needle = (query or "").lower()
        rows = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                if os.path.splitext(name)[1].lower() not in ALLOWED_EXT:
                    continue
                full = Path(dirpath) / name
                if not Path(os.path.realpath(full)).is_relative_to(self.root):
                    continue  # a link that leaves the vault is not part of it
                rel = full.relative_to(self.root).as_posix()
                if prefix and not (rel == prefix or rel.startswith(prefix + "/")):
                    continue
                if needle and needle not in rel.lower():
                    continue
                st = full.stat()
                rows.append({"path": rel, "size": st.st_size, "mtime": int(st.st_mtime),
                             "version": version_of(full.read_bytes())})
        rows.sort(key=lambda r: r["path"])
        return rows
