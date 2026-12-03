"""Live worktree WIP rescue & project memory reconciliation for Atlas Chat.

Plugs into ctx_sync.py and the existing SYNC // (#syncPanel) UI.
Uses temporary GIT_INDEX_FILE plumbing so rescue snapshots never switch branches,
never reset files, and never disturb another active agent session.
Standard library only.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import ctx_sync

MEMORY_FILES = ("HANDOFF.md", "AGENTS.md", "CLAUDE.md", "GEMINI.md", "REPO_MAP.md", "INBOX.md", "IDEA_STREAM.md", "swarm/BOARD.md")
TOOL_RENAMES = {
    "atlas-commander__test_suite_list": "test_suite__test_suite_list",
}
_PATH_TOKEN_RE = re.compile(
    r"`((?:atlas-rust-desktop|services|ClaudeContextMonitor|docker|skills|swarm|src|tests|validation-tests)"
    r"/[A-Za-z0-9_./-]+)`"
)
_HEADING_SPLIT_RE = re.compile(r"(?m)^(?=##\s+)")


def find_repo_root(start: str | None = None) -> str | None:
    seeds = [start, os.environ.get("ATLAS_WORKSPACE"), os.getcwd(), os.path.dirname(os.path.abspath(__file__))]
    for seed in seeds:
        if not seed:
            continue
        cur = Path(seed).resolve()
        for parent in (cur, *cur.parents):
            if (parent / ".git").exists():
                return str(parent)
    return None


def _git(cwd: str, args: list[str], env: dict[str, str] | None = None, timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "safe.directory=*", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def scan_worktrees(repo_root: str) -> dict:
    """List all git worktrees, dirty file counts, stashes, and optional live PR state."""
    if not repo_root or not os.path.isdir(repo_root):
        return {"ok": False, "worktrees": [], "stashes": [], "pr": None, "error": "No git repository found."}
    wt_proc = _git(repo_root, ["worktree", "list", "--porcelain"])
    raw_entries: list[dict] = []
    cur: dict = {}
    for line in wt_proc.stdout.splitlines():
        if not line.strip():
            if cur.get("path"):
                raw_entries.append(cur)
            cur = {}
        elif line.startswith("worktree "):
            cur["path"] = line[9:].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[5:].strip()[:12]
        elif line.startswith("branch "):
            cur["branch"] = line[7:].strip().removeprefix("refs/heads/")
        elif line == "detached":
            cur.setdefault("branch", "detached")
        elif line == "prunable":
            cur["prunable"] = True
    if cur.get("path"):
        raw_entries.append(cur)

    worktrees = []
    for item in raw_entries:
        wt_path = item["path"]
        exists = os.path.isdir(wt_path)
        modified, untracked = 0, 0
        if exists and not item.get("prunable"):
            try:
                st = _git(wt_path, ["status", "--porcelain"], timeout=8)
                if st.returncode == 0:
                    for sline in st.stdout.splitlines():
                        if sline.startswith("??"):
                            untracked += 1
                        elif sline.strip():
                            modified += 1
            except (OSError, subprocess.SubprocessError):
                pass
        worktrees.append({
            "path": wt_path,
            "name": os.path.basename(wt_path.rstrip("/\\")),
            "branch": item.get("branch", "unknown"),
            "head": item.get("head", ""),
            "exists": exists,
            "prunable": bool(item.get("prunable")),
            "modified": modified,
            "untracked": untracked,
            "dirty": (modified + untracked) > 0,
        })

    stashes = []
    st_proc = _git(repo_root, ["stash", "list"])
    if st_proc.returncode == 0:
        stashes = [ln.strip() for ln in st_proc.stdout.splitlines() if ln.strip()][:20]

    pr_info = None
    try:
        gh = subprocess.run(
            ["gh", "pr", "view", "--json", "number,title,state,url,reviewDecision"],
            cwd=repo_root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=4,
        )
        if gh.returncode == 0 and gh.stdout.strip():
            pr_info = json.loads(gh.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        pr_info = None

    return {
        "ok": True,
        "repo_root": repo_root,
        "worktrees": worktrees,
        "dirty_count": sum(1 for w in worktrees if w["dirty"]),
        "stashes": stashes,
        "pr": pr_info,
    }


def rescue_wip(repo_root: str, target_paths: list[str] | None = None, data_dir: str = "", project: str = "default") -> dict:
    """Create non-destructive `rescue/<name>-<ts>` snapshot branches for dirty worktrees using a temp index."""
    scan = scan_worktrees(repo_root)
    if not scan.get("ok"):
        return {"ok": False, "rescued": [], "error": scan.get("error", "Scan failed")}
    allowed = {os.path.normcase(os.path.abspath(p)) for p in target_paths} if target_paths else None
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    rescued = []
    errors = []

    for wt in scan["worktrees"]:
        wt_path = wt["path"]
        if not wt["dirty"] or not wt["exists"] or wt["prunable"]:
            continue
        if allowed and os.path.normcase(os.path.abspath(wt_path)) not in allowed:
            continue
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", wt["name"] or "worktree").strip("-")[:32] or "worktree"
        ref_name = f"rescue/{slug}-{ts}"
        fd, tmp_idx = tempfile.mkstemp(prefix="atlas-rescue-idx-", suffix=".idx")
        os.close(fd)
        try:
            os.unlink(tmp_idx)  # git initializes a fresh index file when missing
            env = {
                **os.environ,
                "GIT_INDEX_FILE": tmp_idx,
                "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "Atlas Rescue"),
                "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "rescue@atlas.local"),
                "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "Atlas Rescue"),
                "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "rescue@atlas.local"),
            }
            head_proc = _git(wt_path, ["rev-parse", "--verify", "HEAD"], env=env)
            parent = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
            if parent:
                _git(wt_path, ["read-tree", parent], env=env)
            add_p = _git(wt_path, ["add", "-A"], env=env, timeout=25)
            if add_p.returncode != 0:
                errors.append(f"{wt['name']}: git add failed ({add_p.stderr.strip()[:120]})")
                continue
            tree_p = _git(wt_path, ["write-tree"], env=env)
            tree = tree_p.stdout.strip()
            if tree_p.returncode != 0 or not tree:
                errors.append(f"{wt['name']}: write-tree failed")
                continue
            msg = f"wip: auto-rescue snapshot from {wt['name']} ({wt['branch']})"
            commit_args = ["commit-tree", tree, *( ["-p", parent] if parent else [] ), "-m", msg]
            com_p = _git(wt_path, commit_args, env=env)
            commit_sha = com_p.stdout.strip()
            if com_p.returncode != 0 or not commit_sha:
                errors.append(f"{wt['name']}: commit-tree failed")
                continue
            up_p = _git(wt_path, ["update-ref", f"refs/heads/{ref_name}", commit_sha], env=env)
            if up_p.returncode != 0:
                errors.append(f"{wt['name']}: update-ref failed")
                continue
            entry = {"worktree": wt["name"], "path": wt_path, "branch": ref_name, "commit": commit_sha[:12],
                     "modified": wt["modified"], "untracked": wt["untracked"]}
            rescued.append(entry)
            if data_dir:
                ctx_sync.note(data_dir, project,
                              f"Rescued uncommitted WIP in {wt['name']} -> {ref_name} ({commit_sha[:8]})",
                              source="memory-sync", kind="fact")
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{wt['name']}: {exc}")
        finally:
            if os.path.exists(tmp_idx):
                try:
                    os.unlink(tmp_idx)
                except OSError:
                    pass
    return {"ok": True, "rescued": rescued, "errors": errors}


def _dedupe_sections(text: str) -> tuple[str, int]:
    parts = _HEADING_SPLIT_RE.split(text)
    if len(parts) <= 2:
        return text, 0
    kept = [parts[0]]
    seen_norm: set[str] = set()
    removed = 0
    for block in parts[1:]:
        norm = re.sub(r"\s+", " ", block.strip())
        if norm in seen_norm:
            removed += 1
            continue
        seen_norm.add(norm)
        kept.append(block)
    return "".join(kept), removed


def audit_and_reconcile_memories(repo_root: str, apply_fixes: bool = False, data_dir: str = "", project: str = "default") -> dict:
    """Inspect project memory files for encoding corruption, duplicate sections, and stale paths/tools."""
    findings = []
    amended = []
    if not repo_root or not os.path.isdir(repo_root):
        return {"ok": False, "findings": [], "amended": [], "error": "No repo_root"}

    for rel in MEMORY_FILES:
        fpath = os.path.join(repo_root, rel)
        if not os.path.isfile(fpath):
            continue
        try:
            raw_bytes = Path(fpath).read_bytes()
        except OSError:
            continue

        has_nulls = b"\x00" in raw_bytes
        had_bad_utf8 = False
        try:
            clean_bytes = raw_bytes.replace(b"\x00", b"")
            orig_text = clean_bytes.decode("utf-8")
        except UnicodeDecodeError:
            had_bad_utf8 = True
            orig_text = raw_bytes.replace(b"\x00", b"").decode("utf-8", errors="replace")

        new_text = orig_text
        reasons = []
        if has_nulls or had_bad_utf8:
            reasons.append("stripped binary/non-UTF-8 bytes")
            findings.append({"file": rel, "kind": "encoding", "detail": "Contains null or invalid UTF-8 bytes"})

        deduped, dup_count = _dedupe_sections(new_text)
        if dup_count:
            new_text = deduped
            reasons.append(f"collapsed {dup_count} duplicate ## section(s)")
            findings.append({"file": rel, "kind": "duplicate_section", "detail": f"{dup_count} repeated heading section(s)"})

        for old_tool, new_tool in TOOL_RENAMES.items():
            if old_tool in new_text:
                new_text = new_text.replace(old_tool, new_tool)
                reasons.append(f"renamed {old_tool} -> {new_tool}")
                findings.append({"file": rel, "kind": "stale_tool", "detail": f"{old_tool} -> {new_tool}"})

        missing_paths = []
        for match in _PATH_TOKEN_RE.finditer(new_text):
            candidate = match.group(1).rstrip("/")
            if "*" in candidate or "…" in candidate or "..." in candidate:
                continue
            if not os.path.exists(os.path.join(repo_root, candidate)):
                if candidate not in missing_paths:
                    missing_paths.append(candidate)
        for mp in missing_paths:
            findings.append({"file": rel, "kind": "missing_path", "detail": f"Referenced path not found: {mp}"})

        if apply_fixes and reasons and (new_text != orig_text or has_nulls or had_bad_utf8):
            fd, tmp = tempfile.mkstemp(prefix=".mem-", suffix=".tmp", dir=os.path.dirname(fpath) or repo_root)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
                    out.write(new_text)
                os.replace(tmp, fpath)
                amended.append({"file": rel, "changes": reasons})
                if data_dir:
                    ctx_sync.note(data_dir, project, f"Amended {rel}: {', '.join(reasons)}",
                                  source="memory-sync", kind="decision")
            except OSError:
                if os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass

    return {"ok": True, "findings": findings, "amended": amended}


def write_report(repo_root: str, data_dir: str, scan: dict, mem: dict, rescue: dict | None = None) -> str:
    """Write SYNC_REPORT.md in data_dir/.atlas/ and return the markdown summary."""
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# Atlas Recovery & Memory Sync Report ({now})",
        "",
        "## 1. Worktrees & WIP Status",
    ]
    for w in scan.get("worktrees", []):
        tag = f"DIRTY ({w['modified']}M, {w['untracked']}U)" if w.get("dirty") else "CLEAN"
        lines.append(f"- `{w['name']}` (`{w['branch']}` @ `{w['head']}`): **{tag}**")
    if rescue and rescue.get("rescued"):
        lines += ["", "### Rescued Branches"]
        for r in rescue["rescued"]:
            lines.append(f"- `{r['worktree']}` -> `{r['branch']}` (`{r['commit']}`)")
    lines += ["", "## 2. Memory Integrity & Amendments"]
    if mem.get("amended"):
        for a in mem["amended"]:
            lines.append(f"- **[AMENDED]** `{a['file']}`: {', '.join(a['changes'])}")
    stale = [f for f in mem.get("findings", []) if f["kind"] == "missing_path"]
    for f in stale:
        lines.append(f"- **[STALE PATH]** `{f['file']}`: {f['detail']}")
    if not mem.get("findings") and not mem.get("amended"):
        lines.append("- **[GOOD]** All checked project memory files are clean UTF-8 with no duplicate blocks or missing paths.")
    report_md = "\n".join(lines) + "\n"

    target_dir = os.path.join(data_dir or repo_root, ".atlas")
    try:
        os.makedirs(target_dir, exist_ok=True)
        Path(os.path.join(target_dir, "SYNC_REPORT.md")).write_text(report_md, encoding="utf-8")
    except OSError:
        pass
    return report_md


def run(repo_root: str | None = None, data_dir: str = "", project: str = "default", mode: str = "scan") -> dict:
    root = find_repo_root(repo_root)
    if not root:
        return {"ok": False, "error": "Could not locate git repository root."}
    mode = str(mode or "scan").strip().lower()
    rescue_res = None
    if mode in ("rescue", "rescue_wip", "full"):
        rescue_res = rescue_wip(root, data_dir=data_dir, project=project)
    apply_mem = mode in ("reconcile", "amend_memories", "full")
    mem_res = audit_and_reconcile_memories(root, apply_fixes=apply_mem, data_dir=data_dir, project=project)
    scan_res = scan_worktrees(root)
    report_md = write_report(root, data_dir, scan_res, mem_res, rescue_res) if mode != "scan" else ""
    return {
        "ok": True,
        "mode": mode,
        "repo_root": root,
        "scan": scan_res,
        "memories": mem_res,
        "rescue": rescue_res,
        "report": report_md,
    }
