"""Optional cloud models for /swarm and chat: Gemini, Vertex AI, OpenRouter, Groq, Cerebras, Mistral, GitHub, etc.

No extra packages: plain urllib, so it works in the bundled Python.
Keys come from the local Cloud Keys settings panel (DATA_DIR/.atlas/cloud_keys.json) or environment variables:
  GEMINI_API_KEY, VERTEX_API_KEY (or GOOGLE_CLOUD_API_KEY), OPENROUTER_API_KEY, GROQ_API_KEY, etc.
Set ATLAS_CLOUD_SWARM=0 to turn cloud off.
Gemini & Vertex: ATLAS_GEMINI_MODEL / ATLAS_VERTEX_MODEL take one model name or a comma list, tried in order.
Dynamic switching: tracks live health/latency per provider and routes to whichever configured key is live.
ATLAS_CLOUD_PROXY=http://host:port sends only the cloud calls through a proxy.
ATLAS_CLOUD_PROXY_REQUIRED=1 blocks every cloud call that would not go through that proxy (tunnel kill-switch).
"""
from __future__ import annotations
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# Google retires Gemini models without much warning (gemini-2.5-flash answers 404 for new users), so keep a list.
GEMINI_MODEL = os.environ.get("ATLAS_GEMINI_MODEL", "gemini-3.8-flash,gemini-3.7-flash,gemini-flash-latest")
VERTEX_MODEL = os.environ.get("ATLAS_VERTEX_MODEL", "gemini-3.8-flash,gemini-3.7-flash,gemini-2.5-flash")
RETRY_CODES = (429, 500, 502, 503, 504)  # busy or broken for a moment: try the same model again
RETRY_WAITS = (2, 5)  # seconds to wait before the 2nd and the 3rd try
GEMINI_ATTEMPT_SECONDS = 45  # one try gets this long. A stalled connection is dropped and tried again.
GEMINI_BUDGET_SECONDS = 100  # all tries together; after this the swarm uses the next live key or local model
DEEPSEEK_MODEL = os.environ.get("ATLAS_DEEPSEEK_MODEL", "deepseek/deepseek-chat")
_GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_VERTEX_URL = "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent"
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
_CEREBRAS_URL = "https://api.cerebras.ai/v1/chat/completions"
_MISTRAL_URL = "https://api.mistral.ai/v1/chat/completions"
_GITHUB_URL = "https://models.inference.ai.azure.com/chat/completions"
_GROK_URL = "https://api.x.ai/v1/chat/completions"
_OPENAI_URL = "https://api.openai.com/v1/chat/completions"
_ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

PROVIDERS = {
    "gemini": ("Gemini", "GEMINI_API_KEY"),
    "vertex": ("Vertex AI", "VERTEX_API_KEY"),
    "deepseek": ("DeepSeek", "OPENROUTER_API_KEY"),
    "groq": ("Groq", "GROQ_API_KEY"),
    "cerebras": ("Cerebras", "CEREBRAS_API_KEY"),
    "openrouter": ("OpenRouter Free", "OPENROUTER_API_KEY"),
    "mistral": ("Mistral", "MISTRAL_API_KEY"),
    "github": ("GitHub Models", "GITHUB_TOKEN"),
    "grok": ("xAI Grok", "XAI_API_KEY"),
    "openai": ("OpenAI", "OPENAI_API_KEY"),
    "anthropic": ("Anthropic", "ANTHROPIC_API_KEY"),
    "abliterated": ("Abliterated Cloud", "OPENROUTER_API_KEY"),
}

# Settings-panel editable provider registry (order shown in UI).
PROVIDER_SPECS = (
    {"id": "vertex", "label": "Vertex AI (Agent Platform Express)", "short": "Vertex AI", "family": "google",
     "env": ("VERTEX_API_KEY", "GOOGLE_CLOUD_API_KEY"), "model_env": "ATLAS_VERTEX_MODEL",
     "default_model": "gemini-3.8-flash,gemini-3.7-flash,gemini-2.5-flash",
     "url_env": "ATLAS_VERTEX_URL", "default_url": _VERTEX_URL, "free": True, "protocol": "google"},
    {"id": "gemini", "label": "Gemini (Google AI Studio)", "short": "Gemini", "family": "google",
     "env": ("GEMINI_API_KEY",), "model_env": "ATLAS_GEMINI_MODEL",
     "default_model": "gemini-3.8-flash,gemini-3.7-flash,gemini-flash-latest",
     "url_env": "ATLAS_GEMINI_URL", "default_url": _GEMINI_URL, "free": True, "protocol": "google"},
    {"id": "openrouter", "label": "OpenRouter (Free / DeepSeek)", "short": "OpenRouter", "family": "openrouter",
     "env": ("OPENROUTER_API_KEY",), "model_env": "ATLAS_OPENROUTER_FREE_MODEL",
     "default_model": "openrouter/free",
     "url_env": "ATLAS_OPENROUTER_URL", "default_url": _OPENROUTER_URL, "free": True, "protocol": "openai"},
    {"id": "groq", "label": "Groq (Llama 3.3 70B)", "short": "Groq", "family": "groq",
     "env": ("GROQ_API_KEY",), "model_env": "ATLAS_GROQ_MODEL",
     "default_model": "llama-3.3-70b-versatile",
     "url_env": "ATLAS_GROQ_URL", "default_url": _GROQ_URL, "free": True, "protocol": "openai"},
    {"id": "cerebras", "label": "Cerebras (Llama 3.3 70B)", "short": "Cerebras", "family": "cerebras",
     "env": ("CEREBRAS_API_KEY",), "model_env": "ATLAS_CEREBRAS_MODEL",
     "default_model": "llama-3.3-70b",
     "url_env": "ATLAS_CEREBRAS_URL", "default_url": _CEREBRAS_URL, "free": True, "protocol": "openai"},
    {"id": "mistral", "label": "Mistral", "short": "Mistral", "family": "mistral",
     "env": ("MISTRAL_API_KEY",), "model_env": "ATLAS_MISTRAL_MODEL",
     "default_model": "mistral-small-latest",
     "url_env": "ATLAS_MISTRAL_URL", "default_url": _MISTRAL_URL, "free": True, "protocol": "openai"},
    {"id": "github", "label": "GitHub Models", "short": "GitHub Models", "family": "github",
     "env": ("GITHUB_TOKEN", "GH_MODELS_KEY"), "model_env": "ATLAS_GITHUB_MODEL",
     "default_model": "gpt-4o-mini",
     "url_env": "ATLAS_GITHUB_URL", "default_url": _GITHUB_URL, "free": True, "protocol": "openai"},
    {"id": "openai", "label": "OpenAI (or OpenAI-Compatible)", "short": "OpenAI", "family": "openai",
     "env": ("OPENAI_API_KEY",), "model_env": "ATLAS_OPENAI_MODEL",
     "default_model": "gpt-4.1-mini",
     "url_env": "ATLAS_OPENAI_URL", "default_url": _OPENAI_URL, "free": False, "protocol": "openai"},
    {"id": "anthropic", "label": "Anthropic Claude", "short": "Anthropic", "family": "anthropic",
     "env": ("ANTHROPIC_API_KEY",), "model_env": "ATLAS_ANTHROPIC_MODEL",
     "default_model": "claude-sonnet-5-5",
     "url_env": "ATLAS_ANTHROPIC_URL", "default_url": _ANTHROPIC_URL, "free": False, "protocol": "anthropic"},
    {"id": "grok", "label": "xAI Grok", "short": "xAI Grok", "family": "grok",
     "env": ("XAI_API_KEY", "GROK_API_KEY"), "model_env": "ATLAS_GROK_MODEL",
     "default_model": "grok-3-mini",
     "url_env": "ATLAS_GROK_URL", "default_url": _GROK_URL, "free": False, "protocol": "openai"},
)
_SPEC_BY_ID = {s["id"]: s for s in PROVIDER_SPECS}
# Aliases that share a backing key with another spec (deepseek & abliterated use openrouter's key).
_KEY_ALIAS = {"deepseek": "openrouter", "abliterated": "openrouter"}

# llama-swap aliases that are served through :8080 like local models but send the text to a
# cloud machine (the Runpod bridge). They are NOT in CLOUD_MODELS (they do not go through this
# module), but the UI must label them as cloud and local fallback chains must skip them.
# ATLAS_SWAP_CLOUD_ALIASES="runpod,other" overrides the list.
def swap_cloud_aliases():
    raw = os.environ.get("ATLAS_SWAP_CLOUD_ALIASES", "runpod")
    return tuple(a.strip() for a in str(raw).split(",") if a.strip())


def is_swap_cloud_alias(model_id):
    return isinstance(model_id, str) and model_id.strip() in swap_cloud_aliases()


# Cloud model picker entries.
CLOUD_MODELS = (
    {"id": "cloud:auto", "provider": "auto", "label": "☁ Auto (Best Live Cloud Key)",
     "env": ("VERTEX_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "GROQ_API_KEY"),
     "model_env": "", "default_model": "auto-live",
     "url_env": "", "default_url": "", "free": True, "context_window": 131072},
    {"id": "cloud:vertex", "provider": "vertex", "label": "☁ Vertex AI Gemini (Agent Platform)",
     "env": ("VERTEX_API_KEY", "GOOGLE_CLOUD_API_KEY"), "model_env": "ATLAS_VERTEX_MODEL", "default_model": "gemini-3.8-flash",
     "url_env": "ATLAS_VERTEX_URL", "default_url": _VERTEX_URL, "free": True, "context_window": 131072},
    {"id": "cloud:gemini", "provider": "gemini", "label": "☁ Gemini Flash (Google AI Studio)",
     "env": ("GEMINI_API_KEY",), "model_env": "ATLAS_GEMINI_MODEL", "default_model": "gemini-3.8-flash",
     "url_env": "ATLAS_GEMINI_URL", "default_url": _GEMINI_URL, "free": True, "context_window": 131072},
    {"id": "cloud:openrouter-free", "provider": "openrouter", "label": "☁ OpenRouter Auto (Free Router)",
     "env": ("OPENROUTER_API_KEY",), "model_env": "ATLAS_OPENROUTER_FREE_MODEL", "default_model": "openrouter/free",
     "url_env": "ATLAS_OPENROUTER_URL", "default_url": _OPENROUTER_URL, "free": True, "context_window": 65536},
    {"id": "cloud:qwen-coder-free", "provider": "openrouter", "label": "☁ Qwen3 Coder (OpenRouter Free)",
     "env": ("OPENROUTER_API_KEY",), "model_env": "ATLAS_QWEN_FREE_MODEL", "default_model": "qwen/qwen3-coder:free",
     "url_env": "ATLAS_OPENROUTER_URL", "default_url": _OPENROUTER_URL, "free": True, "context_window": 65536},
    {"id": "cloud:groq", "provider": "groq", "label": "☁ Groq Llama 3.3 70B (Free Tier)",
     "env": ("GROQ_API_KEY",), "model_env": "ATLAS_GROQ_MODEL", "default_model": "llama-3.3-70b-versatile",
     "url_env": "ATLAS_GROQ_URL", "default_url": _GROQ_URL, "free": True, "context_window": 131072},
    {"id": "cloud:cerebras", "provider": "cerebras", "label": "☁ Cerebras Llama 3.3 70B (Free Tier)",
     "env": ("CEREBRAS_API_KEY",), "model_env": "ATLAS_CEREBRAS_MODEL", "default_model": "llama-3.3-70b",
     "url_env": "ATLAS_CEREBRAS_URL", "default_url": _CEREBRAS_URL, "free": True, "context_window": 65536},
    {"id": "cloud:mistral", "provider": "mistral", "label": "☁ Mistral Small (Free Tier)",
     "env": ("MISTRAL_API_KEY",), "model_env": "ATLAS_MISTRAL_MODEL", "default_model": "mistral-small-latest",
     "url_env": "ATLAS_MISTRAL_URL", "default_url": _MISTRAL_URL, "free": True, "context_window": 32768},
    {"id": "cloud:github", "provider": "github", "label": "☁ GitHub Models GPT-4o Mini (Free Tier)",
     "env": ("GITHUB_TOKEN", "GH_MODELS_KEY"), "model_env": "ATLAS_GITHUB_MODEL", "default_model": "gpt-4o-mini",
     "url_env": "ATLAS_GITHUB_URL", "default_url": _GITHUB_URL, "free": True, "context_window": 65536},
    {"id": "cloud:deepseek", "provider": "deepseek", "label": "☁ DeepSeek V3 (OpenRouter)",
     "env": ("OPENROUTER_API_KEY",), "model_env": "ATLAS_DEEPSEEK_MODEL", "default_model": "deepseek/deepseek-chat",
     "url_env": "ATLAS_OPENROUTER_URL", "default_url": _OPENROUTER_URL, "free": False, "context_window": 65536},
    {"id": "cloud:grok", "provider": "grok", "label": "☁ xAI Grok 3 Mini",
     "env": ("XAI_API_KEY", "GROK_API_KEY"), "model_env": "ATLAS_GROK_MODEL", "default_model": "grok-3-mini",
     "url_env": "ATLAS_GROK_URL", "default_url": _GROK_URL, "free": False, "context_window": 131072},
    {"id": "cloud:openai", "provider": "openai", "label": "☁ OpenAI GPT-4.1 Mini",
     "env": ("OPENAI_API_KEY",), "model_env": "ATLAS_OPENAI_MODEL", "default_model": "gpt-4.1-mini",
     "url_env": "ATLAS_OPENAI_URL", "default_url": _OPENAI_URL, "free": False, "context_window": 131072},
    {"id": "cloud:anthropic", "provider": "anthropic", "label": "☁ Anthropic Claude Sonnet 5.5 (direct)",
     "env": ("ANTHROPIC_API_KEY",), "model_env": "ATLAS_ANTHROPIC_MODEL", "default_model": "claude-sonnet-5-5",
     "url_env": "ATLAS_ANTHROPIC_URL", "default_url": _ANTHROPIC_URL, "free": False, "context_window": 1000000},
    {"id": "cloud:kimi-k3", "provider": "openrouter", "label": "☁ Kimi K3.1 Pro (OpenRouter)",
     "env": ("OPENROUTER_API_KEY",), "model_env": "ATLAS_KIMI_K3_MODEL", "default_model": "moonshotai/kimi-k3.1-pro",
     "url_env": "ATLAS_OPENROUTER_URL", "default_url": _OPENROUTER_URL, "free": False, "context_window": 1048576},
    {"id": "cloud:claude-openrouter", "provider": "openrouter", "label": "☁ Claude Sonnet 5.5 (OpenRouter)",
     "env": ("OPENROUTER_API_KEY",), "model_env": "ATLAS_CLAUDE_OR_MODEL", "default_model": "anthropic/claude-sonnet-5.5",
     "url_env": "ATLAS_OPENROUTER_URL", "default_url": _OPENROUTER_URL, "free": False, "context_window": 1000000},
    # Web-subscription bridge models (no API key — they drive the user's logged-in web session
    # through browser_bridge.py). "web": True routes chat_completion to the bridge and marks them
    # ready in the picker without a key. chatgpt/gemini are added once their framing is verified.
    {"id": "web:claude", "provider": "web_claude", "label": "🌐 Web Claude (claude.ai login)",
     "env": ("ATLAS_WEB_BRIDGE_PROFILE",), "model_env": "", "default_model": "web",
     "url_env": "", "default_url": "", "free": True, "context_window": 200000, "web": True},
    {"id": "web:chatgpt", "provider": "web_chatgpt", "label": "🌐 Web ChatGPT (chatgpt.com login)",
     "env": ("ATLAS_WEB_BRIDGE_PROFILE",), "model_env": "", "default_model": "web",
     "url_env": "", "default_url": "", "free": True, "context_window": 128000, "web": True},
    {"id": "web:gemini", "provider": "web_gemini", "label": "🌐 Web Gemini (gemini.google.com login)",
     "env": ("ATLAS_WEB_BRIDGE_PROFILE",), "model_env": "", "default_model": "web",
     "url_env": "", "default_url": "", "free": True, "context_window": 1000000, "web": True},
)
_CLOUD_BY_ID = {m["id"]: m for m in CLOUD_MODELS}


# ---------- Local Cloud Keys settings store (DATA_DIR/.atlas/cloud_keys.json) ----------
_KEYS_LOCK = threading.Lock()
_KEYS_PATH = ""  # configured by server.py or ATLAS_CLOUD_KEYS_FILE


def configure_keys_path(path):
    """Set the local file path used to persist user-entered cloud keys from the Settings panel."""
    global _KEYS_PATH
    with _KEYS_LOCK:
        _KEYS_PATH = str(path or "").strip()


def _keys_path():
    env_override = os.environ.get("ATLAS_CLOUD_KEYS_FILE")
    if env_override is not None:
        v = env_override.strip()
        return "" if v.lower() in ("", "0", "none", "off", "false") else v
    return _KEYS_PATH


def _empty_store():
    return {"cloud_enabled": True, "swarm_offload": False, "providers": {}}


def _load_store():
    path = _keys_path()
    if not path:
        return _empty_store()
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return _empty_store()
        providers = raw.get("providers") if isinstance(raw.get("providers"), dict) else {}
        return {
            "cloud_enabled": bool(raw.get("cloud_enabled", True)),
            "swarm_offload": bool(raw.get("swarm_offload", False)),
            "providers": providers,
        }
    except (OSError, ValueError):
        return _empty_store()


def _write_store(data):
    path = _keys_path()
    if not path:
        raise ValueError("Cloud keys storage path is not configured.")
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cloud_keys.", suffix=".tmp", dir=folder or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _provider_cfg(provider, store=None):
    base = _KEY_ALIAS.get(provider, provider)
    st = store if store is not None else _load_store()
    cfg = st.get("providers", {}).get(base)
    return cfg if isinstance(cfg, dict) else {}


def _mask_key(key):
    k = str(key or "").strip()
    if not k:
        return ""
    if len(k) >= 8:
        return "••••" + k[-4:]
    return "••••"


def _split_keys(raw):
    """Parse one key, a comma/newline-separated key pool, or a list of keys (preserving order)."""
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,\r\n]+", str(raw or ""))
    out = []
    for item in items:
        k = str(item or "").strip()
        if k and k not in out:
            out.append(k)
    return out


def _key_in_cooldown(base_provider, key):
    with _HEALTH_LOCK:
        return float(_KEY_COOLDOWN.get((base_provider, key)) or 0.0) > time.monotonic()


def _resolve_keys(provider, store=None, active_first=True):
    """Return (ordered_keys_list, source) where source is 'settings', 'env', 'disabled', or 'none'."""
    base = _KEY_ALIAS.get(provider, provider)
    cfg = _provider_cfg(base, store)
    if cfg.get("enabled") is False:
        return [], "disabled"
    saved = _split_keys(cfg.get("api_keys") or cfg.get("api_key") or "")
    source = "none"
    keys = []
    if saved:
        keys, source = saved, "settings"
    else:
        spec = _SPEC_BY_ID.get(base)
        env_names = spec["env"] if spec else ((PROVIDERS[provider][1],) if provider in PROVIDERS else ())
        for env_name in env_names:
            for k in _split_keys(os.environ.get(env_name, "")):
                if k not in keys:
                    keys.append(k)
        if keys:
            source = "env"
    if keys and active_first and len(keys) > 1:
        live = [k for k in keys if not _key_in_cooldown(base, k)]
        cooled = [k for k in keys if _key_in_cooldown(base, k)]
        keys = live + cooled
    return keys, source


def _resolve_key(provider, store=None):
    """Return (key_value, source) where source is 'settings', 'env', 'disabled', or 'none'."""
    keys, src = _resolve_keys(provider, store=store, active_first=True)
    return (keys[0] if keys else ""), src


def _resolve_url(provider, url_env, default_url, store=None):
    base = _KEY_ALIAS.get(provider, provider)
    cfg = _provider_cfg(base, store)
    saved = str(cfg.get("url") or "").strip()
    raw = saved or (os.environ.get(url_env) if url_env else "") or default_url
    return raw.replace("{model}", GEMINI_CURRENT.get("model", ""))


# ---------- Dynamic live health tracking ----------
_HEALTH_LOCK = threading.Lock()
_HEALTH: dict[str, dict] = {}
_KEY_COOLDOWN: dict[tuple[str, str], float] = {}
COOLDOWN_TRANSIENT_SECONDS = 60.0
COOLDOWN_AUTH_SECONDS = 300.0


def _sanitize_error(msg, key=""):
    text = str(msg or "").strip()
    if key and key in text:
        text = text.replace(key, "[redacted]")
    return text[:200]


def record_success(provider, latency_ms=None, model=""):
    now = time.time()
    with _HEALTH_LOCK:
        _HEALTH[provider] = {
            "state": "live",
            "last_ok": now,
            "last_err": 0.0,
            "last_error": "",
            "last_code": 200,
            "latency_ms": round(float(latency_ms), 1) if latency_ms is not None else None,
            "model": str(model or ""),
            "cooldown_until": 0.0,
        }


def record_failure(provider, code=None, error="", network=False, key=""):
    now = time.time()
    cool = COOLDOWN_AUTH_SECONDS if code in (401, 402, 403) else COOLDOWN_TRANSIENT_SECONDS
    base = _KEY_ALIAS.get(provider, provider)
    all_keys, _src = _resolve_keys(provider, active_first=False)
    now_mono = time.monotonic()
    with _HEALTH_LOCK:
        if key and code in (401, 403, 429):
            _KEY_COOLDOWN[(base, key)] = now_mono + cool
        spare_key = any(float(_KEY_COOLDOWN.get((base, k)) or 0.0) <= now_mono for k in all_keys if k != key)
        prev = _HEALTH.get(provider) or {}
        _HEALTH[provider] = {
            "state": "degraded" if spare_key else "down",
            "last_ok": prev.get("last_ok", 0.0),
            "last_err": now,
            "last_error": _sanitize_error(error, key),
            "last_code": code,
            "latency_ms": prev.get("latency_ms"),
            "model": prev.get("model", ""),
            "cooldown_until": 0.0 if spare_key else (now_mono + cool),
        }


def reset_health(provider=None):
    with _HEALTH_LOCK:
        if provider:
            base = _KEY_ALIAS.get(provider, provider)
            _HEALTH.pop(provider, None)
            for k in [pair for pair in _KEY_COOLDOWN if pair[0] in (provider, base)]:
                _KEY_COOLDOWN.pop(k, None)
        else:
            _HEALTH.clear()
            _KEY_COOLDOWN.clear()


def _in_cooldown(provider):
    with _HEALTH_LOCK:
        h = _HEALTH.get(provider)
        if not h:
            return False
        return float(h.get("cooldown_until") or 0.0) > time.monotonic()


def health_info(provider):
    with _HEALTH_LOCK:
        h = dict(_HEALTH.get(provider) or {})
    cool_left = max(0.0, float(h.get("cooldown_until") or 0.0) - time.monotonic())
    state = h.get("state") or "unknown"
    if state == "down" and cool_left <= 0:
        state = "degraded"
    return {
        "state": state,
        "latency_ms": h.get("latency_ms"),
        "last_error": h.get("last_error") or "",
        "last_code": h.get("last_code"),
        "cooldown_remaining": round(cool_left, 1),
        "last_ok": h.get("last_ok") or 0.0,
    }


def _url(name, default):  # test hook: point at a local stub server ("{model}" in the value is filled in)
    return (os.environ.get(name) or default).replace("{model}", GEMINI_CURRENT.get("model", ""))


GEMINI_CURRENT = {}  # the model being tried now; only used to fill "{model}" in the test hook


class CloudError(RuntimeError):
    """A cloud call that ended with an HTTP error. .code holds the status; the message holds no key."""

    def __init__(self, message, code=None, network=False):
        super().__init__(message)
        self.code = code
        self.network = network  # no answer at all (timeout, connection dropped): worth one more try


def enabled():
    env_val = os.environ.get("ATLAS_CLOUD_SWARM")
    if env_val is not None and env_val.strip() != "":
        return env_val.strip().lower() not in ("0", "false", "no", "off")
    return bool(_load_store().get("cloud_enabled", True))


def swarm_offload_enabled():
    """When True, /swarm offloads bot subtasks in parallel across all live configured cloud keys."""
    if not enabled():
        return False
    env_val = os.environ.get("ATLAS_SWARM_CLOUD_OFFLOAD")
    if env_val is not None and env_val.strip() != "":
        return env_val.strip().lower() in ("1", "true", "yes", "on")
    return bool(_load_store().get("swarm_offload", False))


def available(provider):
    if not enabled():
        return False
    if provider == "auto":
        return bool(all_available_providers())
    if provider not in PROVIDERS:
        return False
    key, _src = _resolve_key(provider)
    return bool(key)


def label(provider):
    if provider == "auto":
        return "Auto Cloud"
    return PROVIDERS[provider][0] if provider in PROVIDERS else str(provider)


def _google_models(provider):
    cfg = _provider_cfg(provider)
    saved = str(cfg.get("model") or "").strip()
    if saved:
        raw = saved
    elif provider == "vertex":
        raw = os.environ.get("ATLAS_VERTEX_MODEL", VERTEX_MODEL)
    else:
        raw = os.environ.get("ATLAS_GEMINI_MODEL", GEMINI_MODEL)
    return [m.strip() for m in raw.split(",") if m.strip()]


def model_name(provider):
    """The cloud model this provider uses now (or tries first). Shown in the UI; holds no key."""
    if provider == "auto":
        cands = live_providers()
        return f"auto ({label(cands[0])})" if cands else "auto"
    if provider in ("gemini", "vertex"):
        models = _google_models(provider)
        if provider == "gemini" and GEMINI_CURRENT.get("provider") == "gemini" and GEMINI_CURRENT.get("model"):
            return GEMINI_CURRENT["model"]
        if provider == "vertex" and GEMINI_CURRENT.get("provider") == "vertex" and GEMINI_CURRENT.get("model"):
            return GEMINI_CURRENT["model"]
        return models[0] if models else ("gemini-3.8-flash")
    if provider == "deepseek":
        return os.environ.get("ATLAS_DEEPSEEK_MODEL", DEEPSEEK_MODEL)
    if provider == "abliterated":
        return os.environ.get("ATLAS_ABLITERATED_CLOUD_MODEL", "nousresearch/hermes-3-llama-3.1-405b:free")
    spec = _SPEC_BY_ID.get(provider)
    if spec:
        cfg = _provider_cfg(provider)
        saved = str(cfg.get("model") or "").strip()
        if saved:
            return saved.split(",")[0].strip()
        env_m = os.environ.get(spec["model_env"], "").strip() if spec.get("model_env") else ""
        return env_m.split(",")[0].strip() if env_m else spec["default_model"].split(",")[0].strip()
    return ""


def free_providers():
    """List of all free-tier / express providers that currently have active keys."""
    return [p for p in ("vertex", "gemini", "groq", "cerebras", "openrouter", "mistral", "github") if available(p)]


def all_available_providers():
    """All configured, enabled providers (free + paid) in registry order."""
    return [s["id"] for s in PROVIDER_SPECS if available(s["id"])]


def any_free_available():
    return bool(all_available_providers() or available("deepseek"))


def live_providers(preferred=None, exclude=None, include_cooldown=False):
    """Return available providers ordered by live health & speed (never hardcoded to one provider).

    `preferred` may be a provider name or iterable of provider names to prioritize first.
    Within each tier, providers reporting 'live' come before 'unknown', sorted by lowest latency_ms.
    """
    if not enabled():
        return []
    excl = set(exclude or ())
    pref_list = []
    if isinstance(preferred, str):
        pref_list = [preferred] if preferred else []
    elif preferred:
        pref_list = [p for p in preferred if p]

    pool = []
    seen = set()
    for p in list(pref_list) + all_available_providers():
        if p in seen or p in excl or p == "auto":
            continue
        if available(p):
            seen.add(p)
            pool.append(p)

    pref_set = set(pref_list)

    def rank(p):
        h = health_info(p)
        cool = 1 if _in_cooldown(p) else 0
        is_pref = 0 if p in pref_set else 1
        state_rank = 0 if h["state"] == "live" else (1 if h["state"] == "unknown" else 2)
        lat = h["latency_ms"] if isinstance(h["latency_ms"], (int, float)) else 999999.0
        pref_idx = pref_list.index(p) if p in pref_list else 999
        return (cool, is_pref, state_rank, lat, pref_idx)

    ordered = sorted(pool, key=rank)
    if not include_cooldown:
        active = [p for p in ordered if not _in_cooldown(p)]
        return active if active else ordered
    return ordered


def family_candidates(provider, expand_all=False, exclude=None):
    """Resolve a requested provider to a dynamic ordered list of live candidates.

    - 'gemini', 'vertex', or 'google' dynamically switch between whichever of Gemini / Vertex is live.
    - When expand_all=True (or provider=='auto'), any other live configured provider is appended as fallback.
    """
    if not enabled():
        return []
    excl = set(exclude or ())
    if not provider or provider == "auto":
        return live_providers(exclude=excl)
    if provider in ("gemini", "vertex", "google"):
        pref = ("gemini", "vertex") if provider == "gemini" else (("vertex", "gemini") if provider == "vertex" else ("vertex", "gemini"))
        if expand_all:
            return live_providers(preferred=pref, exclude=excl)
        cands = [p for p in pref if p not in excl and available(p)]
        # Sort Google candidates by live status and latency so whichever is reporting live wins!
        return sorted(cands, key=lambda p: (
            1 if _in_cooldown(p) else 0,
            0 if health_info(p)["state"] == "live" else (1 if health_info(p)["state"] == "unknown" else 2),
            health_info(p)["latency_ms"] if isinstance(health_info(p)["latency_ms"], (int, float)) else 999999.0,
            pref.index(p),
        ))
    if expand_all:
        pref = (provider, "openrouter") if provider == "deepseek" else (provider,)
        return live_providers(preferred=pref, exclude=excl)
    return [provider] if (provider not in excl and available(provider)) else []


def status():
    """Cloud readiness for the UI: on/off, and for each provider whether a key is set + live state. Never returns a key."""
    store = _load_store()
    out = {}
    for p, v in PROVIDERS.items():
        key, src = _resolve_key(p, store)
        out[p] = {
            "label": v[0],
            "key": bool(key),
            "source": src,
            "model": model_name(p),
            "health": health_info(p),
        }
    return {"enabled": enabled(), "swarm_offload": swarm_offload_enabled(), "providers": out}


def keys_view():
    """Sanitized Cloud Keys view for the Settings panel (GET /api/cloud/keys). Never returns full keys."""
    store = _load_store()
    items = []
    live_count = 0
    ready_count = 0
    for spec in PROVIDER_SPECS:
        pid = spec["id"]
        cfg = _provider_cfg(pid, store)
        keys, src = _resolve_keys(pid, store=store, active_first=True)
        key = keys[0] if keys else ""
        is_enabled = cfg.get("enabled", True) is not False
        h = health_info(pid)
        if key and is_enabled:
            ready_count += 1
            if h["state"] == "live":
                live_count += 1
        hint = (_mask_key(key) + (f" (+{len(keys) - 1})" if len(keys) > 1 else "")) if src == "settings" and key else ""
        items.append({
            "id": pid,
            "label": spec["label"],
            "short": spec["short"],
            "family": spec["family"],
            "env": list(spec["env"]),
            "free": bool(spec["free"]),
            "enabled": is_enabled,
            "key_set": bool(key),
            "key_count": len(keys),
            "key_source": src,
            "key_hint": hint,
            "model": str(cfg.get("model") or "").strip(),
            "active_model": model_name(pid),
            "default_model": spec["default_model"],
            "url": str(cfg.get("url") or "").strip(),
            "default_url": spec["default_url"],
            "health": h,
        })
    return {
        "cloud_enabled": enabled(),
        "swarm_offload": swarm_offload_enabled(),
        "ready_count": ready_count,
        "live_count": live_count,
        "providers": items,
    }


def save_keys(payload):
    """Save Cloud Keys & routing preferences from the Settings panel. Returns sanitized keys_view()."""
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object.")
    with _KEYS_LOCK:
        store = _load_store()
        if "cloud_enabled" in payload:
            store["cloud_enabled"] = bool(payload["cloud_enabled"])
        if "swarm_offload" in payload:
            store["swarm_offload"] = bool(payload["swarm_offload"])
        updates = payload.get("providers")
        if isinstance(updates, dict):
            provs = store.setdefault("providers", {})
            for pid, entry in updates.items():
                if pid not in _SPEC_BY_ID or not isinstance(entry, dict):
                    continue
                cur = dict(provs.get(pid) or {})
                changed = False
                if entry.get("clear_key"):
                    if cur.pop("api_key", None) is not None:
                        changed = True
                elif "api_key" in entry:
                    new_key = str(entry.get("api_key") or "").strip()
                    if new_key:
                        if cur.get("api_key") != new_key:
                            changed = True
                        cur["api_key"] = new_key
                if "enabled" in entry:
                    new_en = bool(entry["enabled"])
                    if cur.get("enabled", True) != new_en:
                        changed = True
                    cur["enabled"] = new_en
                if "model" in entry:
                    new_m = str(entry.get("model") or "").strip()[:200]
                    if cur.get("model", "") != new_m:
                        changed = True
                    if new_m:
                        cur["model"] = new_m
                    else:
                        cur.pop("model", None)
                if "url" in entry:
                    new_u = str(entry.get("url") or "").strip()[:400]
                    if new_u and not new_u.startswith(("http://", "https://")):
                        raise ValueError(f"Invalid URL for {pid}: must start with http:// or https://")
                    if cur.get("url", "") != new_u:
                        changed = True
                    if new_u:
                        cur["url"] = new_u
                    else:
                        cur.pop("url", None)
                provs[pid] = cur
                if changed:
                    reset_health(pid)
                    if pid == "openrouter":
                        reset_health("deepseek")
                        reset_health("abliterated")
        _write_store(store)
    return keys_view()


def egress_required():
    return os.environ.get("ATLAS_CLOUD_PROXY_REQUIRED", "").strip().lower() in ("1", "true", "yes", "on")


def _egress_guard(url):
    """Tunnel kill-switch. With ATLAS_CLOUD_PROXY_REQUIRED=1 a cloud call either goes through
    ATLAS_CLOUD_PROXY (the WireGuard tunnel's proxy, see docker/atlas-gateway) or does not leave this PC.
    Raised as a network CloudError, so chat falls back to a local model instead of a direct connection."""
    if not egress_required():
        return
    if not os.environ.get("ATLAS_CLOUD_PROXY", "").strip():
        raise _blocked("ATLAS_CLOUD_PROXY_REQUIRED is on but ATLAS_CLOUD_PROXY is not set")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):  # only these two go through the proxy
        raise _blocked(f"{parts.scheme or 'unknown'} addresses do not use the proxy")
    host = urllib.request.Request(url).host or ""  # host:port, exactly what ProxyHandler checks
    # urllib skips the proxy for hosts on the Windows / NO_PROXY bypass list. That would be a direct connection.
    if host and urllib.request.proxy_bypass(host):
        raise _blocked(f"{host} is on this PC's proxy bypass list, so it would skip the tunnel")


def _blocked(why):
    """A network error (so chat falls back to local), marked so nobody waits and retries it."""
    err = CloudError(f"cloud call blocked: {why}", None, True)
    err.blocked = True
    return err


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    """Check every redirect hop too: the first address being safe says nothing about the next one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _egress_guard(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener():
    """ATLAS_CLOUD_PROXY (for example http://127.0.0.1:7897) sends ONLY the cloud calls through that proxy.
    Without it Python uses its normal rules: the HTTPS_PROXY variable, then the Windows system proxy. A proxy
    program that is not set as the Windows system proxy (Clash and similar) is not seen by Python, so calls hang."""
    proxy = os.environ.get("ATLAS_CLOUD_PROXY", "").strip()
    if proxy:
        handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})]
        if egress_required():
            handlers.append(_GuardedRedirect())
        return urllib.request.build_opener(*handlers)
    return urllib.request.build_opener()


def _http_detail(exc):
    """The provider's own error message from an HTTP error body (quota, safety refusal, bad request),
    so the user sees WHY, not just a code. The body is the provider's text, never our API key."""
    try:
        raw = exc.read().decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""
    if not raw:
        return ""
    try:
        data = json.loads(raw)
        err = data.get("error") if isinstance(data, dict) else None
        msg = (err.get("message") or err.get("status")) if isinstance(err, dict) else (err if isinstance(err, str) else "")
        if not msg and isinstance(data, dict):
            msg = data.get("message") or ""
        msg = str(msg or raw).strip()
    except ValueError:
        msg = raw
    msg = re.sub(r"\s+", " ", msg)
    return ": " + msg[:500] if msg else ""


def user_agent():
    """A normal product User-Agent. urllib sends "Python-urllib/3.x", and a hosted endpoint
    behind a proxy (a Runpod pod proxy, Cloudflare) answers 403 to that. ATLAS_USER_AGENT overrides it."""
    return os.environ.get("ATLAS_USER_AGENT", "").strip() or "atlas-chat/1.0"


def _post(url, headers, payload, timeout):
    _egress_guard(url)
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": user_agent(), **headers}, method="POST")
    try:
        with _opener().open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # include the provider's own reason (refusal, quota, bad request)
        raise CloudError(f"cloud model returned HTTP {exc.code}{_http_detail(exc)}", exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
        hint = "" if timed_out or os.environ.get("ATLAS_CLOUD_PROXY", "").strip() else " (behind a proxy? set ATLAS_CLOUD_PROXY)"
        raise CloudError(f"cloud model not reachable: {type(exc).__name__}{hint}", None, True) from exc


def _post_sse(url, headers, payload, timeout):
    """POST and yield each JSON event of a server-sent-event reply. Raises the same CloudError as _post().
    A server that ignores streaming and answers with one JSON body yields that body (or each item of a JSON list)."""
    _egress_guard(url)
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "Accept": "text/event-stream",
                                          "User-Agent": user_agent(), **headers}, method="POST")
    try:
        with _opener().open(req, timeout=timeout) as r:
            if "text/event-stream" not in (r.headers.get("Content-Type") or "").lower():
                body = json.loads(r.read().decode("utf-8"))
                for ev in body if isinstance(body, list) else [body]:
                    if isinstance(ev, dict):
                        yield ev
                return
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    ev = json.loads(data)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    yield ev
    except urllib.error.HTTPError as exc:
        raise CloudError(f"cloud model returned HTTP {exc.code}{_http_detail(exc)}", exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
        hint = "" if timed_out or os.environ.get("ATLAS_CLOUD_PROXY", "").strip() else " (behind a proxy? set ATLAS_CLOUD_PROXY)"
        raise CloudError(f"cloud model not reachable: {type(exc).__name__}{hint}", None, True) from exc


# ---------- Live reasoning (Gemini thought parts, Anthropic thinking blocks) ----------
REDACTED_NOTICE = "[Reasoning block redacted by provider]\n"
THINKING_FLOOR_TOKENS = 8192  # thinking tokens count inside the output limit: keep room for the answer
_ANTHROPIC_BUDGET_MODELS = re.compile(  # models before Claude 4.6 take a fixed thinking budget; later ones are adaptive
    r"claude-3|claude-(?:sonnet|opus)-4-(?:0|1|5)(?![0-9])|claude-(?:sonnet|opus)-4-\d{8}|claude-haiku-4-5")


def _thinking_wanted(request):
    """Same rule as the local models: thinking is on unless the request turns it off. ATLAS_CLOUD_THINKING=0 turns it off for cloud."""
    if os.environ.get("ATLAS_CLOUD_THINKING", "1").strip() == "0":
        return False
    kw = (request or {}).get("chat_template_kwargs")
    return not (isinstance(kw, dict) and kw.get("enable_thinking") is False)


def _emit(callback, piece):
    if callable(callback) and isinstance(piece, str) and piece:
        callback(piece)


def _stream_error(ev):
    """CloudError for an error event that arrives inside a stream (no key, no prompt text)."""
    err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
    code = err.get("code") if isinstance(err.get("code"), int) else (529 if err.get("type") == "overloaded_error" else 502)
    return CloudError(f"cloud model stream error: {str(err.get('message') or err.get('type') or 'unknown')[:300]}", code)


def _gemini_stream(url, key, body, timeout, on_delta, on_reasoning):
    """Stream one Gemini/Vertex request (streamGenerateContent, alt=sse). Parts with "thought": true go to
    on_reasoning; other text goes to on_delta. Returns (text, reasoning, function_call_parts, last_event)."""
    if ":generateContent" in url:
        url = url.replace(":generateContent", ":streamGenerateContent") + ("&" if "?" in url else "?") + "alt=sse"
    cfg = body["generationConfig"]
    text, reasoning, calls, last = [], [], [], {}

    def run():
        for ev in _post_sse(url, {"x-goog-api-key": key}, body, timeout):
            if ev.get("error"):
                raise _stream_error(ev)
            last.update(ev)
            cand = (ev.get("candidates") or [{}])[0]
            for p in ((cand.get("content") if isinstance(cand, dict) else None) or {}).get("parts") or []:
                if not isinstance(p, dict):
                    continue
                if isinstance(p.get("functionCall"), dict):
                    calls.append(p)
                piece = p.get("text")
                if not isinstance(piece, str) or not piece:
                    continue
                if p.get("thought") is True:
                    reasoning.append(piece)
                    _emit(on_reasoning, piece)
                else:
                    text.append(piece)
                    _emit(on_delta, piece)

    try:
        run()
    except CloudError as exc:
        if exc.code == 400 and "thinkingConfig" in cfg and not (text or reasoning or calls):
            cfg.pop("thinkingConfig")  # this model has no thinking settings: ask again without them
            run()
        else:
            raise
    return "".join(text), "".join(reasoning), calls, last


def _anthropic_thinking(model, max_tokens):
    """Return (thinking parameter, max_tokens) for a Claude model. max_tokens is raised so thinking leaves room for the answer."""
    if _ANTHROPIC_BUDGET_MODELS.search(str(model).lower()):
        try:
            budget = max(1024, int(os.environ.get("ATLAS_ANTHROPIC_THINKING_BUDGET") or 4096))
        except ValueError:
            budget = 4096
        return {"type": "enabled", "budget_tokens": budget}, max(max_tokens, budget + 2048)
    return {"type": "adaptive", "display": "summarized"}, max(max_tokens, THINKING_FLOOR_TOKENS)


def _anthropic_stream(url, key, payload, timeout, on_delta, on_reasoning):
    """Stream one Anthropic /v1/messages request. thinking_delta goes to on_reasoning, text_delta to on_delta;
    signature_delta is kept on its thinking block. Returns the content blocks in the non-streaming shape."""
    blocks = {}
    for ev in _post_sse(url, {"x-api-key": key, "anthropic-version": "2023-06-01"}, {**payload, "stream": True}, timeout):
        kind, idx = ev.get("type"), ev.get("index")
        if kind == "error":
            raise _stream_error(ev)
        if kind == "message":  # the server did not stream: one complete message
            done = [b for b in (ev.get("content") or []) if isinstance(b, dict)]
            for b in done:
                if b.get("type") == "redacted_thinking":
                    _emit(on_reasoning, REDACTED_NOTICE)
                _emit(on_reasoning, b.get("thinking") if b.get("type") == "thinking" else "")
                _emit(on_delta, b.get("text") if b.get("type") == "text" else "")
            return done
        if kind == "content_block_start" and isinstance(idx, int):
            block = dict(ev.get("content_block") or {})
            if block.get("type") == "redacted_thinking":
                _emit(on_reasoning, REDACTED_NOTICE)
            blocks[idx] = block
        elif kind == "content_block_delta" and idx in blocks:
            block = blocks[idx]
            delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else {}
            dtype = delta.get("type")
            if dtype == "thinking_delta":
                piece = str(delta.get("thinking") or "")
                block["thinking"] = str(block.get("thinking") or "") + piece
                _emit(on_reasoning, piece)
            elif dtype == "text_delta":
                piece = str(delta.get("text") or "")
                block["text"] = str(block.get("text") or "") + piece
                _emit(on_delta, piece)
            elif dtype == "signature_delta":
                block["signature"] = str(block.get("signature") or "") + str(delta.get("signature") or "")
            elif dtype == "input_json_delta":
                block["_json"] = block.get("_json", "") + str(delta.get("partial_json") or "")
    out = []
    for idx in sorted(blocks):
        block = blocks[idx]
        if "_json" in block:
            try:
                block["input"] = json.loads(block.pop("_json") or "{}")
            except ValueError:
                block["input"] = {}
        out.append(block)
    return out


def _gemini_models():
    return _google_models("gemini")


def _gemini_config(temperature, max_tokens, model=None, thoughts=False):
    """Gemini Flash counts its hidden thinking tokens inside maxOutputTokens, so a small limit can leave
    no room for the visible answer. Flash can turn thinking off (budget 0); other models keep their default.
    thoughts=True asks for thought parts in the reply (includeThoughts) and gives the output limit a larger floor."""
    cfg = {"temperature": temperature, "maxOutputTokens": max_tokens}
    if thoughts:
        cfg["maxOutputTokens"] = max(max_tokens, THINKING_FLOOR_TOKENS)
        cfg["thinkingConfig"] = {"includeThoughts": True}
    elif "flash" in (model or GEMINI_MODEL).lower():
        cfg["thinkingConfig"] = {"thinkingBudget": 0}
    return cfg


# ---------- Live streaming for OpenAI-compatible providers (OpenRouter, OpenAI, xAI, ...) ----------
def _openai_reasoning(part):
    """Reasoning text of one OpenAI-style delta or message. OpenRouter sends "reasoning", others "reasoning_content"."""
    value = part.get("reasoning_content") or part.get("reasoning")
    return value if isinstance(value, str) else ""


def _openai_stream(url, headers, payload, timeout, on_delta, on_reasoning):
    """Stream one OpenAI-style chat request. Returns the reply in the shape of a one-piece reply."""
    text, reasoning, calls, last, last_choice, complete = [], [], {}, {}, {}, False
    for ev in _post_sse(url, headers, {**payload, "stream": True}, timeout):
        if ev.get("error"):
            raise _stream_error(ev)
        last = ev
        choice = (ev.get("choices") or [{}])[0] or {}
        if choice:
            last_choice = choice
        if choice.get("finish_reason") or "message" in choice:  # "message": a whole one-piece reply
            complete = True
        delta = choice.get("delta") or choice.get("message") or {}  # "message": the server ignored "stream"
        thought = _openai_reasoning(delta)
        if thought:
            reasoning.append(thought)
            _emit(on_reasoning, thought)
        piece = delta.get("content")
        if isinstance(piece, str) and piece:
            text.append(piece)
            _emit(on_delta, piece)
        for position, part in enumerate(delta.get("tool_calls") or []):
            if not isinstance(part, dict):
                continue
            call = calls.setdefault(part.get("index", position),
                                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            if part.get("id"):
                call["id"] = part["id"]
            if part.get("extra_content"):
                call["extra_content"] = part["extra_content"]
            function = part.get("function") or {}
            name = str(function.get("name") or "")
            if name and name != call["function"]["name"]:  # some providers repeat the whole name
                call["function"]["name"] += name
            call["function"]["arguments"] += str(function.get("arguments") or "")
    if not complete:
        raise CloudError("cloud model stream ended before the reply was complete", 502)
    message = {"content": "".join(text), "reasoning_content": "".join(reasoning)}
    if calls:
        message["tool_calls"] = [calls[key] for key in sorted(calls)]
    return {**last, "choices": [{**last_choice, "message": message}]}


def _openrouter_why(data):
    """A short reason (no key, no prompt text) for an OpenRouter reply that has no answer."""
    try:
        err = data.get("error")
        if isinstance(err, dict):
            return f" (provider error {err.get('code', '?')}: {str(err.get('message', ''))[:120]})"
        reason = (data.get("choices") or [{}])[0].get("finish_reason")
        if reason == "length":   # a thinking model spends the token limit on thinking and never answers
            return " (it ran out of tokens while thinking: finish reason length. Ask again, or pick a model that thinks less)"
        if reason:
            return f" (finish reason: {reason})"
    except (AttributeError, IndexError, TypeError):
        pass
    return ""


def _gemini_why(data):
    """A short reason (no key, no prompt text) for an empty Gemini answer."""
    try:
        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            return f" (prompt blocked: {block})"
        reason = (data.get("candidates") or [{}])[0].get("finishReason")
        if reason:
            return f" (finish reason: {reason})"
    except (AttributeError, IndexError, TypeError):
        pass
    return ""


def _google_post(provider, key, model, prompt, temperature, max_tokens, timeout):
    GEMINI_CURRENT["provider"] = provider
    GEMINI_CURRENT["model"] = model
    cfg = _gemini_config(temperature, max_tokens, model)
    url_env = "ATLAS_VERTEX_URL" if provider == "vertex" else "ATLAS_GEMINI_URL"
    default_url = _VERTEX_URL if provider == "vertex" else _GEMINI_URL
    url = _resolve_url(provider, url_env, default_url.format(model=model))
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": cfg}
    try:
        return _post(url, {"x-goog-api-key": key}, body, timeout)
    except CloudError as exc:
        if exc.code == 400 and "thinkingConfig" in cfg:  # some models refuse "thinking off": ask again without it
            cfg.pop("thinkingConfig")
            return _post(url, {"x-goog-api-key": key}, body, timeout)
        raise


def _google_call(provider, key, prompt, temperature, max_tokens, timeout):
    """Try each Gemini/Vertex model in order. Busy answers and stalled connections are retried; a missing model moves on.
    The whole call is capped (GEMINI_BUDGET_SECONDS) so a bad network never holds a bot for minutes."""
    models, last, tried = _google_models(provider), None, []
    started = time.monotonic()
    for model in models:
        tried.append(model)
        for attempt in range(len(RETRY_WAITS) + 1):
            left = GEMINI_BUDGET_SECONDS - (time.monotonic() - started)
            if left <= 1:
                err = CloudError(f"{last or 'cloud model not reachable'} (gave up after {GEMINI_BUDGET_SECONDS} s; tried {', '.join(tried)})",
                                 getattr(last, "code", None), True)
                record_failure(provider, err.code, str(err), True, key)
                raise err
            t0 = time.monotonic()
            try:
                data = _google_post(provider, key, model, prompt, temperature, max_tokens, min(timeout, GEMINI_ATTEMPT_SECONDS, left))
            except CloudError as exc:
                last = exc
                if getattr(exc, "blocked", False):  # the kill-switch: waiting cannot change the answer
                    raise
                if exc.code in (401, 402, 403):  # wrong key or out of credits: other models on same key will not help
                    record_failure(provider, exc.code, str(exc), exc.network, key)
                    raise
                if (exc.code in RETRY_CODES or exc.network) and attempt < len(RETRY_WAITS):
                    time.sleep(RETRY_WAITS[attempt])
                    continue
                break  # 404 and other errors, or no tries left: next model
            try:
                text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"]).strip()
            except (KeyError, IndexError, TypeError):
                text = ""
            if not text:  # say WHY: a spent token budget and a safety block need different fixes
                err = RuntimeError(f"{label(provider)} sent back no text" + _gemini_why(data))
                record_failure(provider, None, str(err), False, key)
                raise err
            record_success(provider, (time.monotonic() - t0) * 1000.0, model)
            return text
    if last is None:
        raise RuntimeError(f"no {label(provider)} model is set")
    record_failure(provider, last.code, str(last), last.network, key)
    raise CloudError(f"{last} (tried {', '.join(tried)})", last.code, last.network)


def _gemini_call(key, prompt, temperature, max_tokens, timeout):
    return _google_call("gemini", key, prompt, temperature, max_tokens, timeout)


_CLAUDE_VERSIONED = re.compile(r"claude-(opus|sonnet|haiku|fable|mythos)-(\d+)(?:[-.](\d{1,2}))?(?!\d)")
# First version of each Claude family that answers a forced tool choice with HTTP 400.
_CLAUDE_NO_FORCED_TOOL = {"sonnet": (5, 5), "opus": (5, 5), "fable": (5, 1), "mythos": (5, 1)}


def _claude_name(model):
    """Bare lower-case Claude model name: "anthropic/claude-sonnet-5.5" -> "claude-sonnet-5.5"."""
    return str(model or "").strip().lower().rsplit("/", 1)[-1]


def _claude_version(model):
    """("sonnet", (5, 5)) for "claude-sonnet-5-5" or "anthropic/claude-sonnet-5.5". None for any other name.
    A date suffix is not a minor version: "claude-sonnet-4-20250514" is ("sonnet", (4, 0))."""
    m = _CLAUDE_VERSIONED.match(_claude_name(model))
    return (m.group(1), (int(m.group(2)), int(m.group(3) or 0))) if m else None


def _anthropic_accepts_sampling(model):
    """True when this Claude model still takes `temperature`, `top_p` and `top_k`.

    Opus 4.7 and every later model (Sonnet 5 and 5.5, Haiku 5.5, Opus 5 and 5.5, Fable, Mythos) answer a
    non-default sampling field with HTTP 400. Claude 3.x and 4.0 to 4.6 (Sonnet 4.6, Haiku 4.5) accept one.
    An unknown name gets False: a missing temperature is never an error, a sent one can be."""
    if _claude_name(model).startswith(("claude-3", "claude-2", "claude-instant")):
        return True
    parsed = _claude_version(model)
    return bool(parsed) and parsed[1] <= (4, 6)


def _tool_choice_for(model, choice):
    """The `tool_choice` to send upstream. Claude Sonnet 5.5, Opus 5.5 and Fable/Mythos 5.1+ answer a forced
    choice ("required", "any" or one named tool) with HTTP 400, also through OpenRouter. For those models a
    forced choice becomes "auto". "auto", "none" and every other model stay as they are."""
    if choice in (None, "", "auto", "none"):
        return choice or "auto"
    parsed = _claude_version(model)
    first = _CLAUDE_NO_FORCED_TOOL.get(parsed[0]) if parsed else None
    return "auto" if first and parsed[1] >= first else choice


def _anthropic_payload(model, max_tokens, temperature, messages):
    """Body for the direct Anthropic Messages API. Sampling fields go in only for models that accept them.
    It sets no `thinking` field: newer models reject `disabled` and `budget_tokens`, and think adaptively without it."""
    payload = {"model": model, "max_tokens": max_tokens, "messages": messages}
    if _anthropic_accepts_sampling(model):
        payload["temperature"] = temperature
    return payload


def _call_with_key(provider, key, prompt, temperature, max_tokens, timeout):
    if provider in ("gemini", "vertex"):
        return _google_call(provider, key, prompt, temperature, max_tokens, timeout)

    t0 = time.monotonic()
    if provider == "anthropic":
        url = _resolve_url("anthropic", "ATLAS_ANTHROPIC_URL", _ANTHROPIC_URL)
        model = model_name("anthropic")
        try:
            data = _post(url, {"x-api-key": key, "anthropic-version": "2023-06-01"},
                         _anthropic_payload(model, max_tokens, temperature, [{"role": "user", "content": prompt}]),
                         timeout)
        except CloudError as exc:
            record_failure(provider, exc.code, str(exc), exc.network, key)
            raise
        try:
            text = "".join(b.get("text", "") for b in (data.get("content") or []) if isinstance(b, dict)).strip()
        except (TypeError, KeyError):
            text = ""
        if not text:
            record_failure(provider, None, "Anthropic sent back no text", False, key)
            raise RuntimeError("Anthropic sent back no text")
        record_success(provider, (time.monotonic() - t0) * 1000.0, model)
        return text

    spec = _SPEC_BY_ID.get(_KEY_ALIAS.get(provider, provider))
    url_env = spec["url_env"] if spec else "ATLAS_OPENROUTER_URL"
    default_url = spec["default_url"] if spec else _OPENROUTER_URL
    url = _resolve_url(provider, url_env, default_url)
    model = model_name(provider)

    headers = {"Authorization": f"Bearer {key}"}
    if provider in ("openrouter", "abliterated", "deepseek"):
        headers["HTTP-Referer"] = "https://github.com/atlas-chat"
        headers["X-Title"] = "Atlas Chat Hyperswarm"
    try:
        data = _post(url, headers,
                     {"model": model, "messages": [{"role": "user", "content": prompt}],
                      "temperature": temperature, "max_tokens": max_tokens}, timeout)
    except CloudError as exc:
        record_failure(provider, exc.code, str(exc), exc.network, key)
        raise
    try:
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        text = ""
    if not text:
        err = RuntimeError(f"{label(provider)} sent back no text" + _openrouter_why(data))
        record_failure(provider, None, str(err), False, key)
        raise err
    record_success(provider, (time.monotonic() - t0) * 1000.0, model)
    return text


def call(provider, prompt, temperature=0.3, max_tokens=900, timeout=120):
    """Return the model text. Rotates across multiple keys on 429/401/403; holds no key in errors."""
    if provider == "auto":
        text, _used, _m = call_dynamic(prompt, preferred=None, temperature=temperature, max_tokens=max_tokens,
                                       timeout=timeout, expand_all=True)
        return text
    if not available(provider):
        raise RuntimeError(f"no key for {provider}")
    keys, _src = _resolve_keys(provider, active_first=True)
    last_exc = None
    for idx, key in enumerate(keys):
        try:
            return _call_with_key(provider, key, prompt, temperature, max_tokens, timeout)
        except CloudError as exc:
            last_exc = exc
            if exc.code in (401, 403, 429) and idx + 1 < len(keys):
                continue
            raise
    raise last_exc or RuntimeError(f"no key for {provider}")


def call_dynamic(prompt, preferred=None, temperature=0.3, max_tokens=900, timeout=120,
                 expand_all=False, exclude=None):
    """Call the best live configured cloud provider, dynamically failing over to the next live one.

    Returns (text, provider_id, model_name). Raises CloudError / RuntimeError if all candidates fail.
    """
    candidates = family_candidates(preferred, expand_all=expand_all, exclude=exclude)
    if not candidates:
        raise CloudError("No live cloud provider keys are configured.", 401)
    last_exc = None
    tried = []
    for prov in candidates:
        tried.append(prov)
        try:
            text = call(prov, prompt, temperature=temperature, max_tokens=max_tokens, timeout=timeout)
            return text, prov, model_name(prov)
        except Exception as exc:
            last_exc = exc
            continue
    if isinstance(last_exc, CloudError):
        raise last_exc
    raise CloudError(f"{last_exc or 'All live cloud providers failed'} (tried {', '.join(tried)})",
                     getattr(last_exc, "code", None), getattr(last_exc, "network", False))


def probe(provider=None, timeout=12):
    """Actively test one provider (or all configured providers in parallel) to mark live/down + latency."""
    targets = [provider] if provider else all_available_providers()
    results = {}
    lock = threading.Lock()

    def _one(pid):
        if not available(pid):
            with lock:
                results[pid] = {"ok": False, "state": "nokey", "error": "No key configured"}
            return
        t0 = time.monotonic()
        try:
            old_waits = RETRY_WAITS
            # Use a tiny, fast liveness request (no long waits inside probe).
            call(pid, "Reply with OK.", temperature=0.0, max_tokens=8, timeout=timeout)
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            with lock:
                results[pid] = {"ok": True, "state": "live", "latency_ms": ms, "model": model_name(pid)}
        except Exception as exc:
            with lock:
                results[pid] = {"ok": False, "state": "down", "error": str(exc)[:180], "code": getattr(exc, "code", None)}

    threads = [threading.Thread(target=_one, args=(pid,), daemon=True) for pid in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout + 5)
    return {"results": results, **keys_view()}


def _entry_key(entry):
    if entry["provider"] == "auto":
        return "auto" if all_available_providers() else ""
    key, _src = _resolve_key(entry["provider"])
    return key


def _entry_model(entry):
    if entry["provider"] in ("gemini", "vertex", "auto"):
        return model_name(entry["provider"])
    cfg = _provider_cfg(entry["provider"])
    saved = str(cfg.get("model") or "").strip()
    if saved and entry["id"] not in ("cloud:qwen-coder-free", "cloud:kimi-k3", "cloud:claude-openrouter"):
        return saved.split(",")[0].strip()
    raw = os.environ.get(entry["model_env"], "").strip() if entry.get("model_env") else ""
    return raw.split(",")[0].strip() if raw else entry["default_model"]


def is_cloud_model(model_id):
    return isinstance(model_id, str) and model_id in _CLOUD_BY_ID


def context_window(model_id):
    entry = _CLOUD_BY_ID.get(str(model_id or ""))
    return int(entry["context_window"]) if entry else 65536


def picker_models():
    """Return cloud models for the UI picker. Never returns a key value."""
    on = enabled()
    return [
        {
            "id": m["id"],
            "provider": m["provider"],
            "label": m["label"],
            "model": _entry_model(m),
            "env": (m["env"] or ("",))[0],
            "free": m["free"],
            # Web-bridge models are login-based, not key-based: always show as ready (the bridge
            # reports the real login state separately via /api/browser/status).
            "ready": True if m.get("web") else bool(on and _entry_key(m)),
            "health": {"state": "live"} if m.get("web") else (health_info(m["provider"]) if m["provider"] != "auto" else {"state": "live" if live_providers() else "unknown"}),
            "context_window": m["context_window"],
        }
        for m in CLOUD_MODELS
    ]


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _clean_messages(messages):
    out = []
    for m in messages if isinstance(messages, list) else []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user")
        if role not in ("system", "user", "assistant"):
            role = "user"
        text = _text_of(m.get("content")).strip()
        if text:
            out.append({"role": role, "content": text})
    return out or [{"role": "user", "content": "Hello"}]


def _flatten_prompt(messages):
    parts = []
    for m in _clean_messages(messages):
        tag = "System" if m["role"] == "system" else ("Assistant" if m["role"] == "assistant" else "User")
        parts.append(f"{tag}:\n{m['content']}")
    return "\n\n".join(parts)



def _clean_tool_messages(messages):
    """Preserve system/user/assistant/tool roles and tool_calls for OpenAI-compatible tool loops."""
    out = []
    for m in messages if isinstance(messages, list) else []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user")
        if role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": str(m.get("tool_call_id") or "call_0"),
                "content": _text_of(m.get("content")),
            })
        elif role == "assistant" and isinstance(m.get("tool_calls"), list) and m.get("tool_calls"):
            entry = {"role": "assistant", "content": _text_of(m.get("content")) or "", "tool_calls": m["tool_calls"]}
            if isinstance(m.get("atlas_thinking_blocks"), list):  # signed Anthropic thinking: must go back unchanged
                entry["atlas_thinking_blocks"] = m["atlas_thinking_blocks"]
            out.append(entry)
        else:
            if role not in ("system", "user", "assistant"):
                role = "user"
            text = _text_of(m.get("content")).strip()
            if text:
                out.append({"role": role, "content": text})
    return out or [{"role": "user", "content": "Hello"}]


_GEMINI_TYPES = {"STRING", "NUMBER", "INTEGER", "BOOLEAN", "ARRAY", "OBJECT"}


def _gemini_type(schema):
    """The Gemini type of a JSON Schema node, or None when the node does not say."""
    raw = schema.get("type")
    for name in raw if isinstance(raw, list) else [raw]:
        if isinstance(name, str) and name.upper() in _GEMINI_TYPES:
            return name.upper()
    if isinstance(schema.get("properties"), dict):
        return "OBJECT"
    if isinstance(schema.get("items"), dict):
        return "ARRAY"
    return None


def _gemini_schema(schema, top=True):
    """Convert a JSON Schema to the subset Gemini functionDeclarations accept.

    Gemini answers HTTP 400 for the whole request when one tool breaks a rule, so each node
    is rebuilt from its type and only keeps what that type may carry:
    - type is one of _GEMINI_TYPES; the parameters of a tool (top level) are always OBJECT
    - properties and required only on OBJECT; required only names defined properties
    - items only on ARRAY, and every ARRAY has items
    - enum only on STRING, with non-empty text values
    - other keywords (additionalProperties, default, minimum, anyOf, ...) are dropped
    """
    if not isinstance(schema, dict):
        schema = {}
    description = schema.get("description")
    kind = "OBJECT" if top else _gemini_type(schema)
    if kind is None:
        # A union with no type of its own: use the first branch that is not null.
        for key in ("anyOf", "oneOf", "allOf"):
            branches = schema.get(key)
            for branch in branches if isinstance(branches, list) else []:
                if isinstance(branch, dict) and branch.get("type") != "null":
                    out = _gemini_schema(branch, top=False)
                    if isinstance(description, str) and description:
                        out.setdefault("description", description)
                    return out
        kind = "STRING"

    out = {"type": kind}
    if isinstance(description, str) and description:
        out["description"] = description
    if kind == "OBJECT":
        raw_props = schema.get("properties")
        props = {str(name): _gemini_schema(child, top=False)
                 for name, child in (raw_props.items() if isinstance(raw_props, dict) else ())
                 if isinstance(child, dict)}
        if props or top:
            out["properties"] = props
        raw_required = schema.get("required")
        required = [name for name in (raw_required if isinstance(raw_required, list) else [])
                    if isinstance(name, str) and name in props]
        if required:
            out["required"] = required
    elif kind == "ARRAY":
        out["items"] = _gemini_schema(schema.get("items"), top=False)
    elif kind == "STRING":
        raw_enum = schema.get("enum")
        enum = [value for value in (raw_enum if isinstance(raw_enum, list) else [])
                if isinstance(value, str) and value]
        if enum:
            out["enum"] = enum
    return out


def _gemini_tool_call(provider, key, messages, tools, temperature, max_tokens, timeout,
                      on_delta=None, on_reasoning=None, thoughts=False):
    """Run one Gemini/Vertex request with functionDeclarations and return (text, tool_calls, model, reasoning).
    With on_delta/on_reasoning the reply is streamed: answer text and thought parts go out live, on separate channels."""
    models = _google_models(provider)
    model = models[0] if models else GEMINI_MODEL
    url_env = "ATLAS_VERTEX_URL" if provider == "vertex" else "ATLAS_GEMINI_URL"
    default_url = _VERTEX_URL if provider == "vertex" else _GEMINI_URL
    url = _resolve_url(provider, url_env, default_url.format(model=model))

    sys_parts = []
    contents = []
    call_name_by_id = {}
    for m in _clean_tool_messages(messages):
        role = m["role"]
        if role == "system":
            sys_parts.append(m["content"])
        elif role == "assistant":
            parts = []
            if m.get("content"):
                parts.append({"text": m["content"]})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") if isinstance(tc, dict) else {}
                name = str((fn or {}).get("name") or "")
                raw_args = (fn or {}).get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args if isinstance(raw_args, dict) else {})
                except ValueError:
                    parsed_args = {}
                if tc.get("id") and name:
                    call_name_by_id[str(tc["id"])] = name
                if name:
                    part = {"functionCall": {"name": name, "args": parsed_args}}
                    sig = ((tc.get("extra_content") or {}).get("google") or {}).get("thought_signature")
                    if sig:  # Gemini checks this signature when thinking is on
                        part["thoughtSignature"] = sig
                    parts.append(part)
            if parts:
                contents.append({"role": "model", "parts": parts})
        elif role == "tool":
            fn_name = call_name_by_id.get(str(m.get("tool_call_id") or ""), "tool")
            contents.append({"role": "user", "parts": [{"functionResponse": {"name": fn_name, "response": {"result": m.get("content", "")}}}]})
        else:
            contents.append({"role": "user", "parts": [{"text": m["content"]}]})

    decls = []
    for t in tools or []:
        fn = (t or {}).get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and fn.get("name"):
            decls.append({
                "name": str(fn["name"]),
                "description": str(fn.get("description") or "")[:1000],
                "parameters": _gemini_schema(fn.get("parameters")),
            })

    cfg = _gemini_config(temperature, max_tokens, model, thoughts=thoughts)
    body = {"contents": contents or [{"role": "user", "parts": [{"text": "Hello"}]}], "generationConfig": cfg}
    if sys_parts:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(sys_parts)}]}
    if decls:
        body["tools"] = [{"functionDeclarations": decls}]

    t0 = time.monotonic()
    if callable(on_delta) or callable(on_reasoning):
        try:
            text, reasoning, parts, data = _gemini_stream(url, key, body, timeout, on_delta, on_reasoning)
        except CloudError as exc:
            record_failure(provider, exc.code, str(exc), exc.network, key)
            raise
        text = text.strip()
    else:
        try:
            data = _post(url, {"x-goog-api-key": key}, body, timeout)
        except CloudError as exc:
            if exc.code == 400 and "thinkingConfig" in cfg:
                cfg.pop("thinkingConfig")
                data = _post(url, {"x-goog-api-key": key}, body, timeout)
            else:
                record_failure(provider, exc.code, str(exc), exc.network, key)
                raise
        parts = (((data or {}).get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        parts = [p for p in parts if isinstance(p, dict)]
        text = "".join(str(p.get("text", "")) for p in parts if "text" in p and p.get("thought") is not True).strip()
        reasoning = "".join(str(p.get("text", "")) for p in parts if "text" in p and p.get("thought") is True)

    tool_calls = []
    for idx, p in enumerate(parts):
        if isinstance(p.get("functionCall"), dict):
            fc = p["functionCall"]
            call = {
                "id": f"call_gem_{int(time.time() * 1000)}_{idx}",
                "type": "function",
                "function": {"name": str(fc.get("name") or ""), "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False)},
            }
            if p.get("thoughtSignature"):  # sent back with the call on the next round
                call["extra_content"] = {"google": {"thought_signature": p["thoughtSignature"]}}
            tool_calls.append(call)
    if not text and not tool_calls:
        err = RuntimeError(f"{label(provider)} sent back no text" + _gemini_why(data))
        record_failure(provider, None, str(err), False, key)
        raise err
    record_success(provider, (time.monotonic() - t0) * 1000.0, model)
    return text, tool_calls, model, reasoning


def _anthropic_tool_messages(messages, keep_thinking=True):
    """Convert OpenAI-style tool messages into Anthropic messages + system string.
    Signed thinking blocks of a tool-call turn go back first and unchanged (the API checks the signature)."""
    sys_parts = []
    out = []
    for m in _clean_tool_messages(messages):
        role = m["role"]
        if role == "system":
            sys_parts.append(m["content"])
        elif role == "assistant" and m.get("tool_calls"):
            blocks = [b for b in (m.get("atlas_thinking_blocks") or []) if isinstance(b, dict)] if keep_thinking else []
            if m.get("content"):
                blocks.append({"type": "text", "text": m["content"]})
            for tc in m["tool_calls"]:
                fn = tc.get("function") if isinstance(tc, dict) else {}
                raw_args = (fn or {}).get("arguments") or "{}"
                try:
                    parsed = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args if isinstance(raw_args, dict) else {})
                except ValueError:
                    parsed = {}
                blocks.append({"type": "tool_use", "id": str(tc.get("id") or "call_0"), "name": str((fn or {}).get("name") or ""), "input": parsed})
            out.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            block = {"type": "tool_result", "tool_use_id": str(m.get("tool_call_id") or "call_0"), "content": m.get("content", "")}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        else:
            out.append({"role": role, "content": m["content"]})
    return "\n\n".join(sys_parts), out or [{"role": "user", "content": "Hello"}]


def machine_label(model_id):
    """The label chat_completion() returns for a picker model, known before the call (for a streamed reply's header)."""
    entry = _CLOUD_BY_ID.get(str(model_id or ""))
    if not entry or entry["provider"] == "auto":
        return "Cloud"
    return f"Cloud ({entry['provider'].upper()} · {_entry_model(entry)})"


def chat_completion(request, timeout=120, on_delta=None, on_reasoning=None):
    """Run a chat completion on a cloud model from the picker. Supports OpenAI-style tools/tool_calls.
    Returns (completion_dict, machine_label).

    With on_delta / on_reasoning the reply is streamed: answer text goes to on_delta(text) and native reasoning
    (Gemini thought parts, Anthropic thinking blocks, OpenAI-style reasoning deltas) to on_reasoning(text),
    the same two channels mcp_chat uses for local models. The returned message has the whole answer in
    "content" and the whole reasoning in "reasoning_content". "auto" without tools answers in one piece."""
    model_id = str((request or {}).get("model") or "")
    entry = _CLOUD_BY_ID.get(model_id)
    if not entry:
        raise CloudError(f"Unknown cloud model: {model_id}", 400)
    if entry.get("web"):
        # Web-subscription bridge: drive the user's logged-in browser session instead of an API.
        # No API key and no ATLAS_CLOUD_SWARM gate — the user picked this model explicitly.
        import browser_bridge
        return browser_bridge.chat_completion(
            request, entry, on_delta=on_delta, on_reasoning=on_reasoning, timeout=timeout)
    if not enabled():
        raise CloudError("Cloud models are turned off (ATLAS_CLOUD_SWARM=0).", 403)
    key = _entry_key(entry)
    if not key:
        env_hint = " or ".join(entry["env"])
        raise CloudError(f"No API key for {entry['label']}. Set {env_hint} or add it in Cloud Keys settings.", 401)
    temperature = float(request.get("temperature", 0.4))
    max_tokens = int(request.get("max_tokens") or 2048)
    if max_tokens < 64:
        max_tokens = 2048
    tools = request.get("tools") if isinstance(request.get("tools"), list) and request.get("tools") else None
    raw_messages = request.get("messages")
    messages = _clean_tool_messages(raw_messages) if tools or any(isinstance(m, dict) and (m.get("role") == "tool" or m.get("tool_calls")) for m in (raw_messages or [])) else _clean_messages(raw_messages)
    upstream_model = _entry_model(entry)
    used_provider = entry["provider"]
    tool_calls = []
    reasoning = ""
    thinking_blocks = []
    streaming = callable(on_delta) or callable(on_reasoning)
    think = callable(on_reasoning) and _thinking_wanted(request)  # only when someone shows the reasoning

    if entry["provider"] == "auto":
        if tools:
            for prov in live_providers():
                sub_entry = next((m for m in CLOUD_MODELS if m["provider"] == prov), None)
                if sub_entry:
                    return chat_completion({**request, "model": sub_entry["id"]}, timeout=timeout,
                                           on_delta=on_delta, on_reasoning=on_reasoning)
        text, used_provider, upstream_model = call_dynamic(
            _flatten_prompt(messages), preferred=None, temperature=temperature,
            max_tokens=max_tokens, timeout=timeout, expand_all=True)
    elif entry["provider"] in ("gemini", "vertex"):
        text = ""
        if tools:
            text, tool_calls, upstream_model, reasoning = _gemini_tool_call(
                entry["provider"], key, messages, tools, temperature, max_tokens, timeout,
                on_delta=on_delta, on_reasoning=on_reasoning, thoughts=think)
        elif streaming:
            sent = []

            def _tracked(callback):
                def forward(piece):
                    sent.append(1)
                    _emit(callback, piece)
                return forward

            try:
                text, _calls, upstream_model, reasoning = _gemini_tool_call(
                    entry["provider"], key, messages, None, temperature, max_tokens, timeout,
                    on_delta=_tracked(on_delta), on_reasoning=_tracked(on_reasoning), thoughts=think)
            except (CloudError, RuntimeError):
                if sent:  # part of the reply is already shown: a second try would repeat it
                    raise
                text = ""
        if not text and not tool_calls:
            # Dynamic Google switching: try preferred Google provider first, auto-switch to the other if live.
            # Also the fallback (one piece, no reasoning) when the stream could not start.
            text, used_provider, upstream_model = call_dynamic(
                _flatten_prompt(messages), preferred=entry["provider"], temperature=temperature,
                max_tokens=max_tokens, timeout=timeout, expand_all=False)
    elif entry["provider"] == "anthropic":
        ant_tools = [
            {"name": str(t["function"]["name"]),
             "description": str(t["function"].get("description") or "")[:1000],
             "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
            for t in tools or [] if isinstance(t, dict) and isinstance(t.get("function"), dict) and t["function"].get("name")
        ]
        # A history with tool blocks needs `tools`. The tool loop's text-only calls send none, so declare the
        # names from the history and let none be called.
        past_names = [] if ant_tools else list(dict.fromkeys(
            b["name"] for m in _anthropic_tool_messages(messages)[1] if isinstance(m["content"], list)
            for b in m["content"] if b.get("type") == "tool_use"))
        if past_names:
            ant_tools = [{"name": name, "description": "Used earlier in this chat. Not available now.",
                          "input_schema": {"type": "object"}} for name in past_names]
        if think and _ANTHROPIC_BUDGET_MODELS.search(upstream_model.lower()):
            # With a fixed thinking budget, every earlier tool-call turn must start with its signed thinking block.
            _sys, _msgs = _anthropic_tool_messages(messages, keep_thinking=not past_names)
            think = all(m["content"][0].get("type") in ("thinking", "redacted_thinking") for m in _msgs
                        if m["role"] == "assistant" and isinstance(m["content"], list) and m["content"])

        def _ask(k, with_thinking):
            # Signed thinking is tied to the `tools` it was made with: it stays out when these are stand-ins.
            sys_str, chat_msgs = _anthropic_tool_messages(messages, keep_thinking=with_thinking and not past_names)
            # _anthropic_payload leaves `temperature` out for the models that reject it (Opus 4.7 and later).
            payload = _anthropic_payload(upstream_model, max_tokens, temperature, chat_msgs)
            if with_thinking:
                payload["thinking"], payload["max_tokens"] = _anthropic_thinking(upstream_model, max_tokens)
                payload.pop("temperature", None)  # not allowed together with thinking
            if sys_str:
                payload["system"] = sys_str
            if ant_tools:
                payload["tools"] = ant_tools
            if past_names:
                payload["tool_choice"] = {"type": "none"}
            url = _resolve_url("anthropic", entry["url_env"], entry["default_url"])
            if streaming:
                return _anthropic_stream(url, k, payload, timeout, on_delta, on_reasoning)
            return (_post(url, {"x-api-key": k, "anthropic-version": "2023-06-01"}, payload, timeout) or {}).get("content") or []

        keys, _src = _resolve_keys("anthropic", active_first=True)
        blocks = []
        for idx, k in enumerate(keys or [key]):
            t0 = time.monotonic()
            try:
                try:
                    blocks = _ask(k, think)
                except CloudError as exc:
                    if not (think and exc.code == 400):
                        raise
                    think = False  # this model refuses the thinking settings: ask again without them
                    blocks = _ask(k, False)
                key = k
                break
            except CloudError as exc:
                record_failure("anthropic", exc.code, str(exc), exc.network, k)
                if exc.code in (401, 403, 429) and idx + 1 < len(keys):
                    continue
                raise
        blocks = [b for b in blocks if isinstance(b, dict)]
        text = "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text").strip()
        for b in blocks:
            if b.get("type") == "thinking":
                reasoning += str(b.get("thinking") or "")
                if b.get("signature"):
                    thinking_blocks.append({"type": "thinking", "thinking": str(b.get("thinking") or ""), "signature": b["signature"]})
            elif b.get("type") == "redacted_thinking":
                reasoning += REDACTED_NOTICE
                if b.get("data"):
                    thinking_blocks.append({"type": "redacted_thinking", "data": b["data"]})
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                tool_calls.append({
                    "id": str(b.get("id") or f"call_ant_{len(tool_calls)}"),
                    "type": "function",
                    "function": {"name": str(b.get("name") or ""), "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False)},
                })
        if not text and not tool_calls:
            record_failure("anthropic", None, "Anthropic sent back no text", False, key)
            raise RuntimeError(f"{entry['label']} sent back no text")
        record_success("anthropic", (time.monotonic() - t0) * 1000.0, upstream_model)
    else:
        keys, _src = _resolve_keys(entry["provider"], active_first=True)
        payload = {"model": upstream_model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = _tool_choice_for(upstream_model, request.get("tool_choice", "auto"))
        data, shown, one_piece = None, [], False

        def _tracked(callback):
            def forward(piece):
                shown.append(1)
                _emit(callback, piece)
            return forward

        for idx, k in enumerate(keys or [key]):
            t0 = time.monotonic()
            url = _resolve_url(entry["provider"], entry["url_env"], entry["default_url"])
            headers = {"Authorization": f"Bearer {k}"}
            try:
                if streaming:
                    try:
                        data = _openai_stream(url, headers, payload, timeout, _tracked(on_delta),
                                              _tracked(on_reasoning) if think else None)
                    except CloudError as exc:
                        if shown or exc.code != 400:
                            raise
                        data, one_piece = _post(url, headers, payload, timeout), True  # streaming was refused
                else:
                    data = _post(url, headers, payload, timeout)
                key = k
                break
            except CloudError as exc:
                record_failure(entry["provider"], exc.code, str(exc), exc.network, k)
                if not shown and exc.code in (401, 403, 429) and idx + 1 < len(keys):
                    continue  # never ask again once part of the reply is on screen
                raise
        msg = ((data or {}).get("choices") or [{}])[0].get("message") or {}
        text = str(msg.get("content") or "").strip()
        if think:
            reasoning = _openai_reasoning(msg)
            if reasoning and (one_piece or not streaming):
                _emit(on_reasoning, reasoning)
        raw_tcs = msg.get("tool_calls")
        if isinstance(raw_tcs, list):
            tool_calls = [tc for tc in raw_tcs if isinstance(tc, dict)]
        if not text and not tool_calls:
            record_failure(entry["provider"], None, "empty reply", False, key)
            raise RuntimeError(f"{entry['label']} sent back no text" + _openrouter_why(data))
        record_success(entry["provider"], (time.monotonic() - t0) * 1000.0, upstream_model)

    if not str(text or "").strip() and not tool_calls:
        # Every branch above checks this itself. Kept as the last stop, so thinking with no answer can
        # never leave here as a finished reply.
        raise RuntimeError(f"{entry['label']} sent back no text")
    prompt_est = max(1, sum(len(str(m.get("content") or "")) for m in messages) // 4)
    comp_est = max(1, (len(text) + len(json.dumps(tool_calls))) // 4)
    assistant_msg = {"role": "assistant", "content": text}
    if reasoning:
        assistant_msg["reasoning_content"] = reasoning
    if tool_calls:
        assistant_msg["tool_calls"] = tool_calls
        if thinking_blocks:  # the next tool round sends these back to Anthropic unchanged
            assistant_msg["atlas_thinking_blocks"] = thinking_blocks
    completion = {
        "id": f"cloud-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_id,
        "choices": [{"index": 0, "message": assistant_msg, "finish_reason": "tool_calls" if tool_calls else "stop"}],
        "usage": {"prompt_tokens": prompt_est, "completion_tokens": comp_est, "total_tokens": prompt_est + comp_est},
    }
    return completion, f"Cloud ({used_provider.upper()} · {upstream_model})"
