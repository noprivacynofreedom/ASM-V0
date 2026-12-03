"""4-Tier Health-Checked Circuit Breaker & VRAM-Safe Local Fallback Router.

Ensures Atlas Chat and its agents stay fast, accurate, and 100% operational even when:
  - Cloud API credits hit $0.00 (HTTP 402) or rate-limit (HTTP 429)
  - Runpod GPU pod is stopped or out of balance
  - Internet connectivity drops completely

Failover Chain (only routes to endpoints confirmed replying):
  Tier 1: Requested cloud provider (`cloud_llm.chat_completion`)
  Tier 2: Alternate confirmed-live cloud key (`cloud_llm.call_dynamic(..., expand_all=True)`)
  Tier 3: Already-loaded local model in `llama-swap` VRAM (`/running` -> 0s swap delay)
  Tier 4: Confirmed-configured local `llama-swap` chain (`coder` -> `mentor` -> `assist` -> `tasks`)
          with automatic 16K VRAM context clamping so RX 9070 XT never spills to system RAM.
"""
from __future__ import annotations

import http.client
import json
import threading
import time

import cloud_llm
import compute_peers

# Best local coder first. Cloud aliases served by llama-swap (runpod) are never "local".
LOCAL_PRIORITY = ("coder", "mentor", "assist", "tasks")
DEFAULT_LOCAL_MAX_CHARS = 36_000   # ~10k tokens, safely inside -c 16384 with room for reply
DEFAULT_LOCAL_MAX_TOKENS = 2048
PROBE_TTL_SECONDS = 10.0
LOCAL_TRIP_SECONDS = 20.0

_LOCK = threading.RLock()
_LOCAL_CACHE = {
    "checked_at": 0.0,
    "reachable": False,
    "running": [],
    "configured": [],
    "tripped_models": {},  # model -> monotonic_until
}


def reset_state() -> None:
    with _LOCK:
        _LOCAL_CACHE.update(checked_at=0.0, reachable=False, running=[], configured=[], tripped_models={})


def trip_local_model(model: str, cooldown: float = LOCAL_TRIP_SECONDS) -> None:
    with _LOCK:
        _LOCAL_CACHE["tripped_models"][str(model)] = time.monotonic() + cooldown


def _is_local_tripped(model: str) -> bool:
    with _LOCK:
        until = float(_LOCAL_CACHE["tripped_models"].get(str(model)) or 0.0)
        return until > time.monotonic()


def _http_get_json(host: str, port: int, path: str, timeout: float = 1.2) -> dict | None:
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        conn.request("GET", path, headers=compute_peers.headers_for(host, port, {"Accept": "application/json"}))
        resp = conn.getresponse()
        raw = resp.read()
        if 200 <= resp.status < 300:
            data = json.loads(raw.decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
        return None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()


def probe_local_tiers(host: str, port: int, force: bool = False, timeout: float = 1.2) -> dict:
    """Confirm whether local `llama-swap` is replying and which models are warm in VRAM."""
    now = time.monotonic()
    with _LOCK:
        if not force and _LOCAL_CACHE["checked_at"] and (now - _LOCAL_CACHE["checked_at"]) < PROBE_TTL_SECONDS:
            return {
                "reachable": _LOCAL_CACHE["reachable"],
                "running": list(_LOCAL_CACHE["running"]),
                "configured": list(_LOCAL_CACHE["configured"]),
            }

    models_doc = _http_get_json(host, port, "/v1/models", timeout=timeout)
    running_doc = _http_get_json(host, port, "/running", timeout=timeout) if models_doc is not None else None

    reachable = models_doc is not None
    configured: list[str] = []
    if isinstance(models_doc, dict) and isinstance(models_doc.get("data"), list):
        for item in models_doc["data"]:
            if isinstance(item, dict) and item.get("id"):
                configured.append(str(item["id"]))

    running: list[str] = []
    if isinstance(running_doc, dict) and isinstance(running_doc.get("running"), list):
        for row in running_doc["running"]:
            if isinstance(row, dict) and str(row.get("state", "ready")).lower() in ("ready", ""):
                if row.get("model"):
                    running.append(str(row["model"]))

    with _LOCK:
        _LOCAL_CACHE.update(
            checked_at=now,
            reachable=reachable,
            running=running,
            configured=configured,
        )
    return {"reachable": reachable, "running": running, "configured": configured}


def ordered_local_candidates(host: str, port: int, force_probe: bool = False) -> list[str]:
    """Return confirmed-available local models, prioritizing warm VRAM models first."""
    info = probe_local_tiers(host, port, force=force_probe)
    if not info["reachable"]:
        return []

    configured_set = set(info["configured"])
    candidates: list[str] = []
    is_cloud = cloud_llm.is_swap_cloud_alias

    # Tier 3: Warm models already loaded in VRAM (0s model-swap overhead), ordered by coding quality
    warm_sorted = sorted(
        info["running"],
        key=lambda m: LOCAL_PRIORITY.index(m) if m in LOCAL_PRIORITY else 99,
    )
    for m in warm_sorted:
        if not is_cloud(m) and not _is_local_tripped(m) and m not in candidates:
            candidates.append(m)

    # Tier 4: Configured local priority chain (`coder` -> `mentor` -> `assist` -> `tasks`)
    for m in LOCAL_PRIORITY:
        if (not configured_set or m in configured_set) and not _is_local_tripped(m) and m not in candidates:
            candidates.append(m)

    # Any other configured local model
    for m in info["configured"]:
        if not is_cloud(m) and not _is_local_tripped(m) and m not in candidates:
            candidates.append(m)
    return candidates


def clamp_for_local_vram(
    request: dict,
    target_model: str,
    max_input_chars: int = DEFAULT_LOCAL_MAX_CHARS,
    max_tokens: int = DEFAULT_LOCAL_MAX_TOKENS,
) -> dict:
    """Clamp oversized cloud/A100 prompts so 16 GB local VRAM (-c 16384) stays fast without RAM spill."""
    out = dict(request or {})
    out["model"] = target_model
    out["stream"] = False
    req_max = int(out.get("max_tokens") or max_tokens)
    out["max_tokens"] = max(128, min(req_max, max_tokens))

    msgs = out.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return out

    def _msg_text(m: dict) -> str:
        c = m.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return "\n".join(str(p.get("text", "")) for p in c if isinstance(p, dict) and p.get("type") == "text")
        return ""

    sys_msgs = [dict(m) for m in msgs if isinstance(m, dict) and m.get("role") == "system"]
    conv_msgs = [dict(m) for m in msgs if isinstance(m, dict) and m.get("role") != "system"]

    # Trim oversized system prompt if needed (cap at 45% of local budget)
    sys_budget = int(max_input_chars * 0.45)
    used = 0
    for sm in sys_msgs:
        txt = _msg_text(sm)
        if len(txt) > sys_budget:
            sm["content"] = txt[:sys_budget] + "\n...[system context trimmed for local 16K VRAM]..."
        used += len(_msg_text(sm))

    remaining = max(4000, max_input_chars - used)
    kept_rev: list[dict] = []
    conv_used = 0
    dropped = 0
    for m in reversed(conv_msgs):
        txt = _msg_text(m)
        if len(txt) > remaining and not kept_rev:
            # Always keep the latest user turn, truncated from the front if huge
            m_copy = dict(m)
            m_copy["content"] = "...[truncated]...\n" + txt[-(remaining - 40):]
            kept_rev.append(m_copy)
            conv_used += len(_msg_text(m_copy))
            continue
        if conv_used + len(txt) > remaining:
            dropped += 1
            continue
        kept_rev.append(m)
        conv_used += len(txt)

    kept = list(reversed(kept_rev))
    if dropped > 0 and sys_msgs:
        sys_msgs[0]["content"] = (
            _msg_text(sys_msgs[0])
            + f"\n\n[Note: {dropped} older turn(s) omitted to fit local 16K VRAM context cleanly.]"
        )
    out["messages"] = sys_msgs + kept
    return out


def _call_local_completion(host: str, port: int, request: dict, timeout: float = 240.0) -> dict:
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        body = json.dumps(request, ensure_ascii=False).encode("utf-8")
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=body,
            headers=compute_peers.headers_for(host, port, {"Content-Type": "application/json", "Accept": "application/json"}),
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if not 200 <= resp.status < 300:
            raise RuntimeError(f"local llama-swap HTTP {resp.status}: {raw[:400]}")
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("choices"):
            raise RuntimeError("local llama-swap returned empty choices")
        return data
    finally:
        conn.close()


def complete_with_failover(
    request: dict,
    local_host: str,
    local_port: int,
    allow_local_fallback: bool = True,
    timeout: float = 120.0,
) -> tuple[dict, str]:
    """Execute `request` across Tier 1 -> Tier 2 (live cloud) -> Tier 3/4 (confirmed local GPU)."""
    primary_exc: Exception | None = None
    model_id = str((request or {}).get("model") or "")
    entry = cloud_llm._CLOUD_BY_ID.get(model_id)

    # Tier 1: Requested Cloud Model
    try:
        return cloud_llm.chat_completion(request, timeout=timeout)
    except Exception as exc:
        primary_exc = exc

    # Tier 2: Alternate Confirmed-Live Cloud Key (skip only if cloud is globally disabled)
    if entry and entry.get("provider") != "auto" and cloud_llm.enabled():
        alt = cloud_llm.live_providers(exclude=[entry["provider"]], include_cooldown=False)
        if alt:
            try:
                auto_req = {**request, "model": "cloud:auto"}
                comp, mach = cloud_llm.chat_completion(auto_req, timeout=min(timeout, 75))
                return comp, f"{mach} [Failover]"
            except Exception:
                pass

    # Tier 3 & 4: Confirmed-Replying Local `llama-swap` GPU Models (`coder` -> `mentor` -> `assist` -> `tasks`)
    if allow_local_fallback:
        candidates = ordered_local_candidates(local_host, local_port)
        for local_model in candidates:
            clamped = clamp_for_local_vram(request, local_model)
            try:
                comp = _call_local_completion(local_host, local_port, clamped)
                return comp, f"Local Failover ({local_model})"
            except Exception:
                trip_local_model(local_model)
                continue

    assert primary_exc is not None
    raise primary_exc


def router_status(local_host: str, local_port: int) -> dict:
    """Live health matrix across all 4 tiers for `/api/failover/status`."""
    local_info = probe_local_tiers(local_host, local_port)
    cloud_live = cloud_llm.live_providers(include_cooldown=False)
    local_order = ordered_local_candidates(local_host, local_port)
    return {
        "ok": True,
        "cloud_enabled": cloud_llm.enabled(),
        "tier1_2_live_cloud_providers": cloud_live,
        "tier3_warm_vram_models": local_info["running"],
        "tier4_local_fallback_chain": local_order,
        "local_swap_reachable": local_info["reachable"],
        "active_best_route": (
            f"cloud:{cloud_live[0]}" if cloud_live else (f"local:{local_order[0]}" if local_order else "offline")
        ),
    }
