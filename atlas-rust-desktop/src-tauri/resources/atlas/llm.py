"""Small OpenAI-compatible client for Atlas Chat's local llama-swap.

No Atlas Online dependency. Requests go to the local upstream configured in
Atlas Chat's own settings.json. Supports agent JSON-schema actions.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from urllib.parse import urlparse
from typing import Any

import config
import compute_peers
import output_guard

DEFAULT_MAX_TOKENS = int(config.SETTINGS.get("llm_max_tokens", 2048))
DEFAULT_TEMPERATURE = float(config.SETTINGS.get("llm_temperature", 0.7))

# A system-wide proxy (set outside Atlas, e.g. for a VPN/SOCKS tool) must not see this traffic: it is local/LAN
# only, and Windows does not exempt 127.0.0.1 from a proxy on its own. Without this, turning on such a proxy can
# make every local model call fail with "connection refused" (the proxy, not llama-swap, answers for the port).
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _urlopen(req, timeout=None):
    """The one place this file opens a connection, so a test can fake it without a real proxy or network."""
    return _OPENER.open(req, timeout=timeout)


def _base_url() -> str:
    host = config.SETTINGS.get("upstream_host", "127.0.0.1")
    port = int(config.SETTINGS.get("upstream_port", 8080))
    return f"http://{host}:{port}"

def _request(path: str, payload: dict[str, Any] | None = None, timeout: int | None = None, local_only: bool = False):
    base = _base_url()
    peer_host, peer_port, peer = (None, None, None) if local_only else compute_peers.route((payload or {}).get("model"))
    if peer_host:
        base = f"http://{peer_host}:{peer_port}"
    url = base.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=data,
        headers=compute_peers.headers_for(urlparse(url).hostname, urlparse(url).port, {"Content-Type": "application/json", "Accept": "application/json"}),
        method="POST" if payload is not None else "GET",
    )
    try:
        with _urlopen(req, timeout=timeout or int(config.SETTINGS.get("llm_timeout", 600))) as response:
            raw = response.read()
            if peer_host:
                compute_peers.mark_peer_ok(peer_host, peer_port)
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if peer_host:
            compute_peers.mark_peer_failed(peer_host, peer_port)
            if peer and peer.get("share"):
                return _request(path, payload, timeout=timeout, local_only=True)
        detail = exc.read().decode("utf-8", "replace")[:2000]
        _restart_after_memory_error(base, detail)
        raise RuntimeError(f"Local model endpoint returned HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if peer_host:
            compute_peers.mark_peer_failed(peer_host, peer_port)
            if peer and peer.get("share"):
                return _request(path, payload, timeout=timeout, local_only=True)
        raise RuntimeError(
            f"Cannot reach llama-swap at {base}: {exc}. "
            "Check that llama-swap is running and Atlas Chat settings.json has the correct upstream_port."
        ) from exc

def _restart_after_memory_error(base_url: str, error: str) -> None:
    """The graphics card ran out of memory: restart the model, so the next call gets a working one."""
    import mcp_chat
    if mcp_chat.gpu_out_of_memory(error):
        server = urlparse(base_url)
        mcp_chat.recover_model_server(server.hostname, server.port, error)


def _stream(path: str, payload: dict[str, Any], on_text, timeout: int | None = None, local_only: bool = False) -> str:
    """Like _request, but with "stream": true. Calls on_text("text"|"think", piece) for each piece the model writes,
    so the swarm UI can show the answer live. Returns the whole answer text."""
    base = _base_url()
    peer_host, peer_port, peer = (None, None, None) if local_only else compute_peers.route(payload.get("model"))
    if peer_host:
        base = f"http://{peer_host}:{peer_port}"
    url = base.rstrip("/") + path
    req = urllib.request.Request(
        url, data=json.dumps({**payload, "stream": True}).encode("utf-8"),
        headers=compute_peers.headers_for(urlparse(url).hostname, urlparse(url).port, {"Content-Type": "application/json", "Accept": "text/event-stream"}),
        method="POST",
    )
    parts: list[str] = []
    guard = output_guard.Guard(payload.get("messages"))
    try:
        with _urlopen(req, timeout=timeout or int(config.SETTINGS.get("llm_timeout", 600))) as response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                error = output_guard.stream_error(line.encode("utf-8"))
                if error:  # without this, a reply cut by the model server counted as complete
                    _restart_after_memory_error(base, error)
                    raise RuntimeError(f"Local model endpoint stream error: {error[:2000]}")
                try:
                    delta = (json.loads(data).get("choices") or [{}])[0].get("delta") or {}
                except (ValueError, AttributeError):
                    continue
                think = delta.get("reasoning_content") or delta.get("reasoning")
                text = delta.get("content")
                if think:
                    _safe_cb(on_text, "think", str(think))
                if text:
                    parts.append(str(text))
                    _safe_cb(on_text, "text", str(text))
                if output_guard.feed_delta(guard, delta):
                    # Leaving the "with" block closes the connection, so llama-server stops generating.
                    _safe_cb(on_text, "text", "\n\n" + output_guard.NOTICES[guard.reason])
                    if peer_host:
                        compute_peers.mark_peer_ok(peer_host, peer_port)
                    return guard.cleaned()
        if peer_host:
            compute_peers.mark_peer_ok(peer_host, peer_port)
    except urllib.error.HTTPError as exc:
        if peer_host:
            compute_peers.mark_peer_failed(peer_host, peer_port)
            if peer and peer.get("share") and not parts:
                return _stream(path, payload, on_text, timeout=timeout, local_only=True)
        detail = exc.read().decode("utf-8", "replace")[:2000]
        _restart_after_memory_error(base, detail)
        raise RuntimeError(f"Local model endpoint returned HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if peer_host:
            compute_peers.mark_peer_failed(peer_host, peer_port)
            if peer and peer.get("share") and not parts:
                return _stream(path, payload, on_text, timeout=timeout, local_only=True)
        raise RuntimeError(
            f"Cannot reach llama-swap at {base}: {exc}. "
            "Check that llama-swap is running and Atlas Chat settings.json has the correct upstream_port."
        ) from exc
    return "".join(parts)


def _safe_cb(cb, kind, piece):
    try:
        cb(kind, piece)
    except Exception:  # a display hook must never break the model call
        pass


def model_ready() -> bool:
    """True only when the configured local model gateway answers /v1/models."""
    try:
        result = _request("/v1/models", timeout=3)
        return isinstance(result, dict) and isinstance(result.get("data"), list)
    except Exception:
        return False

def list_models() -> list[dict[str, Any]]:
    result = _request("/v1/models", timeout=5)
    return result.get("data", []) if isinstance(result, dict) else []

def _call_cloud_target(target: str, prompt: str, temperature: float, max_tokens: int, timeout: int | None, on_text=None) -> str:
    import cloud_llm
    if cloud_llm.is_cloud_model(target):
        comp, _machine = cloud_llm.chat_completion(
            {"model": target, "messages": [{"role": "user", "content": str(prompt)}],
             "temperature": float(temperature), "max_tokens": int(max_tokens)},
            timeout=timeout or 120,
        )
        text = str(comp["choices"][0]["message"]["content"])
    else:
        prov = target.split(":", 1)[1] if ":" in target else target
        text = cloud_llm.call(prov or "auto", str(prompt), temperature=float(temperature),
                              max_tokens=int(max_tokens), timeout=timeout or 120)
    if on_text is not None and text:
        _safe_cb(on_text, "text", text)
    return text


# Local fallback when a cloud model fails. tasks first: the 20B model fits the GPU and answers fast;
# coder (35B) spills into RAM. server._cascade_cloud_chat also moves an already-loaded model to the front.
LOCAL_CASCADE_MODELS = ("tasks", "coder", "mentor")  # "tasks" is the A100 behind llama-swap


def _fallback_targets(chosen: str, fallback_models: list[str] | tuple[str, ...] | None) -> list[str]:
    raw = fallback_models if fallback_models is not None else config.SETTINGS.get("llm_fallback_models")
    if raw is None:
        if chosen.startswith("cloud:"):
            raw = ("cloud:auto", *LOCAL_CASCADE_MODELS)  # cloud:auto = any other live cloud key
        elif chosen == "tasks":
            raw = LOCAL_CASCADE_MODELS
    chain = [chosen]
    if isinstance(raw, (list, tuple)):
        for item in raw:
            m = str(item or "").strip()
            if m and m not in chain:
                chain.append(m)
    return chain


def call_llm(
    prompt: str,
    temperature: float = DEFAULT_TEMPERATURE,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    json_schema: dict[str, Any] | None = None,
    model: str | None = None,
    timeout: int | None = None,
    local_only: bool = False,
    think: bool | None = None,
    on_text=None,
    fallback_models: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Send a prompt and return assistant message content as text.

    Supports multi-tier failover via `fallback_models` or `settings.json` `"llm_fallback_models"`
    (for example `["cloud:auto", "tasks", "laptop-coder", "coder", "mentor"]`). Without either, a `cloud:*`
    model falls back to the other cloud keys, then "tasks", "coder", "mentor"; "tasks" to "coder", "mentor".
    Tiers are asked one after another from here, so no fallback ever calls llama-swap from inside llama-swap.
    If every tier fails, the first error is raised. Once answer text reached `on_text`, there is no fallback.
    """
    if think is None:
        think = bool(config.SETTINGS.get("llm_think", False))
    chosen_model = model or str(config.SETTINGS.get("llm_model", "coder"))
    targets = _fallback_targets(chosen_model, fallback_models)
    if local_only or json_schema:  # these may not use the cloud, and llama-swap does not know cloud:* names
        targets = [t for t in targets if not t.startswith("cloud:")]
        if not targets:
            raise RuntimeError(f"{chosen_model} is a cloud model, and this request must use a local model.")
    first_exc: Exception | None = None
    shown_text = False

    def _forward(kind, piece):
        nonlocal shown_text
        shown_text = shown_text or kind == "text"
        on_text(kind, piece)

    for target in targets:
        try:
            if target.startswith("cloud:"):
                return _call_cloud_target(target, prompt, temperature, max_tokens, timeout, on_text=on_text)

            payload: dict[str, Any] = {
                "model": target,
                "messages": [{"role": "user", "content": str(prompt)}],
                "temperature": float(temperature),
                "max_tokens": int(max_tokens),
                "stream": False,
            }
            if not think:
                payload["chat_template_kwargs"] = {"enable_thinking": False}
            output_guard.cap_thinking(payload)
            if json_schema:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "atlas_agent_action", "strict": True, "schema": json_schema},
                }

            if on_text is not None and not json_schema:
                return _stream("/v1/chat/completions", payload, _forward, timeout=timeout, local_only=local_only)
            result = _request("/v1/chat/completions", payload, timeout=timeout, local_only=local_only)
            try:
                content = result["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                raise RuntimeError(f"Unexpected chat-completions response: {json.dumps(result)[:2000]}") from exc

            if isinstance(content, str):
                return content if json_schema else output_guard.trim_reply(content)
            if isinstance(content, list):
                return "".join(
                    str(part.get("text", "")) for part in content if isinstance(part, dict)
                )
            return str(content)
        except Exception as exc:
            first_exc = first_exc or exc
            if shown_text:  # a second model would append a second answer to the half already on screen
                break
    assert first_exc is not None
    raise first_exc
