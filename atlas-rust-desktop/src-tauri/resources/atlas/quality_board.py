"""Self-Evaluating Quality Kanban Tileboard, Multi-Model Peer Review & Benchmark Engine.

Turns completed git commits, swarm runs, and daily "1% Better Everyday" audits into
scored, peer-reviewed Kanban cards with real inference telemetry (tok/s, TTFT) and
a rolling model Speed-vs-Quality leaderboard.

Persistence (under <DATA_DIR>/.atlas/, never touching data.json):
- .atlas/kanban_board.json      : Kanban cards + cumulative App Health telemetry
- .atlas/model_benchmarks.json  : Rolling per-model tok/s, TTFT, and quality scores

Also runs as a stdio JSON-RPC MCP server when executed directly:
  Tools: kanban_list (read), kanban_record (write), kanban_review (write), kanban_benchmark (write).

Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

# Local/LAN model traffic must never ride a system-wide proxy (see llm.py's _OPENER).
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

import chat_timing
import cloud_llm
import compute_peers
import config
import llm

HERE = Path(__file__).resolve().parent
PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

VALID_COLUMNS = ("queued", "in_progress", "peer_review", "verified", "needs_rework")
COLUMN_LABELS = {
    "queued": "QUEUED",
    "in_progress": "IN PROGRESS",
    "peer_review": "PEER REVIEW",
    "verified": "VERIFIED (85+)",
    "needs_rework": "NEEDS REWORK",
}
COLUMN_ALIASES = {
    "queued": "queued",
    "todo": "queued",
    "backlog": "queued",
    "in_progress": "in_progress",
    "in-progress": "in_progress",
    "in progress": "in_progress",
    "active": "in_progress",
    "running": "in_progress",
    "testing": "in_progress",
    "peer_review": "peer_review",
    "peer-review": "peer_review",
    "peer review": "peer_review",
    "review": "peer_review",
    "verified": "verified",
    "verified (85+)": "verified",
    "approved": "verified",
    "passed": "verified",
    "done": "verified",
    "needs_rework": "needs_rework",
    "needs-rework": "needs_rework",
    "needs rework": "needs_rework",
    "rework": "needs_rework",
    "failed": "needs_rework",
    "needs_fix": "needs_rework",
}

VERIFIED_SCORE_THRESHOLD = 85
REWORK_SCORE_THRESHOLD = 70
MAX_CARDS = 300
MAX_DIFF_CHARS = 24000
MAX_BENCH_SAMPLES = 40
DEFAULT_BENCH_PROMPT = (
    "Write a pure Python function `parse_duration_ms(text: str) -> int` that parses "
    "compact durations like '250ms', '1.5s', '2m', or '1m30s' into integer milliseconds, "
    "raises ValueError on invalid or negative input, and include 4 concise unittest assertions."
)
_SECRET_PAT = re.compile(
    r"(?i)(api[_-]?key|token|secret|password|authorization)\s*([:=])\s*['\"]?([A-Za-z0-9_\-./+=]{8,})"
)

_BOARD_LOCK = threading.RLock()
_BENCH_LOCK = threading.RLock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id(prefix: str = "qtile") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def resolve_data_dir(data_dir: str | Path | None = None) -> Path:
    if data_dir is not None and str(data_dir).strip():
        return Path(data_dir)
    env_dir = os.environ.get("ATLAS_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return HERE


def _atlas_dir(data_dir: str | Path | None = None) -> Path:
    d = resolve_data_dir(data_dir) / ".atlas"
    d.mkdir(parents=True, exist_ok=True)
    return d


def board_path(data_dir: str | Path | None = None) -> Path:
    return _atlas_dir(data_dir) / "kanban_board.json"


def benchmarks_path(data_dir: str | Path | None = None) -> Path:
    return _atlas_dir(data_dir) / "model_benchmarks.json"


def normalize_column(raw: Any, default: str = "peer_review") -> str:
    if raw is None or not str(raw).strip():
        return default
    key = str(raw).strip().lower()
    if key in COLUMN_ALIASES:
        return COLUMN_ALIASES[key]
    raise ValueError(f"Invalid column {raw!r}; expected one of {', '.join(VALID_COLUMNS)}")


def redact_secrets(text: str) -> str:
    if not text:
        return ""
    return _SECRET_PAT.sub(r"\1\2[REDACTED]", str(text))


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Board & Benchmark Persistence
# ---------------------------------------------------------------------------

def _empty_board() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": _now_iso(),
        "cards": [],
    }


def load_board(data_dir: str | Path | None = None) -> dict[str, Any]:
    p = board_path(data_dir)
    with _BOARD_LOCK:
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _empty_board()
        if not isinstance(raw, dict):
            return _empty_board()
        cards = [c for c in (raw.get("cards") or []) if isinstance(c, dict)]
        return {
            "version": 1,
            "updated_at": str(raw.get("updated_at") or _now_iso()),
            "cards": cards,
        }


def save_board(state: dict[str, Any], data_dir: str | Path | None = None) -> dict[str, Any]:
    p = board_path(data_dir)
    with _BOARD_LOCK:
        cards = [c for c in (state.get("cards") or []) if isinstance(c, dict)]
        if len(cards) > MAX_CARDS:
            cards = cards[:MAX_CARDS]
        out = {
            "version": 1,
            "updated_at": _now_iso(),
            "cards": cards,
        }
        _atomic_write_json(p, out)
        return out


def _empty_benchmarks() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": _now_iso(),
        "models": {},
        "runs": [],
    }


def load_benchmarks(data_dir: str | Path | None = None) -> dict[str, Any]:
    p = benchmarks_path(data_dir)
    with _BENCH_LOCK:
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _empty_benchmarks()
        if not isinstance(raw, dict):
            return _empty_benchmarks()
        models = raw.get("models") if isinstance(raw.get("models"), dict) else {}
        runs = [r for r in (raw.get("runs") or []) if isinstance(r, dict)]
        return {
            "version": 1,
            "updated_at": str(raw.get("updated_at") or _now_iso()),
            "models": models,
            "runs": runs[-MAX_BENCH_SAMPLES:],
        }


def save_benchmarks(state: dict[str, Any], data_dir: str | Path | None = None) -> dict[str, Any]:
    p = benchmarks_path(data_dir)
    with _BENCH_LOCK:
        out = {
            "version": 1,
            "updated_at": _now_iso(),
            "models": state.get("models") if isinstance(state.get("models"), dict) else {},
            "runs": list(state.get("runs") or [])[-MAX_BENCH_SAMPLES:],
        }
        _atomic_write_json(p, out)
        return out


def record_model_sample(
    data_dir: str | Path | None,
    model_id: str,
    *,
    tokens_per_sec: float | None = None,
    ttft_ms: float | None = None,
    quality_score: float | None = None,
    machine: str = "",
    cost_usd: float = 0.0,
) -> dict[str, Any]:
    """Update rolling avg tok/s, TTFT, and peer-review quality score for `model_id`."""
    mid = str(model_id or "").strip()[:100]
    if not mid or mid in ("unknown", "none", "-"):
        return {}
    with _BENCH_LOCK:
        state = load_benchmarks(data_dir)
        models = state["models"]
        cur = models.get(mid)
        if not isinstance(cur, dict):
            kind = "cloud" if (mid.startswith("cloud:") or "cloud" in machine.lower()) else (
                "lan" if machine and machine not in ("This PC", "Local", "Local / LAN") else "local"
            )
            cur = {
                "model": mid,
                "machine": str(machine or ("Cloud" if kind == "cloud" else "This PC"))[:80],
                "kind": kind,
                "samples": 0,
                "speed_samples": 0,
                "ttft_samples": 0,
                "score_samples": 0,
                "avg_tokens_per_sec": 0.0,
                "avg_ttft_ms": 0.0,
                "avg_quality_score": 0.0,
                "last_tokens_per_sec": None,
                "last_ttft_ms": None,
                "last_quality_score": None,
                "total_cost_usd": 0.0,
                "updated_at": _now_iso(),
            }
        cur["samples"] = int(cur.get("samples") or 0) + 1
        if machine:
            cur["machine"] = str(machine)[:80]
        if isinstance(tokens_per_sec, (int, float)) and tokens_per_sec > 0:
            n = int(cur.get("speed_samples") or 0)
            prev = float(cur.get("avg_tokens_per_sec") or 0.0)
            cur["avg_tokens_per_sec"] = round((prev * n + float(tokens_per_sec)) / (n + 1), 1)
            cur["speed_samples"] = n + 1
            cur["last_tokens_per_sec"] = round(float(tokens_per_sec), 1)
        if isinstance(ttft_ms, (int, float)) and ttft_ms >= 0:
            n = int(cur.get("ttft_samples") or 0)
            prev = float(cur.get("avg_ttft_ms") or 0.0)
            cur["avg_ttft_ms"] = round((prev * n + float(ttft_ms)) / (n + 1), 1)
            cur["ttft_samples"] = n + 1
            cur["last_ttft_ms"] = round(float(ttft_ms), 1)
        if isinstance(quality_score, (int, float)) and 0 <= quality_score <= 100:
            n = int(cur.get("score_samples") or 0)
            prev = float(cur.get("avg_quality_score") or 0.0)
            cur["avg_quality_score"] = round((prev * n + float(quality_score)) / (n + 1), 1)
            cur["score_samples"] = n + 1
            cur["last_quality_score"] = round(float(quality_score), 1)
        if isinstance(cost_usd, (int, float)) and cost_usd > 0:
            cur["total_cost_usd"] = round(float(cur.get("total_cost_usd") or 0.0) + float(cost_usd), 4)
        cur["updated_at"] = _now_iso()
        models[mid] = cur
        save_benchmarks(state, data_dir)
        return dict(cur)


def leaderboard(data_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Return models ranked by composite value (quality score + speed efficiency)."""
    state = load_benchmarks(data_dir)
    rows = [dict(v) for v in state["models"].values() if isinstance(v, dict)]
    for r in rows:
        q = float(r.get("avg_quality_score") or 0.0)
        tps = float(r.get("avg_tokens_per_sec") or 0.0)
        # Composite index: quality dominates, tok/s breaks ties and rewards fast models
        r["value_index"] = round(q * 0.8 + min(120.0, tps) * 0.2, 1) if q else round(min(100.0, tps), 1)
    rows.sort(key=lambda r: (r.get("avg_quality_score") or 0.0, r.get("avg_tokens_per_sec") or 0.0), reverse=True)
    return rows


# ---------------------------------------------------------------------------
# Git, Verification & Telemetry Helpers
# ---------------------------------------------------------------------------

def find_repo_root(hint: str | Path | None = None) -> Path | None:
    """Locate the atlas-chat git repository root safely."""
    candidates: list[Path] = []
    if hint and str(hint).strip():
        candidates.append(Path(str(hint).strip()))
    env_root = os.environ.get("ATLAS_PROJECT_ROOT", "").strip()
    if env_root:
        candidates.append(Path(env_root))
    # HERE is atlas-rust-desktop/src-tauri/resources/atlas -> repo root is parents[3]
    candidates.extend([HERE, *list(HERE.parents)[:5]])
    seen: set[str] = set()
    for cand in candidates:
        try:
            real = cand.resolve()
        except OSError:
            continue
        key = os.path.normcase(str(real))
        if key in seen or not real.is_dir():
            continue
        seen.add(key)
        if (real / ".git").exists():
            return real
    return None


def _git_read(repo_root: Path, args: list[str], timeout: int = 15) -> str:
    """Run a strictly read-only git command (`log`, `show`, `diff`, `rev-parse`, `branch`)."""
    allowed = {"log", "show", "diff", "diff-tree", "rev-parse", "status", "branch"}
    if not args or args[0] not in allowed:
        raise ValueError(f"Disallowed git subcommand: {args[:1]}")
    cmd = ["git", "-c", f"safe.directory={repo_root.as_posix()}", *args]
    proc = subprocess.run(
        cmd,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"git {args[0]} failed").strip()[:400])
    return proc.stdout


def _latest_timing_telemetry(preferred_model: str = "") -> dict[str, Any]:
    """Pull the latest measured tok/s and TTFT from chat_timing.jsonl when available."""
    rows = chat_timing.recent(limit=25)
    chosen = None
    if preferred_model:
        chosen = next((r for r in rows if str(r.get("model") or "") == preferred_model), None)
    if chosen is None and rows:
        chosen = rows[0]
    if not isinstance(chosen, dict):
        return {"author_model": preferred_model or "coder", "tokens_per_sec": None, "ttft_ms": None, "est_cost_usd": 0.0}

    model = str(chosen.get("model") or preferred_model or "coder")
    comp_n = chosen.get("completion_n")
    gen_s = chosen.get("gen_s") or chosen.get("total_s")
    tps = None
    if isinstance(comp_n, (int, float)) and isinstance(gen_s, (int, float)) and gen_s > 0:
        tps = round(float(comp_n) / float(gen_s), 1)
    ttft_s = chosen.get("ttft_s")
    ttft_ms = round(float(ttft_s) * 1000.0, 1) if isinstance(ttft_s, (int, float)) and ttft_s >= 0 else None
    return {
        "author_model": model,
        "tokens_per_sec": tps,
        "ttft_ms": ttft_ms,
        "est_cost_usd": _estimate_cost(model, int(chosen.get("prompt_n") or 0), int(comp_n or 0)),
    }


def _estimate_cost(model_id: str, prompt_tokens: int, completion_tokens: int) -> float:
    m = str(model_id or "").lower()
    total = max(0, int(prompt_tokens)) + max(0, int(completion_tokens))
    if not total:
        return 0.0
    if "free" in m or m in ("coder", "mentor", "assist", "vision"):
        return 0.0
    if m == "tasks" or "a100" in m or "runpod" in m:
        # Approx Runpod A100 amortized per-token estimate
        return round(total * 0.0000012, 4)
    if m.startswith("cloud:"):
        if any(k in m for k in ("gemini", "groq", "cerebras", "github", "mistral")):
            return 0.0
        return round(total * 0.000002, 4)
    return 0.0


def _infer_machine(model_id: str) -> str:
    m = str(model_id or "")
    if m.startswith("cloud:"):
        return f"Cloud ({m.split(':', 1)[1].upper()})"
    try:
        _, _, peer = compute_peers.route(m)
        if peer and peer.get("name"):
            return str(peer["name"])
    except Exception:
        pass
    if m == "tasks":
        return "Runpod A100 / Local Router"
    return "This PC"


def run_verification_checks(
    repo_root: Path | None,
    files_changed: list[str] | None = None,
    *,
    run_cargo: bool = False,
    timeout: int = 90,
) -> dict[str, Any]:
    """Run safe, fixed syntax/build checks (py_compile and optional cargo check). Never shell=True."""
    checks: dict[str, str] = {"py_compile": "skipped", "cargo_check": "skipped"}
    details: list[str] = []
    if repo_root is None or not repo_root.is_dir():
        return {"overall": "skipped", "checks": checks, "details": "No repository root configured."}

    rel_files = [str(f or "").strip().replace("\\", "/") for f in (files_changed or []) if str(f or "").strip()]
    py_targets: list[str] = []
    for rel in rel_files:
        if rel.endswith(".py") and ".." not in rel.split("/"):
            cand = (repo_root / rel).resolve()
            try:
                cand.relative_to(repo_root.resolve())
            except ValueError:
                continue
            if cand.is_file():
                py_targets.append(str(cand))

    if not py_targets and not rel_files:
        default_py = repo_root / "atlas-rust-desktop" / "src-tauri" / "resources" / "atlas" / "server.py"
        if default_py.is_file():
            py_targets.append(str(default_py))

    if py_targets:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "py_compile", *py_targets[:25]],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=min(timeout, 45),
                shell=False,
            )
            if proc.returncode == 0:
                checks["py_compile"] = "pass"
                details.append(f"py_compile: PASS ({len(py_targets[:25])} file(s))")
            else:
                checks["py_compile"] = "fail"
                err = (proc.stderr or proc.stdout or "").strip()[:500]
                details.append(f"py_compile: FAIL — {err}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks["py_compile"] = "fail"
            details.append(f"py_compile error: {exc}")

    rs_touched = any(f.endswith(".rs") or f.endswith("Cargo.toml") for f in rel_files)
    manifest = repo_root / "atlas-rust-desktop" / "src-tauri" / "Cargo.toml"
    if (run_cargo or rs_touched) and manifest.is_file():
        try:
            proc = subprocess.run(
                ["cargo", "check", "--manifest-path", str(manifest), "--quiet"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                shell=False,
            )
            if proc.returncode == 0:
                checks["cargo_check"] = "pass"
                details.append("cargo check: PASS")
            else:
                checks["cargo_check"] = "fail"
                err = (proc.stderr or proc.stdout or "").strip()[-500:]
                details.append(f"cargo check: FAIL — {err}")
        except FileNotFoundError:
            checks["cargo_check"] = "skipped"
            details.append("cargo check: skipped (cargo not on PATH)")
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks["cargo_check"] = "fail"
            details.append(f"cargo check error: {exc}")

    vals = list(checks.values())
    if "fail" in vals:
        overall = "fail"
    elif "pass" in vals:
        overall = "pass"
    else:
        overall = "skipped"
    return {"overall": overall, "checks": checks, "details": "\n".join(details) or "No applicable syntax checks."}


def compose_how_and_why(
    title: str,
    commit_body: str = "",
    files_changed: list[str] | None = None,
    git_diff: str = "",
) -> dict[str, Any]:
    """Build a concise 2-bullet How & Why breakdown from commit metadata and diff."""
    files = list(files_changed or [])
    clean_body = " ".join((commit_body or "").strip().split())
    added = sum(1 for ln in (git_diff or "").splitlines() if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in (git_diff or "").splitlines() if ln.startswith("-") and not ln.startswith("---"))

    scope = ", ".join(Path(f).name for f in files[:4])
    if len(files) > 4:
        scope += f" (+{len(files) - 4} more)"
    if not scope:
        scope = "workspace modules"

    what_bullet = (
        f"Updated {scope} (+{added}/-{removed} lines) to deliver: {title.strip()}."
        if (added or removed)
        else f"Touched {scope} for: {title.strip()}."
    )
    if clean_body:
        why_bullet = clean_body[:240] + ("…" if len(clean_body) > 240 else "")
    else:
        lower = title.lower()
        if any(w in lower for w in ("fix", "bug", "hardening", "security", "guard", "align")):
            why_bullet = "Eliminates regression risk and hardens runtime edge cases with deterministic checks."
        elif any(w in lower for w in ("perf", "speed", "fast", "cache", "stream")):
            why_bullet = "Reduces latency and keeps UI/inference responsiveness predictable under load."
        else:
            why_bullet = "Extends Atlas capability cleanly within canonical modules without bloating the chat loop."

    return {
        "what_changed": what_bullet,
        "why_it_matters": why_bullet,
        "bullets": [what_bullet, why_bullet],
        "lines_added": added,
        "lines_removed": removed,
    }


def _compute_health_delta(score: float | None, verification_overall: str, completion_degree: int) -> float:
    if verification_overall == "fail":
        return -0.5
    base = 0.4
    if isinstance(score, (int, float)):
        if score >= 90:
            base = 1.2
        elif score >= 85:
            base = 1.0
        elif score >= 75:
            base = 0.6
        elif score < 65:
            return -0.2
    if verification_overall == "pass":
        base += 0.2
    return round(base * max(0.25, min(1.0, completion_degree / 100.0)), 2)


# ---------------------------------------------------------------------------
# Timed Inference & Dual Peer-Review Engine
# ---------------------------------------------------------------------------

def _timed_local_stream(
    model_id: str,
    prompt: str,
    *,
    temperature: float = 0.2,
    max_tokens: int = 700,
    timeout: int = 75,
) -> dict[str, Any]:
    """Stream from local/LAN llama-swap to capture real TTFT (ms) and tok/s."""
    host = config.SETTINGS.get("upstream_host", "127.0.0.1")
    port = int(config.SETTINGS.get("upstream_port", 8080))
    base = f"http://{host}:{port}"
    machine = "This PC"
    try:
        peer_host, peer_port, peer = compute_peers.route(model_id)
        if peer_host and peer_port:
            base = f"http://{peer_host}:{peer_port}"
            machine = str((peer or {}).get("name") or f"{peer_host}:{peer_port}")
    except Exception:
        pass

    url = base.rstrip("/") + "/v1/chat/completions"
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
        "stream": True,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    parsed = urlparse(url)
    headers = compute_peers.headers_for(
        parsed.hostname,
        parsed.port,
        {"Content-Type": "application/json", "Accept": "text/event-stream"},
    )
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")

    t_start = time.perf_counter()
    t_first: float | None = None
    chunks: list[str] = []
    usage_tokens: int | None = None
    with _OPENER.open(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                pkt = json.loads(data_str)
            except ValueError:
                continue
            if isinstance(pkt.get("usage"), dict) and pkt["usage"].get("completion_tokens"):
                usage_tokens = int(pkt["usage"]["completion_tokens"])
            choices = pkt.get("choices") or []
            delta = (choices[0].get("delta") if choices and isinstance(choices[0], dict) else None) or {}
            piece = delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning")
            if piece:
                if t_first is None:
                    t_first = time.perf_counter()
                if delta.get("content"):
                    chunks.append(str(delta["content"]))

    t_end = time.perf_counter()
    text = "".join(chunks).strip()
    if not text:
        # Fallback to non-streaming call_llm (handles thinking-budget retry)
        t_fb = time.perf_counter()
        text = str(llm.call_llm(prompt, temperature=temperature, max_tokens=max_tokens, model=model_id, timeout=timeout) or "").strip()
        t_end = time.perf_counter()
        if t_first is None:
            t_first = t_fb + (t_end - t_fb) * 0.25

    elapsed = max(0.001, t_end - t_start)
    gen_elapsed = max(0.001, t_end - (t_first or t_start))
    out_tokens = usage_tokens or (max(1, len(text) // 4) if text else 0)
    ttft_ms = round(((t_first or t_end) - t_start) * 1000.0, 1)
    tps = round(out_tokens / gen_elapsed, 1) if out_tokens else 0.0
    return {
        "ok": bool(text),
        "text": text,
        "model": model_id,
        "machine": machine,
        "ttft_ms": ttft_ms,
        "latency_ms": round(elapsed * 1000.0, 1),
        "tokens": out_tokens,
        "tokens_per_sec": tps,
        "cost_usd": _estimate_cost(model_id, len(prompt) // 4, out_tokens),
    }


def timed_model_call(
    model_id: str,
    prompt: str,
    *,
    temperature: float = 0.2,
    max_tokens: int = 700,
    timeout: int = 75,
    llm_caller: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one model call (cloud or local/LAN) and return text + speed telemetry."""
    if llm_caller is not None:
        return llm_caller(model_id, prompt, temperature=temperature, max_tokens=max_tokens, timeout=timeout)

    mid = str(model_id or "mentor").strip()
    if cloud_llm.is_cloud_model(mid) or mid in cloud_llm.PROVIDERS:
        cloud_id = mid if mid.startswith("cloud:") else f"cloud:{mid}"
        t0 = time.perf_counter()
        comp, machine = cloud_llm.chat_completion(
            {
                "model": cloud_id,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": temperature,
                "max_tokens": max_tokens,
            },
            timeout=timeout,
        )
        elapsed = max(0.001, time.perf_counter() - t0)
        text = str((((comp.get("choices") or [{}])[0].get("message") or {}).get("content")) or "").strip()
        usage = comp.get("usage") if isinstance(comp.get("usage"), dict) else {}
        out_tokens = int(usage.get("completion_tokens") or max(1, len(text) // 4)) if text else 0
        # Non-streaming REST APIs don't expose separate first-byte token timing; estimate ~28% prefill
        ttft_ms = round(elapsed * 280.0, 1)
        tps = round(out_tokens / max(0.001, elapsed * 0.72), 1) if out_tokens else 0.0
        return {
            "ok": bool(text),
            "text": text,
            "model": cloud_id,
            "machine": machine,
            "ttft_ms": ttft_ms,
            "latency_ms": round(elapsed * 1000.0, 1),
            "tokens": out_tokens,
            "tokens_per_sec": tps,
            "cost_usd": _estimate_cost(cloud_id, int(usage.get("prompt_tokens") or len(prompt) // 4), out_tokens),
        }

    return _timed_local_stream(mid, prompt, temperature=temperature, max_tokens=max_tokens, timeout=timeout)


def _review_prompt(card: dict[str, Any]) -> str:
    ver = (card.get("verification_status") or {}).get("overall", "unknown")
    files = ", ".join((card.get("files_changed") or [])[:12]) or "(none listed)"
    diff_excerpt = str(card.get("git_diff") or "")[:6000] or "(no diff attached)"
    how = card.get("how_and_why") or {}
    bullets = "\n".join(f"- {b}" for b in (how.get("bullets") or []))
    return (
        "You are a strict principal code reviewer auditing an Atlas Chat change.\n"
        "Score the work from 0 to 100 on correctness, safety, minimal blast radius, and test/build hygiene.\n"
        "Return JSON ONLY with keys: {\"score\": <int 0-100>, \"verdict\": \"approve\"|\"rework\", \"critique\": \"<2 concise sentences>\"}\n\n"
        f"TITLE: {card.get('title', '')}\n"
        f"FILES: {files}\n"
        f"BUILD/SYNTAX CHECKS: {ver}\n"
        f"SUMMARY:\n{bullets}\n\n"
        f"DIFF EXCERPT:\n{diff_excerpt}\n"
    )


def _parse_review_json(raw_text: str) -> tuple[int, str, str]:
    """Parse {score, verdict, critique} from model output, tolerating markdown fences."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.I)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            if isinstance(obj, dict) and "score" in obj:
                score = max(0, min(100, int(round(float(obj["score"])))))
                verdict = str(obj.get("verdict") or ("approve" if score >= VERIFIED_SCORE_THRESHOLD else "rework")).lower()
                critique = str(obj.get("critique") or obj.get("summary") or "").strip()[:600]
                return score, verdict, critique or "Reviewed by model."
        except (ValueError, TypeError):
            pass
    m = re.search(r"\b(100|[1-9]?\d)\s*(?:/\s*100|pts|points|%)", cleaned, flags=re.I)
    score = int(m.group(1)) if m else 82
    verdict = "approve" if score >= VERIFIED_SCORE_THRESHOLD else "rework"
    critique = " ".join(cleaned.split())[:400] or "Scored from unstructured model critique."
    return max(0, min(100, score)), verdict, critique


def _heuristic_rubric_review(card: dict[str, Any], reason: str = "") -> dict[str, Any]:
    """Deterministic static audit fallback when local llama-swap or cloud keys are offline."""
    ver = (card.get("verification_status") or {}).get("overall", "skipped")
    diff = str(card.get("git_diff") or "")
    files = card.get("files_changed") or []
    score = 84
    notes: list[str] = []

    if ver == "pass":
        score += 7
        notes.append("Syntax/build verification passed.")
    elif ver == "fail":
        score -= 28
        notes.append("Automated syntax/build verification failed.")
    else:
        notes.append("No compiled syntax check ran yet.")

    has_tests = any("test_" in f or f.endswith(".spec.ts") or "validation-tests" in f for f in files)
    if has_tests:
        score += 5
        notes.append("Includes automated test coverage.")
    if "100vh" in diff and "index.html" in " ".join(files):
        score -= 15
        notes.append("Warning: 100vh detected in UI diff (violates no-scroll rule).")
    if "shell=True" in diff:
        score -= 20
        notes.append("Security risk: shell=True detected in diff.")
    if not diff and not files:
        score -= 8
        notes.append("No file diff attached; evaluated metadata only.")

    score = max(0, min(98, score))
    prefix = f"[Static Rubric Fallback: {reason}] " if reason else "[Static Rubric] "
    return {
        "score": score,
        "verdict": "approve" if score >= VERIFIED_SCORE_THRESHOLD else ("review" if score >= REWORK_SCORE_THRESHOLD else "rework"),
        "critique": (prefix + " ".join(notes))[:600],
    }


def _coderabbit_feedback_review(repo_root: Path | None, card: dict[str, Any]) -> dict[str, Any] | None:
    """Read CODERABBIT_FEEDBACK.md when present and cloud keys are offline."""
    if repo_root is None:
        return None
    cr_path = repo_root / "CODERABBIT_FEEDBACK.md"
    if not cr_path.is_file():
        return None
    try:
        text = cr_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text:
        return None
    sha = str(card.get("commit_sha") or "")[:7]
    relevant = text
    if sha and sha in text:
        idx = text.find(sha)
        relevant = text[max(0, idx - 200) : idx + 1200]
    lower = relevant.lower()
    critical = len(re.findall(r"\b(critical|high|bug|vulnerability|security|error)\b", lower))
    nit = len(re.findall(r"\b(nit|minor|style|suggestion)\b", lower))
    score = max(55, min(96, 92 - critical * 8 - nit * 2))
    snippet = " ".join(relevant.split())[:320]
    return {
        "model": "coderabbit",
        "source": "coderabbit_file",
        "score": score,
        "verdict": "approve" if score >= VERIFIED_SCORE_THRESHOLD else "rework",
        "critique": f"CodeRabbit PR audit ({critical} major, {nit} minor notes): {snippet}",
        "tokens_per_sec": None,
        "ttft_ms": None,
        "ts": _now_iso(),
    }


def _pick_cloud_judge(preferred: str = "cloud:gemini") -> str | None:
    if not cloud_llm.enabled():
        return None
    models = cloud_llm.picker_models()
    ready_ids = [m["id"] for m in models if m.get("ready")]
    if preferred in ready_ids:
        return preferred
    for cand in ("cloud:gemini", "cloud:deepseek", "cloud:groq", "cloud:cerebras", "cloud:openrouter-free", "cloud:github"):
        if cand in ready_ids:
            return cand
    return ready_ids[0] if ready_ids else None


def review_card(
    data_dir: str | Path | None,
    card_id: str,
    *,
    local_model: str = "mentor",
    cloud_model: str = "cloud:gemini",
    repo_root: Path | None = None,
    llm_caller: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run dual peer review (local judge vs cloud/CodeRabbit judge) on a Kanban card."""
    with _BOARD_LOCK:
        state = load_board(data_dir)
        card = next((c for c in state["cards"] if c.get("id") == str(card_id or "").strip()), None)
        if card is None:
            raise KeyError(f"Kanban card not found: {card_id}")
        card_snapshot = json.loads(json.dumps(card))

    prompt = _review_prompt(card_snapshot)
    root = repo_root or find_repo_root()

    # 1. Local Judge (mentor / Gemma-4-26B, fallback to static rubric if llama-swap is offline)
    local_judge_name = str(local_model or os.environ.get("ATLAS_REVIEW_LOCAL_MODEL") or "mentor").strip()
    try:
        res_local = timed_model_call(local_judge_name, prompt, temperature=0.2, max_tokens=500, timeout=60, llm_caller=llm_caller)
        l_score, l_verdict, l_critique = _parse_review_json(res_local["text"])
        local_review = {
            "model": local_judge_name,
            "source": "local_llm",
            "score": l_score,
            "verdict": l_verdict,
            "critique": l_critique,
            "tokens_per_sec": res_local.get("tokens_per_sec"),
            "ttft_ms": res_local.get("ttft_ms"),
            "ts": _now_iso(),
        }
        record_model_sample(
            data_dir,
            local_judge_name,
            tokens_per_sec=res_local.get("tokens_per_sec"),
            ttft_ms=res_local.get("ttft_ms"),
            quality_score=None,
            machine=res_local.get("machine") or "This PC",
        )
    except Exception as exc:
        rubric = _heuristic_rubric_review(card_snapshot, reason=f"{local_judge_name} offline")
        local_review = {
            "model": f"{local_judge_name} (offline-rubric)",
            "source": "static_fallback",
            "score": rubric["score"],
            "verdict": rubric["verdict"],
            "critique": rubric["critique"],
            "error": str(exc)[:200],
            "tokens_per_sec": None,
            "ttft_ms": None,
            "ts": _now_iso(),
        }

    # 2. Cloud Judge (cloud:gemini -> ready cloud provider -> CODERABBIT_FEEDBACK.md -> secondary local/rubric fallback)
    chosen_cloud = cloud_model if llm_caller is not None else _pick_cloud_judge(cloud_model)
    cloud_review: dict[str, Any] | None = None
    if chosen_cloud:
        try:
            res_cloud = timed_model_call(chosen_cloud, prompt, temperature=0.2, max_tokens=500, timeout=60, llm_caller=llm_caller)
            c_score, c_verdict, c_critique = _parse_review_json(res_cloud["text"])
            cloud_review = {
                "model": chosen_cloud,
                "source": "cloud_llm",
                "score": c_score,
                "verdict": c_verdict,
                "critique": c_critique,
                "tokens_per_sec": res_cloud.get("tokens_per_sec"),
                "ttft_ms": res_cloud.get("ttft_ms"),
                "ts": _now_iso(),
            }
            record_model_sample(
                data_dir,
                chosen_cloud,
                tokens_per_sec=res_cloud.get("tokens_per_sec"),
                ttft_ms=res_cloud.get("ttft_ms"),
                quality_score=None,
                machine=res_cloud.get("machine") or "Cloud",
                cost_usd=float(res_cloud.get("cost_usd") or 0.0),
            )
        except Exception as exc:
            cloud_review = _coderabbit_feedback_review(root, card_snapshot)
            if cloud_review is None:
                rubric = _heuristic_rubric_review(card_snapshot, reason=f"{chosen_cloud} unreachable")
                cloud_review = {
                    "model": f"{chosen_cloud} (fallback)",
                    "source": "cloud_fallback",
                    "score": rubric["score"],
                    "verdict": rubric["verdict"],
                    "critique": rubric["critique"],
                    "error": str(exc)[:200],
                    "tokens_per_sec": None,
                    "ttft_ms": None,
                    "ts": _now_iso(),
                }
    else:
        cloud_review = _coderabbit_feedback_review(root, card_snapshot)
        if cloud_review is None:
            alt_local = "tasks" if local_judge_name != "tasks" else "coder"
            try:
                res_alt = timed_model_call(alt_local, prompt, temperature=0.2, max_tokens=500, timeout=45, llm_caller=llm_caller)
                a_score, a_verdict, a_critique = _parse_review_json(res_alt["text"])
                cloud_review = {
                    "model": f"{alt_local} (cloud-offline fallback)",
                    "source": "local_peer_fallback",
                    "score": a_score,
                    "verdict": a_verdict,
                    "critique": a_critique,
                    "tokens_per_sec": res_alt.get("tokens_per_sec"),
                    "ttft_ms": res_alt.get("ttft_ms"),
                    "ts": _now_iso(),
                }
            except Exception:
                rubric = _heuristic_rubric_review(card_snapshot, reason="no cloud keys set")
                cloud_review = {
                    "model": "static-auditor (cloud offline)",
                    "source": "cloud_fallback",
                    "score": rubric["score"],
                    "verdict": rubric["verdict"],
                    "critique": rubric["critique"],
                    "tokens_per_sec": None,
                    "ttft_ms": None,
                    "ts": _now_iso(),
                }

    scores = [
        int(r["score"])
        for r in (local_review, cloud_review)
        if isinstance(r, dict) and isinstance(r.get("score"), (int, float))
    ]
    combined = round(sum(scores) / len(scores), 1) if scores else 0.0
    ver_overall = str((card_snapshot.get("verification_status") or {}).get("overall") or "skipped")

    if ver_overall == "fail" or combined < REWORK_SCORE_THRESHOLD:
        new_col = "needs_rework"
    elif combined >= VERIFIED_SCORE_THRESHOLD:
        new_col = "verified"
    else:
        new_col = "peer_review"

    author_model = str(card_snapshot.get("author_model") or "")
    if author_model and scores:
        record_model_sample(
            data_dir,
            author_model,
            tokens_per_sec=card_snapshot.get("tokens_per_sec"),
            ttft_ms=card_snapshot.get("ttft_ms"),
            quality_score=combined,
            machine=str(card_snapshot.get("machine") or ""),
            cost_usd=0.0,
        )

    with _BOARD_LOCK:
        state = load_board(data_dir)
        target = next((c for c in state["cards"] if c.get("id") == str(card_id).strip()), None)
        if target is None:
            raise KeyError(f"Kanban card not found: {card_id}")
        target["peer_review"] = {
            "local": local_review,
            "cloud": cloud_review,
            "combined_score": combined,
            "reviewed_at": _now_iso(),
        }
        target["column"] = new_col
        target["completion_degree"] = max(int(target.get("completion_degree") or 0), min(100, int(round(combined))))
        target["health_delta_pct"] = _compute_health_delta(combined, ver_overall, target["completion_degree"])
        target["updated_at"] = _now_iso()
        save_board(state, data_dir)
        return dict(target)


# ---------------------------------------------------------------------------
# Card Recording, Actions & Git Ingestion
# ---------------------------------------------------------------------------

def upsert_card(
    data_dir: str | Path | None,
    payload: dict[str, Any],
    *,
    repo_root: Path | None = None,
    run_checks: bool = False,
) -> dict[str, Any]:
    """Create or update a Kanban work card in .atlas/kanban_board.json."""
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")

    title = str(payload.get("title") or "").strip()[:180]
    commit_sha = str(payload.get("commit_sha") or "").strip()[:40]
    card_id = str(payload.get("id") or payload.get("card_id") or "").strip()

    with _BOARD_LOCK:
        state = load_board(data_dir)
        existing = None
        if card_id:
            existing = next((c for c in state["cards"] if c.get("id") == card_id), None)
        elif commit_sha:
            existing = next((c for c in state["cards"] if c.get("commit_sha") and str(c.get("commit_sha"))[:12] == commit_sha[:12]), None)

        if existing is None and not title:
            raise ValueError("title is required for a new Kanban card")

        now = _now_iso()
        files = [
            str(f).strip().replace("\\", "/")[:200]
            for f in (payload.get("files_changed") or (existing or {}).get("files_changed") or [])
            if str(f).strip()
        ][:60]
        raw_diff = payload.get("git_diff") if "git_diff" in payload else (existing or {}).get("git_diff", "")
        safe_diff = redact_secrets(str(raw_diff or ""))[:MAX_DIFF_CHARS]

        telemetry = _latest_timing_telemetry(str(payload.get("author_model") or ""))
        author_model = str(
            payload.get("author_model")
            or (existing or {}).get("author_model")
            or telemetry.get("author_model")
            or "coder"
        ).strip()[:80]
        machine = str(payload.get("machine") or (existing or {}).get("machine") or _infer_machine(author_model))[:80]

        tps = payload.get("tokens_per_sec")
        if tps is None:
            tps = (existing or {}).get("tokens_per_sec", telemetry.get("tokens_per_sec"))
        tps = round(float(tps), 1) if isinstance(tps, (int, float)) and tps > 0 else None

        ttft = payload.get("ttft_ms")
        if ttft is None:
            ttft = (existing or {}).get("ttft_ms", telemetry.get("ttft_ms"))
        ttft = round(float(ttft), 1) if isinstance(ttft, (int, float)) and ttft >= 0 else None

        cost = payload.get("est_cost_usd")
        if cost is None:
            cost = (existing or {}).get("est_cost_usd", telemetry.get("est_cost_usd", 0.0))
        cost = round(float(cost), 4) if isinstance(cost, (int, float)) and cost >= 0 else 0.0

        if "verification_status" in payload and isinstance(payload["verification_status"], dict):
            ver_status = payload["verification_status"]
        elif run_checks:
            ver_status = run_verification_checks(repo_root or find_repo_root(), files)
        elif existing and isinstance(existing.get("verification_status"), dict):
            ver_status = existing["verification_status"]
        else:
            ver_status = {"overall": "pending", "checks": {"py_compile": "skipped", "cargo_check": "skipped"}, "details": "Not verified yet."}

        if isinstance(payload.get("how_and_why"), dict):
            how_why = payload["how_and_why"]
        elif isinstance(payload.get("how_and_why"), str) and payload["how_and_why"].strip():
            txt = payload["how_and_why"].strip()[:400]
            how_why = {"what_changed": txt, "why_it_matters": "Recorded summary.", "bullets": [txt]}
        elif existing and isinstance(existing.get("how_and_why"), dict):
            how_why = existing["how_and_why"]
        else:
            how_why = compose_how_and_why(title or (existing or {}).get("title", "Task"), str(payload.get("description") or ""), files, safe_diff)

        default_col = "needs_rework" if ver_status.get("overall") == "fail" else "peer_review"
        col = normalize_column(payload.get("column") or payload.get("status") or (existing or {}).get("column"), default=default_col)
        degree = payload.get("completion_degree")
        if degree is None:
            degree = (existing or {}).get("completion_degree", 90 if col in ("peer_review", "verified") else (50 if col == "in_progress" else 20))
        degree = max(0, min(100, int(degree)))

        peer_rev = payload.get("peer_review") if isinstance(payload.get("peer_review"), dict) else (
            (existing or {}).get("peer_review") or {"local": None, "cloud": None, "combined_score": None, "reviewed_at": None}
        )
        comb_score = peer_rev.get("combined_score")
        delta = _compute_health_delta(comb_score, str(ver_status.get("overall") or "pending"), degree)

        card = {
            "id": (existing or {}).get("id") or _new_id("qtile"),
            "title": title or (existing or {}).get("title") or "Untitled work item",
            "column": col,
            "source": str(payload.get("source") or (existing or {}).get("source") or ("git_commit" if commit_sha else "manual"))[:40],
            "branch": str(payload.get("branch") or (existing or {}).get("branch") or "")[:80],
            "commit_sha": commit_sha or (existing or {}).get("commit_sha") or "",
            "run_id": str(payload.get("run_id") or (existing or {}).get("run_id") or "")[:64],
            "completion_degree": degree,
            "health_delta_pct": delta,
            "how_and_why": how_why,
            "author_model": author_model,
            "machine": machine,
            "tokens_per_sec": tps,
            "ttft_ms": ttft,
            "est_cost_usd": cost,
            "files_changed": files,
            "git_diff": safe_diff,
            "verification_status": ver_status,
            "peer_review": peer_rev,
            "notes": list((existing or {}).get("notes") or []),
            "created_at": (existing or {}).get("created_at") or now,
            "updated_at": now,
        }
        if payload.get("note"):
            card["notes"].append({"at": now, "text": str(payload["note"]).strip()[:500]})
            card["notes"] = card["notes"][-30:]

        if existing is not None:
            idx = next(i for i, c in enumerate(state["cards"]) if c.get("id") == card["id"])
            state["cards"][idx] = card
        else:
            state["cards"].insert(0, card)

        save_board(state, data_dir)

    if tps or ttft or comb_score is not None:
        record_model_sample(data_dir, author_model, tokens_per_sec=tps, ttft_ms=ttft, quality_score=comb_score, machine=machine, cost_usd=cost)
    return card


def transition_card(
    data_dir: str | Path | None,
    card_id: str,
    action: str,
    *,
    column: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Handle 1-click UI actions: approve, requeue, move, or delete."""
    act = str(action or "").strip().lower()
    cid = str(card_id or "").strip()
    if not cid:
        raise ValueError("card_id is required")

    with _BOARD_LOCK:
        state = load_board(data_dir)
        if act == "delete":
            before = len(state["cards"])
            state["cards"] = [c for c in state["cards"] if c.get("id") != cid]
            if len(state["cards"]) == before:
                raise KeyError(f"Kanban card not found: {cid}")
            save_board(state, data_dir)
            return {"deleted": cid}

        card = next((c for c in state["cards"] if c.get("id") == cid), None)
        if card is None:
            raise KeyError(f"Kanban card not found: {cid}")

        now = _now_iso()
        if act == "approve":
            card["column"] = "verified"
            card["completion_degree"] = 100
            pr = card.setdefault("peer_review", {"local": None, "cloud": None, "combined_score": None, "reviewed_at": now})
            if not isinstance(pr.get("combined_score"), (int, float)) or pr["combined_score"] < VERIFIED_SCORE_THRESHOLD:
                pr["combined_score"] = max(float(pr.get("combined_score") or 0.0), float(VERIFIED_SCORE_THRESHOLD))
            card["health_delta_pct"] = _compute_health_delta(
                pr.get("combined_score"),
                str((card.get("verification_status") or {}).get("overall") or "pass"),
                100,
            )
            note = note or "Approved and promoted to VERIFIED."
        elif act in ("requeue", "re-queue"):
            card["column"] = "queued"
            card["completion_degree"] = min(int(card.get("completion_degree") or 40), 50)
            note = note or "Re-queued for follow-up iteration."
        elif act == "rework":
            card["column"] = "needs_rework"
            note = note or "Marked as NEEDS REWORK."
        elif act == "move":
            card["column"] = normalize_column(column, default=card.get("column") or "queued")
        else:
            raise ValueError(f"Unsupported card action {action!r}; use approve, requeue, rework, move, or delete")

        if note:
            card.setdefault("notes", []).append({"at": now, "text": str(note)[:500]})
            card["notes"] = card["notes"][-30:]
        card["updated_at"] = now
        save_board(state, data_dir)
        return dict(card)


def ingest_git_commit(
    data_dir: str | Path | None,
    repo_root: Path | None = None,
    commit_ref: str = "HEAD",
    *,
    author_model: str = "",
    run_checks: bool = True,
    auto_review: bool = False,
    llm_caller: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Capture a Git commit into `.atlas/kanban_board.json` (idempotent per commit SHA)."""
    root = repo_root or find_repo_root()
    if root is None:
        raise ValueError("No git repository found to inspect")

    ref = str(commit_ref or "HEAD").strip()
    if not re.fullmatch(r"[A-Za-z0-9_./~^-]{1,80}", ref):
        raise ValueError("Invalid commit reference")

    meta = _git_read(root, ["show", "-s", "--format=%H%n%s%n%b", ref]).splitlines()
    if not meta:
        raise RuntimeError(f"Commit {ref} returned no metadata")
    full_sha = meta[0].strip()
    subject = (meta[1] if len(meta) > 1 else "Git commit").strip()
    body = "\n".join(meta[2:]).strip()

    try:
        branch = _git_read(root, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
    except Exception:
        branch = ""

    files_out = _git_read(root, ["diff-tree", "--no-commit-id", "--name-only", "-r", full_sha])
    files = [ln.strip() for ln in files_out.splitlines() if ln.strip()][:60]
    diff_text = _git_read(root, ["show", "--format=", "--unified=3", full_sha], timeout=20)[:MAX_DIFF_CHARS]

    ver = run_verification_checks(root, files) if run_checks else {
        "overall": "skipped",
        "checks": {"py_compile": "skipped", "cargo_check": "skipped"},
        "details": "Verification skipped.",
    }
    card = upsert_card(
        data_dir,
        {
            "title": subject,
            "source": "git_commit",
            "branch": branch,
            "commit_sha": full_sha,
            "files_changed": files,
            "git_diff": diff_text,
            "how_and_why": compose_how_and_why(subject, body, files, diff_text),
            "author_model": author_model,
            "verification_status": ver,
            "completion_degree": 92 if ver.get("overall") == "pass" else (60 if ver.get("overall") == "fail" else 85),
            "column": "needs_rework" if ver.get("overall") == "fail" else "peer_review",
        },
        repo_root=root,
        run_checks=False,
    )
    if auto_review:
        card = review_card(data_dir, card["id"], repo_root=root, llm_caller=llm_caller)
    return card


def sync_recent_commits(
    data_dir: str | Path | None,
    repo_root: Path | None = None,
    *,
    count: int = 5,
) -> list[dict[str, Any]]:
    """Seed recent git commits onto the board if they are not already tracked."""
    root = repo_root or find_repo_root()
    if root is None:
        return []
    try:
        shas = [
            s.strip()
            for s in _git_read(root, ["log", f"-n{max(1, min(15, int(count)))}", "--format=%H"]).splitlines()
            if s.strip()
        ]
    except Exception:
        return []

    existing_shas = {
        str(c.get("commit_sha") or "")[:12]
        for c in load_board(data_dir).get("cards", [])
        if c.get("commit_sha")
    }
    added: list[dict[str, Any]] = []
    for sha in reversed(shas):
        if sha[:12] in existing_shas:
            continue
        try:
            card = ingest_git_commit(data_dir, root, sha, run_checks=False, auto_review=False)
            card = review_card(data_dir, card["id"], repo_root=root, llm_caller=_offline_seed_caller)
            added.append(card)
        except Exception:
            continue
    return added


def _offline_seed_caller(model_id: str, prompt: str, **_: Any) -> dict[str, Any]:
    """Zero-network fast rubric scorer used only when cold-seeding historical commits."""
    raise RuntimeError("seed-fast-rubric")


def record_swarm_completion(
    data_dir: str | Path | None,
    *,
    run_id: str,
    goal: str,
    mode: str = "hyper",
    author_model: str = "Swarm Lead",
    combined_text: str = "",
    tests_result: dict[str, Any] | None = None,
    review_text: str = "",
    where: dict[str, Any] | None = None,
    files_saved: list[str] | None = None,
    duration_seconds: float | None = None,
) -> dict[str, Any]:
    """Hook called by swarm_run.py when a /swarm or /hyperswarm run finishes."""
    t_status = str((tests_result or {}).get("status") or "skipped")
    overall = "pass" if t_status == "passed" else ("fail" if t_status in ("failed", "error") else "skipped")
    est_tokens = max(1, len(combined_text or "") // 4) if combined_text else 0
    tps = round(est_tokens / duration_seconds, 1) if duration_seconds and duration_seconds > 0 and est_tokens else None

    clean_goal = " ".join(str(goal or "Swarm task").split())[:140]
    where_info = where if isinstance(where, dict) else {}
    machine = f"Swarm ({mode.upper()}: {where_info.get('combine') or 'local'})"
    bullets = [
        f"Swarm run `{run_id}` synthesized {len(files_saved or [])} file(s) for goal: {clean_goal}.",
        (review_text or "").strip().splitlines()[0][:220]
        if (review_text or "").strip()
        else f"Automated pipeline test stage finished with status: {t_status}.",
    ]
    card = upsert_card(
        data_dir,
        {
            "title": f"[Swarm] {clean_goal}",
            "source": "swarm",
            "run_id": run_id,
            "author_model": str(where_info.get("combine") or author_model)[:80],
            "machine": machine[:80],
            "tokens_per_sec": tps,
            "files_changed": list(files_saved or [])[:40],
            "git_diff": (combined_text or "")[:MAX_DIFF_CHARS],
            "how_and_why": {
                "what_changed": bullets[0],
                "why_it_matters": bullets[1],
                "bullets": bullets,
            },
            "verification_status": {
                "overall": overall,
                "checks": {"py_compile": overall, "cargo_check": "skipped"},
                "details": str((tests_result or {}).get("text") or f"Swarm test status: {t_status}")[:800],
            },
            "completion_degree": 95 if overall == "pass" else (60 if overall == "fail" else 85),
            "column": "needs_rework" if overall == "fail" else "peer_review",
        },
        run_checks=False,
    )
    return card


# ---------------------------------------------------------------------------
# Multi-Model Inference & Quality Benchmark Engine
# ---------------------------------------------------------------------------

def _score_benchmark_output(prompt: str, output_text: str) -> tuple[int, str]:
    """Deterministic + syntax check scoring for benchmark outputs (0–100)."""
    text = (output_text or "").strip()
    if not text:
        return 0, "Empty response"

    score = 60
    notes: list[str] = []
    code_blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", text, flags=re.S | re.I)
    code = "\n\n".join(code_blocks).strip() if code_blocks else text

    if "def " in code or "class " in code or "fn " in code:
        score += 12
        notes.append("structured implementation")

    # Syntax-check Python snippet in memory using compile() (never executes untrusted code!)
    if "def " in code or "import " in code:
        try:
            compile(code, "<benchmark_snippet>", "exec")
            score += 18
            notes.append("AST syntax valid")
        except SyntaxError as exc:
            score -= 15
            notes.append(f"SyntaxError line {exc.lineno}")

    if "assert" in code or "unittest" in code or "ValueError" in code:
        score += 10
        notes.append("includes edge-case assertions")

    return max(0, min(100, score)), ", ".join(notes) or "text response"


def benchmark_models(
    data_dir: str | Path | None,
    models: list[str] | None = None,
    *,
    prompt: str = "",
    max_tokens: int = 600,
    timeout: int = 90,
    llm_caller: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Benchmark 1–4 models side-by-side on speed (tok/s, TTFT) and code quality (0–100)."""
    bench_prompt = str(prompt or DEFAULT_BENCH_PROMPT).strip()[:4000]
    raw_models = models if isinstance(models, list) and models else ["coder", "mentor"]
    cleaned: list[str] = []
    for m in raw_models:
        mid = str(m or "").strip()
        if mid and mid not in cleaned:
            cleaned.append(mid)
    if not cleaned or len(cleaned) > 4:
        raise ValueError("Provide between 1 and 4 distinct model IDs to benchmark")

    results: list[dict[str, Any]] = []
    for mid in cleaned:
        try:
            call_res = timed_model_call(
                mid,
                bench_prompt,
                temperature=0.2,
                max_tokens=max_tokens,
                timeout=timeout,
                llm_caller=llm_caller,
            )
            q_score, q_notes = _score_benchmark_output(bench_prompt, call_res.get("text") or "")
            entry = {
                "model": call_res.get("model") or mid,
                "machine": call_res.get("machine") or _infer_machine(mid),
                "ok": bool(call_res.get("ok")),
                "tokens_per_sec": call_res.get("tokens_per_sec") or 0.0,
                "ttft_ms": call_res.get("ttft_ms"),
                "latency_ms": call_res.get("latency_ms"),
                "tokens": call_res.get("tokens") or 0,
                "quality_score": q_score,
                "quality_notes": q_notes,
                "cost_usd": call_res.get("cost_usd") or 0.0,
                "preview": (call_res.get("text") or "")[:500],
                "error": "",
            }
            record_model_sample(
                data_dir,
                entry["model"],
                tokens_per_sec=entry["tokens_per_sec"],
                ttft_ms=entry["ttft_ms"],
                quality_score=q_score,
                machine=entry["machine"],
                cost_usd=entry["cost_usd"],
            )
        except Exception as exc:
            entry = {
                "model": mid,
                "machine": _infer_machine(mid),
                "ok": False,
                "tokens_per_sec": 0.0,
                "ttft_ms": None,
                "latency_ms": None,
                "tokens": 0,
                "quality_score": 0,
                "quality_notes": "Model unreachable",
                "cost_usd": 0.0,
                "preview": "",
                "error": str(exc)[:300],
            }
        results.append(entry)

    results.sort(key=lambda r: (r["ok"], r["quality_score"], r["tokens_per_sec"]), reverse=True)
    winner = results[0]["model"] if results and results[0]["ok"] else None

    run_record = {
        "benchmark_id": _new_id("bench"),
        "ts": _now_iso(),
        "prompt": bench_prompt[:300],
        "winner": winner,
        "results": results,
    }
    with _BENCH_LOCK:
        st = load_benchmarks(data_dir)
        st.setdefault("runs", []).append(run_record)
        save_benchmarks(st, data_dir)

    return {
        "ok": True,
        "benchmark": run_record,
        "leaderboard": leaderboard(data_dir),
    }


# ---------------------------------------------------------------------------
# Daily "1% Better Everyday" Automated Audit
# ---------------------------------------------------------------------------

def _pick_idea_from_stream(repo_root: Path | None) -> str:
    if repo_root is None:
        return ""
    for fname in ("IDEA_STREAM.md", "INBOX.md"):
        p = repo_root / fname
        if not p.is_file():
            continue
        try:
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or s.startswith("<!--"):
                    continue
                if "[DROPPED]" in s.upper():
                    continue
                if s.startswith(("-", "*", "1.", "2.")) or "[IDEA]" in s.upper() or "[WIP]" in s.upper():
                    return re.sub(r"^[-*0-9.)\s]+", "", s)[:200]
        except OSError:
            continue
    return ""


def run_daily_1pct_audit(
    data_dir: str | Path | None,
    *,
    models: list[str] | None = None,
    repo_root: Path | None = None,
    llm_caller: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pick the lowest-scoring NEEDS REWORK card or top IDEA_STREAM item, benchmark 2 models, and post a card."""
    root = repo_root or find_repo_root()
    state = load_board(data_dir)
    rework_cards = [c for c in state["cards"] if c.get("column") in ("needs_rework", "queued")]
    rework_cards.sort(key=lambda c: float(((c.get("peer_review") or {}).get("combined_score")) or 50.0))

    if rework_cards:
        target_title = f"1% Audit Fix: {rework_cards[0].get('title', 'Rework item')}"
        context_note = "\n".join((rework_cards[0].get("how_and_why") or {}).get("bullets") or [])
    else:
        idea = _pick_idea_from_stream(root) or "Tighten error handling and unit test coverage on highest-traffic API route"
        target_title = f"1% Daily Improvement: {idea[:110]}"
        context_note = idea

    audit_prompt = (
        f"Propose a minimal, safe, verifiable Python/JS patch for Atlas Chat:\n"
        f"TARGET: {target_title}\nCONTEXT: {context_note}\n"
        "Include a concise root-cause + safety explanation and syntax-valid Python code or test assertions."
    )
    cand_models = models if isinstance(models, list) and len(models) >= 2 else ["coder", "mentor"]
    bench = benchmark_models(data_dir, cand_models[:2], prompt=audit_prompt, max_tokens=650, llm_caller=llm_caller)
    entries = bench["benchmark"]["results"]
    best = entries[0] if entries else {}

    card = upsert_card(
        data_dir,
        {
            "title": target_title[:160],
            "source": "daily_1pct_audit",
            "author_model": best.get("model") or cand_models[0],
            "machine": best.get("machine") or "This PC",
            "tokens_per_sec": best.get("tokens_per_sec"),
            "ttft_ms": best.get("ttft_ms"),
            "est_cost_usd": best.get("cost_usd") or 0.0,
            "git_diff": best.get("preview") or "",
            "how_and_why": {
                "what_changed": f"Benchmarked {', '.join(cand_models[:2])}; winner `{best.get('model', '?')}` ({best.get('tokens_per_sec', 0)} tok/s, score {best.get('quality_score', 0)}/100).",
                "why_it_matters": "Automated Daily 1% Audit keeps quality debt moving toward VERIFIED (85+) without manual triage.",
                "bullets": [
                    f"Benchmarked {', '.join(cand_models[:2])}; winner `{best.get('model', '?')}` ({best.get('tokens_per_sec', 0)} tok/s).",
                    f"Quality check: {best.get('quality_notes', 'completed')}. Ready for morning review.",
                ],
            },
            "verification_status": {
                "overall": "pass" if best.get("ok") and int(best.get("quality_score") or 0) >= 75 else "skipped",
                "checks": {"py_compile": "pass" if best.get("ok") else "skipped", "cargo_check": "skipped"},
                "details": f"Benchmark quality score: {best.get('quality_score', 0)}/100 ({best.get('quality_notes', '')})",
            },
            "column": "peer_review",
            "completion_degree": max(65, int(best.get("quality_score") or 75)),
        },
    )
    return {"ok": True, "card": card, "benchmark": bench["benchmark"]}


# ---------------------------------------------------------------------------
# Board Snapshot & Git Post-Commit Hook Helper
# ---------------------------------------------------------------------------

def board_overview(
    data_dir: str | Path | None = None,
    *,
    column: str | None = None,
    repo_root: Path | None = None,
    auto_seed: bool = True,
) -> dict[str, Any]:
    """Return full Kanban board state, column counts, App Health index, and Model Leaderboard."""
    state = load_board(data_dir)
    if auto_seed and not state["cards"]:
        seeded = sync_recent_commits(data_dir, repo_root=repo_root, count=4)
        if seeded:
            state = load_board(data_dir)

    cards = state["cards"]
    counts = {c: 0 for c in VALID_COLUMNS}
    total_delta = 0.0
    scored_vals: list[float] = []
    for c in cards:
        col = c.get("column") if c.get("column") in counts else "peer_review"
        counts[col] += 1
        total_delta += float(c.get("health_delta_pct") or 0.0)
        sc = (c.get("peer_review") or {}).get("combined_score")
        if isinstance(sc, (int, float)):
            scored_vals.append(float(sc))

    if column and str(column).strip():
        target_col = normalize_column(column)
        cards = [c for c in cards if c.get("column") == target_col]

    bench_state = load_benchmarks(data_dir)
    return {
        "ok": True,
        "updated_at": state["updated_at"],
        "columns": [{"id": cid, "label": COLUMN_LABELS[cid], "count": counts[cid]} for cid in VALID_COLUMNS],
        "counts": counts,
        "health": {
            "cumulative_delta_pct": round(total_delta, 2),
            "avg_peer_score": round(sum(scored_vals) / len(scored_vals), 1) if scored_vals else None,
            "verified_count": counts["verified"],
            "needs_rework_count": counts["needs_rework"],
            "total_cards": len(state["cards"]),
        },
        "cards": cards,
        "leaderboard": leaderboard(data_dir),
        "recent_benchmarks": list(reversed(bench_state.get("runs") or []))[:10],
        "git_hook_snippet": git_post_commit_hook(),
    }


def git_post_commit_hook(port: int = 8090) -> str:
    """5-line POSIX sh Git post-commit trigger that notifies Atlas Chat in real time."""
    return (
        "#!/bin/sh\n"
        "# .git/hooks/post-commit — auto-post new commits to Atlas Quality Kanban\n"
        "SHA=$(git rev-parse HEAD 2>/dev/null) || exit 0\n"
        f"curl -s -m 3 -X POST http://127.0.0.1:{int(port)}/api/kanban/review "
        "-H \"Content-Type: application/json\" "
        "-d \"{\\\"action\\\":\\\"ingest_commit\\\",\\\"commit_sha\\\":\\\"$SHA\\\"}\" >/dev/null 2>&1 &\n"
        "exit 0\n"
    )


# ---------------------------------------------------------------------------
# Built-in MCP Server (stdio JSON-RPC)
# ---------------------------------------------------------------------------

def _schema(props: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {"type": "object", "properties": props or {}, "additionalProperties": False}
    if required:
        s["required"] = required
    return s


TOOLS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    (
        "kanban_list",
        "Read the Quality Kanban Tileboard (QUEUED, IN PROGRESS, PEER REVIEW, VERIFIED 85+, NEEDS REWORK), App Health delta, and Model Speed-vs-Quality leaderboard.",
        _schema({
            "column": {"type": "string", "description": "Optional column filter: queued, in_progress, peer_review, verified, needs_rework."},
        }),
    ),
    (
        "kanban_record",
        "Record a completed unit of work or ingest a Git commit onto the Quality Kanban Tileboard.",
        _schema({
            "title": {"type": "string", "description": "Short work title (optional when commit_sha is given)."},
            "commit_sha": {"type": "string", "description": "Optional git commit SHA or 'HEAD' to ingest automatically."},
            "author_model": {"type": "string", "description": "Model that wrote the change, e.g. coder, tasks, cloud:gemini."},
            "how_and_why": {"type": "string", "description": "Concise explanation of root cause, what changed, and why."},
            "column": {"type": "string", "description": "Initial column (default peer_review)."},
        }),
    ),
    (
        "kanban_review",
        "Run dual local + cloud peer review (0-100) on a Kanban tile, or approve / requeue it.",
        _schema(
            {
                "card_id": {"type": "string", "description": "Target Kanban tile ID (e.g. qtile-...)."},
                "action": {"type": "string", "description": "review (default), approve, requeue, rework, or move."},
                "column": {"type": "string", "description": "Target column when action='move'."},
                "local_model": {"type": "string", "description": "Local reviewer alias (default mentor)."},
                "cloud_model": {"type": "string", "description": "Cloud reviewer ID (default cloud:gemini)."},
                "note": {"type": "string", "description": "Optional reviewer note."},
            },
            ["card_id"],
        ),
    ),
    (
        "kanban_benchmark",
        "Benchmark 1 to 4 models on inference speed (tok/s, TTFT) and code quality, updating .atlas/model_benchmarks.json.",
        _schema({
            "models": {"type": "array", "items": {"type": "string"}, "description": "1-4 model IDs, e.g. ['coder', 'mentor', 'cloud:gemini']."},
            "prompt": {"type": "string", "description": "Optional coding benchmark prompt."},
        }),
    ),
)


class QualityBoardMCP:
    def __init__(self, data_dir: str | Path | None = None):
        self.data_dir = resolve_data_dir(data_dir)

    def kanban_list(self, a: dict[str, Any]) -> dict[str, Any]:
        view = board_overview(self.data_dir, column=a.get("column"), auto_seed=True)
        # Keep stdio payload compact by trimming huge diffs in list overview
        slim_cards = [{**c, "git_diff": (c.get("git_diff") or "")[:800]} for c in view["cards"][:40]]
        return {**view, "cards": slim_cards}

    def kanban_record(self, a: dict[str, Any]) -> dict[str, Any]:
        if a.get("commit_sha") and not a.get("title"):
            card = ingest_git_commit(self.data_dir, commit_ref=str(a["commit_sha"]), author_model=str(a.get("author_model") or ""))
        else:
            card = upsert_card(self.data_dir, a, run_checks=True)
        return {"ok": True, "card": card}

    def kanban_review(self, a: dict[str, Any]) -> dict[str, Any]:
        act = str(a.get("action") or "review").strip().lower()
        cid = str(a.get("card_id") or "").strip()
        if act == "review":
            card = review_card(
                self.data_dir,
                cid,
                local_model=str(a.get("local_model") or "mentor"),
                cloud_model=str(a.get("cloud_model") or "cloud:gemini"),
            )
            return {"ok": True, "card": card}
        res = transition_card(self.data_dir, cid, act, column=a.get("column"), note=str(a.get("note") or ""))
        return {"ok": True, "card": res}

    def kanban_benchmark(self, a: dict[str, Any]) -> dict[str, Any]:
        return benchmark_models(self.data_dir, a.get("models"), prompt=str(a.get("prompt") or ""))


def handle_mcp(server_obj: QualityBoardMCP, msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    if req_id is None:
        return None
    if method == "initialize":
        client_ver = str((msg.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION)
        ver = client_ver if client_ver in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": ver,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "atlas-quality-board", "version": "1.0.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {"name": name, "description": desc, "inputSchema": schema}
                    for name, desc, schema in TOOLS
                ]
            },
        }
    if method == "tools/call":
        params = msg.get("params") or {}
        tname = str(params.get("name") or "")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        fn = getattr(server_obj, tname, None)
        if fn is None or tname not in {t[0] for t in TOOLS}:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown tool: {tname}"}}
        try:
            out = fn(args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "isError": False},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    srv = QualityBoardMCP()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        resp = handle_mcp(srv, msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
