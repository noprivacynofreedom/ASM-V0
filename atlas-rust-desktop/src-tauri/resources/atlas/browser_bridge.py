"""Atlas web-subscription browser bridge.

Lets Atlas Chat talk to the user's *logged-in web subscriptions* (claude.ai first;
chatgpt.com and gemini.google.com slot in later) without API keys, by driving a single
persistent Playwright (async) Firefox that keeps the user's cookies/profile on disk.

Design (see HANDOFF-WEB-BRIDGE.md):
  * ONE persistent browser context. Firefox by default; ATLAS_WEB_BRIDGE_BROWSER=chrome,
    msedge or chromium picks another. There is no silent fallback to a different browser.
    Profile under ATLAS_WEB_BRIDGE_PROFILE (default: ATLAS_DATA_DIR/web_browser_profile_firefox,
    or web_browser_profile for the Chromium kinds; else the same names in <this folder>/data). Separate from browser_mcp.py's agentic profile so the two never
    fight over the same profile lock.
  * One long-lived tab per provider, so switching providers inside one Atlas thread
    is instant and never reloads the other provider.
  * Responses are read from the NETWORK STREAM, not the DOM: an init script tees
    ``window.fetch`` and forwards the raw streamed bytes to Python
    through an exposed binding. Only POST fetch replies are read. Sending the prompt still fills the
    composer (you cannot inject a prompt without a text box) — but the ANSWER text is
    taken entirely from the intercepted stream.
  * The async browser lives on its own event-loop thread; the server's worker threads
    call the sync ``chat_completion`` / ``login`` / ``status`` wrappers, which marshal
    onto that loop with ``run_coroutine_threadsafe``.

Streaming contract mirrors ``cloud_llm.chat_completion``:
    chat_completion(request, entry, on_delta=..., on_reasoning=...) -> (completion, machine)
so server.py's existing cloud chat path (``_cascade_cloud_chat`` -> SSE) renders web
answers natively with full markdown / code blocks and zero index.html changes.

CLI (first-time setup, run while Atlas is NOT running so the profile is free):
    python browser_bridge.py --login            # open all providers, headed, to sign in
    python browser_bridge.py --login claude      # just Claude
    python browser_bridge.py --status            # print login state for each provider
    python browser_bridge.py --selftest          # parse framing with a fake stream (no browser)
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import concurrent.futures
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent

# --- provider id used in the Atlas model picker -> this module's internal key ---
# cloud_llm.CLOUD_MODELS entries carry provider "web_claude" / "web_chatgpt" / "web_gemini".
PROVIDER_FROM_CLOUD = {
    "web_claude": "claude",
    "web_chatgpt": "chatgpt",
    "web_gemini": "gemini",
}

DEFAULT_TIMEOUT = 180.0            # whole-answer ceiling (s)
FIRST_TOKEN_TIMEOUT = 75.0        # no first token by here -> likely a login / CAPTCHA wall
COMPOSER_TIMEOUT_MS = 20000        # how long to wait for the composer before calling it a wall


class WebBridgeError(RuntimeError):
    """Raised for a web-provider problem. ``code`` 409 == needs manual login/CAPTCHA.

    409 is deliberately OUTSIDE cloud_llm's fallback set (401/402/403/429/5xx) so
    _cascade_cloud_chat surfaces the message to the UI instead of silently retrying
    on a local model."""

    def __init__(self, message, code=424, needs_login=False):
        super().__init__(message)
        # 424/409 are outside cloud_llm's fallback set (401/402/403/429/5xx), so an explicit
        # web:provider pick never silently falls back to an API model on a browser error.
        self.code = 409 if needs_login else code
        self.needs_login = needs_login
        self.network = False


# ----------------------------------------------------------------------------- #
# Provider definitions. Add chatgpt / gemini here once their framing is verified. #
# ----------------------------------------------------------------------------- #
def _claude_parse(obj, state=None):
    """Return the INCREMENTAL answer text in one Claude SSE ``data:`` object (old + new framing)."""
    if not isinstance(obj, dict):
        return ""
    # Newer web framing: content_block_delta -> delta.text ; older: {"completion": "..."}
    delta = obj.get("delta")
    if isinstance(delta, dict):
        if delta.get("type") in ("text_delta", "text") and isinstance(delta.get("text"), str):
            return delta["text"]
        if isinstance(delta.get("text"), str):
            return delta["text"]
    if isinstance(obj.get("completion"), str):
        return obj["completion"]
    # Defensive: OpenAI-ish shape, should Claude's web transport ever change.
    try:
        c = obj["choices"][0]["delta"]["content"]
        return c if isinstance(c, str) else ""
    except (KeyError, IndexError, TypeError):
        return ""


def _claude_is_done(obj):
    return isinstance(obj, dict) and obj.get("type") == "message_stop"


# --- ChatGPT (chatgpt.com) ------------------------------------------------- #
# /backend-api/conversation streams SSE. Two framings coexist:
#   * full-message: {"message": {"content": {"parts": ["<cumulative text>"]}}}
#   * JSON-patch delta: {"o":"append","p":"/message/content/parts/0","v":"<token>"},
#     bare {"v":"<token>"} (append implied), or {"o":"patch","v":[ ...append ops... ]}.
# We keep the running text in state and return only the new tail each call.
def _chatgpt_full_from_message(msg):
    try:
        parts = msg["content"]["parts"]
    except (KeyError, TypeError):
        return None
    if isinstance(parts, list) and parts and isinstance(parts[0], str):
        return parts[0]
    return None


def _chatgpt_parse(obj, state):
    if not isinstance(obj, dict):
        return ""
    cur = state.get("text", "")
    newfull = None
    if isinstance(obj.get("message"), dict):
        newfull = _chatgpt_full_from_message(obj["message"])
    if newfull is None and isinstance(obj.get("v"), dict) and isinstance(obj["v"].get("message"), dict):
        newfull = _chatgpt_full_from_message(obj["v"]["message"])
    if newfull is None:
        o, p, v = obj.get("o"), obj.get("p"), obj.get("v")
        ends_parts0 = p in (None, "", "/message/content/parts/0") or (isinstance(p, str) and p.endswith("/parts/0"))
        if isinstance(v, str) and o in (None, "append") and ends_parts0:
            newfull = cur + v
        elif o == "patch" and isinstance(v, list):
            t = cur
            for patch in v:
                if (isinstance(patch, dict) and patch.get("o") == "append"
                        and isinstance(patch.get("v"), str) and str(patch.get("p") or "").endswith("/parts/0")):
                    t += patch["v"]
            newfull = t if t != cur else None
    if newfull is None:
        return ""
    delta = newfull[len(cur):] if newfull.startswith(cur) else newfull
    state["text"] = newfull
    return delta


def _chatgpt_is_done(obj):
    if not isinstance(obj, dict):
        return False
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
    status = (msg or {}).get("status")
    return obj.get("type") == "message_stream_complete" or status == "finished_successfully"


# --- Gemini (gemini.google.com) -------------------------------------------- #
# StreamGenerate/batchexecute is NOT SSE: the body is length-prefixed lines, each a JSON
# array [["wrb.fr","<rpcid>","<json-string>", ...]]. The <json-string> parses to a deeply
# nested array whose candidate text lives (historically) at data[4][0][1][0]. Each chunk is
# CUMULATIVE, so we rescan the whole buffer and return the longest text found so far.
# This is the most fragile provider — the extraction is isolated here on purpose.
def _gemini_text_from(data):
    try:
        t = data[4][0][1][0]
        if isinstance(t, str) and t:
            return t
    except (IndexError, TypeError, KeyError):
        pass
    found = []

    def walk(x, depth=0):
        if depth > 14:
            return
        if isinstance(x, str):
            found.append(x)
        elif isinstance(x, list):
            for i in x:
                walk(i, depth + 1)
    try:
        walk(data[4])
    except (IndexError, TypeError):
        walk(data)
    return max(found, key=len) if found else ""


def _gemini_extract(buf, state):
    """Return the full cumulative answer text seen in the batchexecute buffer so far."""
    best = ""
    for line in buf.splitlines():
        line = line.strip()
        if not line.startswith('[["wrb.fr'):
            continue
        try:
            outer = json.loads(line)
            payload = outer[0][2]
            data = json.loads(payload) if payload else None
        except (ValueError, IndexError, TypeError):
            continue
        if data is None:
            continue
        txt = _gemini_text_from(data)
        if txt and len(txt) >= len(best):
            best = txt
    return best


PROVIDERS = {
    "claude": {
        "label": "Web Claude (claude.ai)",
        "new_url": "https://claude.ai/new",
        "home_url": "https://claude.ai/",
        # Only a POST whose path ends with one of these is the completion stream to capture.
        "stream_path_suffixes": ("/completion",),
        # The message composer (ProseMirror contenteditable, with fallbacks).
        "composer_selectors": (
            'div[contenteditable="true"]',
            '[data-testid="chat-input"]',
            'div.ProseMirror',
            'textarea',
        ),
        # If the page URL matches this, the user is logged out.
        "login_url_contains": ("/login", "/magic-link", "accounts.google.com", "console.anthropic"),
        "wire": "sse",
        "parse": _claude_parse,
        "is_done": _claude_is_done,
    },
    "chatgpt": {
        "label": "Web ChatGPT (chatgpt.com)",
        "new_url": "https://chatgpt.com/",
        "home_url": "https://chatgpt.com/",
        "stream_path_suffixes": ("/backend-api/conversation", "/backend-api/f/conversation"),
        "composer_selectors": (
            '#prompt-textarea',
            'div[contenteditable="true"]',
            'textarea[data-testid="prompt-textarea"]',
            'textarea',
        ),
        "login_url_contains": ("auth.openai.com", "/auth/login", "accounts.google.com", "login.live.com", "/login"),
        "wire": "sse",
        "parse": _chatgpt_parse,
        "is_done": _chatgpt_is_done,
    },
    "gemini": {
        "label": "Web Gemini (gemini.google.com)",
        "new_url": "https://gemini.google.com/app",
        "home_url": "https://gemini.google.com/app",
        "stream_path_suffixes": ("/StreamGenerate",),   # batchexecute is also background traffic
        "composer_selectors": (
            'div.ql-editor[contenteditable="true"]',
            'rich-textarea div[contenteditable="true"]',
            'div[contenteditable="true"]',
            'textarea',
        ),
        "login_url_contains": ("accounts.google.com", "/signin", "ServiceLogin"),
        "wire": "raw",                 # batchexecute: not SSE
        "parse_raw": _gemini_extract,
    },
}


# JS injected into every page: tee POST fetch bodies to Python. (EventSource can only GET, so it is not hooked.)
# Matching is done on the Python side; here we forward every streamed body whose URL
# looks like an API call, tagged with the URL so the handler can filter per provider.
_INIT_SCRIPT = r"""
(() => {
  if (window.__atlasTeeInstalled) return;
  window.__atlasTeeInstalled = true;
  const looksApi = (u) => typeof u === 'string' && (u.indexOf('/completion') >= 0
      || u.indexOf('/chat_conversations/') >= 0
      || u.indexOf('/backend-api/') >= 0
      || u.indexOf('/conversation') >= 0
      || u.indexOf('batchexecute') >= 0
      || u.indexOf('StreamGenerate') >= 0);
  let seq = 0;
  const newId = () => Math.random().toString(36).slice(2) + ':' + (++seq);
  const send = (url, id, chunk, done, failed) => {
    try { if (window.__atlasBridgeChunk) window.__atlasBridgeChunk({url, id, chunk, done, failed}); } catch (e) {}
  };
  const origFetch = window.fetch;
  window.fetch = async function (...args) {
    const res = await origFetch.apply(this, args);
    try {
      const method = String((args[1] && args[1].method) || (args[0] && args[0].method) || 'GET').toUpperCase();
      let url = args[0];
      if (url && typeof url === 'object' && url.url) url = url.url;
      if (method === 'POST' && looksApi(url) && res && res.body && typeof res.clone === 'function') {
        const reader = res.clone().body.getReader();
        const id = newId();
        const dec = new TextDecoder();
        (async () => {
          try {
            for (;;) {
              const { done, value } = await reader.read();
              if (done) { send(url, id, '', true); break; }
              send(url, id, dec.decode(value, { stream: true }), false);
            }
          } catch (e) { send(url, id, '', true, true); }
        })();
      }
    } catch (e) {}
    return res;
  };
})();
"""


def _is_completion_url(cfg, url):
    """Match the path's end, so a conversation list or a single-conversation request never matches."""
    return urlsplit(url).path.rstrip("/").endswith(cfg["stream_path_suffixes"])


class _Capture:
    """One in-flight answer capture for a provider tab."""

    def __init__(self, provider_cfg, emit):
        self.cfg = provider_cfg
        self.emit = emit
        self.raw = provider_cfg.get("wire") == "raw"
        self.bufs = {}           # stream id -> line buffer (sse) / whole body (raw)
        self.owner = None        # stream id that produced the answer; others are then ignored
        self.sid = ""            # stream being parsed right now
        self.text = ""           # full answer so far
        self.state = {}          # per-provider parser state (cumulative text, etc.)
        self.started = False
        self.done = asyncio.Event()
        self.error = None

    def _emit(self, piece):
        if not piece or self.error:
            return
        self.owner = self.sid
        self.started = True
        self.text += piece
        try:
            self.emit(piece)
        except Exception as exc:  # the server raises here when the user presses Stop
            self.fail(exc)

    def fail(self, exc):
        self.error = exc
        self.started = True
        self.done.set()

    def feed(self, chunk, stream_done, sid="", failed=False):
        if self.error or (self.owner is not None and sid != self.owner):
            return
        self.sid = sid
        buf = self.bufs.get(sid, "") + (chunk or "")
        if self.raw:
            # Non-SSE (Gemini batchexecute): rescan the whole body, emit the newly grown tail.
            if chunk:
                full = self.cfg["parse_raw"](buf, self.state)
                if full and len(full) > len(self.text):
                    self._emit(full[len(self.text):])
        else:
            # Process complete lines; keep the trailing partial.
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                self._line(line.strip())
            if stream_done and buf.strip():
                self._line(buf.strip())
                buf = ""
        self.bufs[sid] = buf
        if stream_done and self.owner == sid:   # another stream ending does not end the answer
            if failed and not self.done.is_set():   # broke before the provider's completion marker
                self.fail(WebBridgeError("The reply stream broke before it finished."))
            self.done.set()

    def _line(self, line):
        if not line or not line.startswith("data:"):
            return
        payload = line[5:].strip()
        if payload in ("[DONE]", ""):
            if payload == "[DONE]" and self.owner == self.sid:
                self.done.set()
            return
        try:
            obj = json.loads(payload)
        except ValueError:
            return
        self._emit(self.cfg["parse"](obj, self.state))
        if self.cfg.get("is_done") and self.owner == self.sid and self.cfg["is_done"](obj):
            self.done.set()


def _env_headed():
    v = str(os.environ.get("ATLAS_WEB_BRIDGE_HEADED", "")).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    # Hidden by default: sign-in is now a cookie import from the user's own browser (never the
    # bridge browser), so the bridge only streams an already-authenticated session and needs no
    # window. Set ATLAS_WEB_BRIDGE_HEADED=1 if a provider ever blocks the headless browser.
    return False


class _Manager:
    """Owns the asyncio loop thread and the single persistent browser context."""

    def __init__(self):
        self._loop = None
        self._thread = None
        self._ctx = None
        self._pw = None
        self._pages = {}                 # provider -> Page
        self._captures = {}              # provider -> _Capture (active request)
        self._headed = _env_headed()
        self._lock = threading.Lock()
        self._last_error = {}            # provider -> str
        self._init_lock = asyncio.Lock()
        self._turn_locks = {}            # provider -> asyncio.Lock (one turn per tab)
        self._stale = []                 # tabs that failed to close: retried, never reused

    # ---- loop plumbing ----
    def _ensure_loop(self):
        with self._lock:
            if self._loop and self._loop.is_running():
                return
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._loop.run_forever, name="atlas-web-bridge", daemon=True)
            self._thread.start()

    def _call(self, coro, timeout):
        self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()                 # stop the browser work too, not only the wait
            raise WebBridgeError(f"Web bridge timed out after {timeout:.0f}s.") from None

    def _turn_lock(self, provider):
        return self._turn_locks.setdefault(provider, asyncio.Lock())

    def _on_context_closed(self, ctx):
        """The user closed the browser, or it crashed: forget it so the next call relaunches."""
        if self._ctx is not ctx:
            return
        self._ctx = None
        self._pages.clear()
        for cap in list(self._captures.values()):
            cap.fail(WebBridgeError("The bridge browser was closed."))

    # ---- browser lifecycle (async, on the loop) ----
    async def _ensure_context(self, headed):
        async with self._init_lock:
            await self._launch_context(headed)

    async def _launch_context(self, headed):
        import cloud_llm
        if cloud_llm.egress_required():   # this browser does not use ATLAS_CLOUD_PROXY: it would skip the tunnel
            raise WebBridgeError("Web models are blocked while ATLAS_CLOUD_PROXY_REQUIRED is on.")
        if headed is None:                     # a chat turn: keep whatever mode is current now
            headed = self._headed
        if self._ctx is not None and self._headed == headed:
            return
        if self._ctx is not None and any(lock.locked() for lock in self._turn_locks.values()):
            raise WebBridgeError("A web reply is still running. Try the login again when it ends.")
        if self._ctx is not None or self._pw is not None:
            await self._close_async()          # mode changed or browser gone: relaunch
        browser = browser_name()              # a bad name is refused before Playwright starts
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise WebBridgeError(
                f"Playwright is not installed. Run:  pip install playwright && playwright install {browser}",
                code=424) from exc
        self._pw = await async_playwright().start()
        profile = profile_dir()
        profile.mkdir(parents=True, exist_ok=True)
        kwargs = {"headless": not headed, "viewport": {"width": 1280, "height": 900}, "accept_downloads": False}
        engine = self._pw.firefox if browser == "firefox" else self._pw.chromium
        if browser in ("chrome", "msedge"):
            kwargs["channel"] = browser
        try:
            ctx = await engine.launch_persistent_context(str(profile), **kwargs)
        except Exception as exc:
            # Never try another browser: the user would not know which one holds their logins.
            raise WebBridgeError(
                f"Could not start {browser} for the web bridge ({exc}). If it is not installed, run:  "
                f"python -m playwright install {browser}  (use the Python that ships with Atlas). If Atlas is "
                "already running, use the in-app login button: only one browser can open the profile.",
                code=424) from exc
        await ctx.add_init_script(_INIT_SCRIPT)
        await ctx.expose_binding("__atlasBridgeChunk", self._on_binding)
        ctx.on("close", lambda *_: self._on_context_closed(ctx))
        self._headed = headed
        self._ctx = ctx                    # published only once it is fully set up

    async def _on_binding(self, source, data):
        """Fan a streamed chunk from any page to that page's active capture.

        Playwright (Python) passes ``source`` as a dict {context, page, frame}."""
        page = source.get("page") if isinstance(source, dict) else getattr(source, "page", None)
        provider = next((prov for prov, pg in self._pages.items() if pg is page), None)
        cap = self._captures.get(provider)
        if cap is None or not isinstance(data, dict):
            return
        url = str(data.get("url") or "")
        if not _is_completion_url(cap.cfg, url):
            return
        cap.feed(str(data.get("chunk") or ""), bool(data.get("done")), str(data.get("id") or ""),
                 bool(data.get("failed")))

    async def _page_for(self, provider):
        pg = self._pages.get(provider)
        if pg is not None and not pg.is_closed():
            return pg
        pg = await self._ctx.new_page()
        self._pages[provider] = pg
        return pg

    async def _close_async(self):
        for fn in (self._ctx.close if self._ctx else None, self._pw.stop if self._pw else None):
            if fn:
                try:
                    await fn()
                except Exception:
                    pass
        self._ctx = self._pw = None
        self._pages.clear()
        self._stale.clear()              # closing the context closed every tab

    # ---- high-level ops ----
    async def _check_login(self, provider, page):
        cfg = PROVIDERS[provider]
        url = (page.url or "").lower()
        if any(s in url for s in cfg["login_url_contains"]):
            return False
        # Logged in only if a composer appears within the wait window. One wait for all the
        # selectors together: one wait per selector kept the user waiting 4 x 20 s with no word.
        try:
            await page.wait_for_selector(", ".join(cfg["composer_selectors"]),
                                         timeout=COMPOSER_TIMEOUT_MS, state="visible")
            return True
        except Exception:
            return False

    @staticmethod
    async def _wall_hint(page):
        """What the hidden browser shows, so a wall (CAPTCHA, sign-in) can be named. Title and host only."""
        try:
            title = " ".join(str(await page.title()).split())[:80]
            host = urlsplit(page.url or "").hostname or ""
        except Exception:
            return ""
        return f" The hidden browser shows \"{title}\" on {host}." if title or host else ""

    async def _close_stale(self):
        for page in list(self._stale):
            try:
                await page.close()
                self._stale.remove(page)
            except Exception as exc:   # keep the original error; retry on the next turn
                print(f"[web-bridge] could not close a stopped tab: {exc}", file=sys.stderr)

    async def _looks_logged_in(self, provider, page):
        """Instant check for status(): no waiting, so it fits the status deadline."""
        cfg = PROVIDERS[provider]
        if any(s in (page.url or "").lower() for s in cfg["login_url_contains"]):
            return False
        for sel in cfg["composer_selectors"]:
            if await page.is_visible(sel):
                return True
        return False

    async def _run_chat(self, provider, prompt, emit, timeout):
        deadline = asyncio.get_running_loop().time() + timeout
        async with self._turn_lock(provider):
            try:
                return await self._turn(provider, prompt, emit, deadline)
            except BaseException:
                # Stop, timeout or failure mid-reply: closing the tab ends the reply in the browser.
                if self._captures.pop(provider, None) is not None:
                    page = self._pages.pop(provider, None)
                    if page is not None:
                        self._stale.append(page)
                        await self._close_stale()
                raise
            finally:
                self._captures.pop(provider, None)

    async def _turn(self, provider, prompt, emit, deadline):
        cfg = PROVIDERS[provider]
        await self._ensure_context(None)
        page = await self._page_for(provider)
        # Fresh conversation each turn: Atlas owns the thread, so the flattened transcript
        # fully preserves context (including across provider switches). Robust and stateless.
        try:
            await page.goto(cfg["new_url"], wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            raise WebBridgeError(f"{cfg['label']}: could not open {cfg['new_url']} ({exc}).", code=424)

        if not await self._check_login(provider, page):
            self._last_error[provider] = "needs login"
            raise WebBridgeError(
                f"{cfg['label']} is not logged in (or hit a CAPTCHA/verification wall)."
                f"{await self._wall_hint(page)} Type /weblogin {provider} in the chat. "
                "It copies your sign-in from Firefox, or opens Firefox so you sign in there. "
                "Then send your message again.",
                needs_login=True)

        await self._close_stale()

        composer = None
        for sel in cfg["composer_selectors"]:
            loc = page.locator(sel).first
            try:
                await loc.wait_for(state="visible", timeout=4000)
                composer = loc
                break
            except Exception:
                continue
        if composer is None:
            raise WebBridgeError(f"{cfg['label']}: message box not found (the site layout may have changed)."
                                 f"{await self._wall_hint(page)}", needs_login=True)

        cap = _Capture(cfg, emit)
        self._captures[provider] = cap
        now = asyncio.get_running_loop().time
        await composer.click()
        await page.keyboard.insert_text(prompt)   # insert_text keeps newlines from submitting
        await page.keyboard.press("Enter")
        # Wait for first token, then for completion, both inside the one deadline.
        try:
            await asyncio.wait_for(_until(lambda: cap.started),
                                   timeout=max(0.0, min(FIRST_TOKEN_TIMEOUT, deadline - now())))
        except asyncio.TimeoutError:
            raise WebBridgeError(
                f"{cfg['label']}: no response started in time "
                f"(likely a login or CAPTCHA wall).{await self._wall_hint(page)} "
                f"Type /weblogin {provider} in the chat, then send your message again.",
                needs_login=True)
        try:
            await asyncio.wait_for(cap.done.wait(), timeout=max(0.0, deadline - now()))
        except asyncio.TimeoutError:
            # The text so far is already on screen. Raising closes the tab, so the browser stops too.
            raise WebBridgeError(f"{cfg['label']}: the reply did not finish in time, so it is incomplete.")
        if cap.error:
            raise cap.error
        self._last_error.pop(provider, None)
        return cap.text

    async def _login(self, providers, cookies_by_provider=None):
        # A cookie import needs no visible window: the bridge browser is never shown for sign-in
        # (its docstring promise). It runs in the normal mode (_env_headed, hidden by default);
        # a hands-on sign-in happens in the user's real browser via _open_signin(), never here.
        await self._ensure_context(_env_headed())
        out = {}
        for provider in providers:
            cfg = PROVIDERS[provider]
            cookies = (cookies_by_provider or {}).get(provider)
            async with self._turn_lock(provider):   # never change the sign-in or the tab mid-reply
                if cookies:                         # cookies imported from the user's real browser
                    try:
                        await self._ctx.add_cookies(cookies)
                    except Exception:
                        # No exception text: the browser's message can contain a cookie value.
                        raise WebBridgeError("The bridge browser refused the imported cookies. Sign in by hand.") from None
                page = await self._page_for(provider)
                try:
                    await page.goto(cfg["home_url"], wait_until="domcontentloaded", timeout=30000)
                    # Say whether the site took the sign-in. Cookies it refuses (expired, or a CAPTCHA
                    # wall for the hidden browser) must not read as "you can send your message now".
                    out[provider] = {"opened": True, "url": page.url,
                                     "logged_in": await self._check_login(provider, page)}
                except Exception as exc:
                    out[provider] = {"opened": False, "error": str(exc)}
        return out

    async def _status(self):
        out = {}
        for provider in PROVIDERS:
            page = self._pages.get(provider)
            if self._ctx is None or page is None or page.is_closed():
                out[provider] = {"logged_in": None, "open": False,
                                 "last_error": self._last_error.get(provider)}
                continue
            logged = await self._looks_logged_in(provider, page)
            out[provider] = {"logged_in": bool(logged), "open": True, "url": page.url,
                             "busy": provider in self._captures,
                             "last_error": self._last_error.get(provider)}
        return out


async def _until(pred, interval=0.05):
    while not pred():
        await asyncio.sleep(interval)


MANAGER = _Manager()


# --------------------------------------------------------------------------- #
# Sync public API (called from server worker threads).                        #
# --------------------------------------------------------------------------- #
def chat_completion(request, entry, on_delta=None, on_reasoning=None, timeout=DEFAULT_TIMEOUT):
    """Run one web-provider turn. Returns (completion_dict, machine_label) like cloud_llm.chat_completion."""
    provider = PROVIDER_FROM_CLOUD.get(str((entry or {}).get("provider") or ""))
    if provider not in PROVIDERS:
        raise WebBridgeError(f"Web provider not enabled yet: {(entry or {}).get('provider')}", code=400)
    prompt = _flatten(request.get("messages"))
    if not prompt.strip():
        raise WebBridgeError("Empty message.", code=400)
    emit = on_delta if callable(on_delta) else (lambda _p: None)
    text = MANAGER._call(MANAGER._run_chat(provider, prompt, emit, timeout), timeout=timeout + 5)
    if not str(text or "").strip():   # never hand the page a blank reply that ends as "0 tokens"
        raise WebBridgeError(f"{PROVIDERS[provider]['label']} answered with no text. The site may have "
                             f"changed, or it showed a check. Type /weblogin {provider}, then try again.")
    completion = {
        "id": f"webchat-{int(time.time())}",
        "object": "chat.completion",
        "model": str(request.get("model") or ""),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
    return completion, PROVIDERS[provider]["label"]


def login(provider=None, timeout=120.0, signin=False):
    """Sign in to web models WITHOUT ever showing the automated bridge browser for sign-in.

    The automated browser trips providers' "this browser or app may not be secure" wall
    (Google especially), so sign-in happens in the user's own trusted browser instead:

      * Import the provider's session cookies from the user's real browser (Firefox is
        read directly; Chrome/Brave/Edge are best-effort) and inject them into the bridge.
      * When no session is found yet (or signin=True to force a fresh sign-in), open Firefox
        (else the default browser) at the provider's page so they sign in there, then re-run.
        Nothing sends the sign-in back by itself: the re-run copies it.

    NOTE on proxies: the bridge browser connects directly (no ATLAS_CLOUD_PROXY / mitmproxy),
    so a "not secure" message here is automation detection, not a TLS/CA-trust failure. If the
    bridge is ever put behind a TLS-intercepting proxy, pass ignore_https_errors / import the
    proxy root CA in _launch_context instead."""
    providers = [PROVIDER_FROM_CLOUD.get(provider, provider)] if provider else list(PROVIDERS)
    providers = [p for p in providers if p in PROVIDERS]
    if not providers:
        raise WebBridgeError(f"Unknown provider: {provider}", code=400)
    out = {}
    pending = {}                                   # provider -> cookies to inject
    for p in providers:
        cookies = [] if signin else session_cookies(p)   # read before any browser opens
        if cookies:
            pending[p] = cookies
        else:
            out[p] = _needs_signin(p)
    if pending:
        res = MANAGER._call(MANAGER._login(list(pending), pending), timeout=timeout)
        for p, info in res.items():
            if info.get("opened") and info.get("logged_in") is False:
                # The site did not accept the imported sign-in: send the user to their own browser.
                out[p] = _needs_signin(p, refused=True)
                continue
            info["cookies_copied"] = len(pending.get(p, []))
            out[p] = info
    return out


def _find_firefox():
    """Path of the installed Firefox, or None."""
    found = shutil.which("firefox")
    if found:
        return found
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(variable)
        if root:
            path = Path(root) / "Mozilla Firefox" / "firefox.exe"
            if path.is_file():
                return str(path)
    return None


def _open_signin(provider):
    """Open a real, non-automated browser (no 'browser not secure') at the provider's page.

    Firefox first, even when it is not the default: it is the browser whose sign-in Atlas can copy
    back (current Chrome, Edge and Brave app-bound their cookies). Returns True on launch."""
    url = PROVIDERS[provider]["home_url"]
    try:
        firefox = _find_firefox()
        if firefox:
            subprocess.Popen([firefox, url])
            return True
        return bool(webbrowser.open(url, new=1, autoraise=True))
    except Exception:
        return False


def _needs_signin(provider, refused=False):
    """The login() entry of a provider with no usable sign-in, with the words the chat shows."""
    url = PROVIDERS[provider]["home_url"]
    name = PROVIDERS[provider]["label"]
    firefox = _find_firefox()
    opened = _open_signin(provider)
    parts = [f"{name}: the site did not accept the copied sign-in." if refused
             else f"{name}: no sign-in that Atlas can copy was found.",
             "The sign-in does not come back by itself."]
    if firefox:
        first = "Firefox opened. Sign in there" if opened else f"Open {url} in Firefox and sign in"
        parts.append(f"{first} (normal window, not private), then type /weblogin {provider} again "
                     "so Atlas can copy it.")
    else:
        parts.append("Atlas can only copy a sign-in from Firefox, and Firefox was not found on this PC. "
                     "Chrome, Edge and Brave encrypt their cookies, so signing in there usually does not "
                     f"reach Atlas. Install Firefox, sign in at {url}, then type /weblogin {provider}.")
    return {"opened": False, "needs_signin": True, "signin_opened": opened, "login_url": url,
            "message": " ".join(parts)}


# --------------------------------------------------------------------------- #
# Opt-in copy of cookies from the user's own Firefox.                         #
# --------------------------------------------------------------------------- #
# Gemini needs the google.com account session, which is broader than a single site: importing it
# brings in the whole Google account. Enabled by request.
COOKIE_DOMAINS = {
    "claude": ("claude.ai",),
    "chatgpt": ("chatgpt.com", "openai.com"),
    "gemini": ("google.com",),
}


def _last_used(db):
    wal = db.with_name(db.name + "-wal")
    return max(path.stat().st_mtime for path in (db, wal) if path.exists())


def firefox_cookies(provider):
    """Return one provider's cookies from the Firefox profile used last, in Playwright's shape.

    The query selects only that provider's domains. Cookie values are never logged."""
    name = PROVIDER_FROM_CLOUD.get(provider, provider)
    domains = COOKIE_DOMAINS.get(name)
    if not domains:
        raise WebBridgeError("Cookie import works for claude, chatgpt or gemini, one at a time. "
                             "Example: /weblogin claude", code=400)
    profiles = Path(os.environ.get("APPDATA", "")) / "Mozilla" / "Firefox" / "Profiles"
    databases = list(profiles.glob("*/cookies.sqlite"))
    if not databases:
        raise WebBridgeError("No Firefox profile with cookies was found on this PC.")
    source = max(databases, key=_last_used)

    where, values = [], []
    for domain in domains:
        where.append("host = ? OR host = ? OR host LIKE ?")
        values += [domain, "." + domain, "%." + domain]
    query = ("SELECT name, value, host, path, expiry, isSecure, isHttpOnly, sameSite FROM moz_cookies "
             f"WHERE originAttributes = '' AND ({' OR '.join(where)})")   # '' = no container tab
    try:
        # A running Firefox locks its database, so read a short-lived copy.
        with tempfile.TemporaryDirectory(prefix="atlas_cookies_") as folder:
            copy = Path(folder) / source.name
            shutil.copy2(source, copy)
            wal = source.with_name(source.name + "-wal")     # holds the newest cookies
            if wal.exists():
                shutil.copy2(wal, copy.with_name(wal.name))
            with contextlib.closing(sqlite3.connect(copy)) as db:
                rows = db.execute(query, values).fetchall()
    except (OSError, sqlite3.Error):
        raise WebBridgeError("Could not read the Firefox cookies. Close Firefox and try again.") from None

    cookies = []
    for cookie_name, value, host, path, expiry, secure, http_only, same_site in rows:
        if expiry > 100_000_000_000:                          # newer Firefox stores milliseconds
            expiry //= 1000
        if expiry <= time.time():
            continue
        cookie = {"name": cookie_name, "value": value, "domain": host, "path": path, "expires": expiry,
                  "secure": bool(secure), "httpOnly": bool(http_only)}
        if same_site in (1, 2):
            cookie["sameSite"] = "Lax" if same_site == 1 else "Strict"
        cookies.append(cookie)
    if not cookies:
        raise WebBridgeError(f"No {name} cookies in your Firefox. Sign in to {domains[0]} in Firefox, "
                             "then try again.")
    return cookies


# A real signed-in session carries one of these cookies (lower-cased, prefix match). A domain
# cookie set without one (e.g. a theme/preference cookie) is NOT proof of authentication, so it
# must not be imported as a session or it would mask a real sign-in in another browser.
AUTH_COOKIES = {
    "claude": ("sessionkey",),                              # sessionKey / sessionKeyLC
    "chatgpt": ("__secure-next-auth.session-token", "oai-id-token"),
    "gemini": ("sid", "__secure-1psid", "__secure-3psid"),  # google SSO session cookies
}


def _has_session(name, cookies):
    """True when the cookie set contains an actual authentication cookie for the provider."""
    markers = AUTH_COOKIES.get(name, ())
    for c in cookies or ():
        cn = (c.get("name") or "").lower()
        if any(cn == m or cn.startswith(m) for m in markers):
            return True
    return False


def session_cookies(provider):
    """Return the provider's live, SIGNED-IN session cookies from whichever real browser has them.

    A source counts only when it actually carries an authentication cookie (``_has_session``), so a
    stray preference cookie does not read as a session and does not hide a real sign-in in another
    browser. Returns [] when no browser holds a real session (login() then opens the sign-in page).
    Firefox is read directly (reliable); Chrome/Brave/Edge are read best-effort. Raises only for an
    unsupported provider so login() can tell "no session yet" from "wrong provider"."""
    name = PROVIDER_FROM_CLOUD.get(provider, provider)
    domains = COOKIE_DOMAINS.get(name)
    if not domains:
        raise WebBridgeError("Cookie import works for claude, chatgpt or gemini, one at a time. "
                             "Example: /weblogin claude", code=400)
    try:
        firefox = firefox_cookies(provider)           # the reliable path
    except WebBridgeError:
        firefox = []                                  # no Firefox / no cookies there
    if _has_session(name, firefox):
        return firefox
    try:
        chromium = chromium_cookies(domains, name)    # best-effort; only a signed-in profile, or []
    except Exception:
        chromium = []
    return chromium                                   # [] when no real session anywhere


# --------------------------------------------------------------------------- #
# Best-effort cookie import from Chromium-family browsers (Chrome/Brave/Edge). #
# Values are AES-256-GCM encrypted with a DPAPI-wrapped key. Chrome 127+ adds  #
# "app-bound" (v20) encryption another process cannot unwrap: those are skipped.#
# Windows only; silently yields nothing elsewhere or when crypto is missing.    #
# --------------------------------------------------------------------------- #
CHROMIUM_USER_DATA = {
    "chrome": ("Google", "Chrome", "User Data"),
    "brave": ("BraveSoftware", "Brave-Browser", "User Data"),
    "edge": ("Microsoft", "Edge", "User Data"),
}


def _dpapi_unprotect(blob):
    """Unwrap a DPAPI blob for the current user (Windows). Returns bytes or None."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        src = DATA_BLOB(len(blob), ctypes.cast(ctypes.create_string_buffer(blob, len(blob)),
                                               ctypes.POINTER(ctypes.c_char)))
        out = DATA_BLOB()
        ok = ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 0,
                                                      ctypes.byref(out))
        if not ok:
            return None
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(out.pbData)
    except Exception:
        return None


def _chromium_key(user_data):
    """Return the AES key for a Chromium 'User Data' dir, or None if unreadable/app-bound-only."""
    state = Path(user_data) / "Local State"
    try:
        wrapped = json.loads(state.read_text(encoding="utf-8"))["os_crypt"]["encrypted_key"]
    except (OSError, ValueError, KeyError):
        return None
    try:
        raw = base64.b64decode(wrapped)
    except (ValueError, TypeError):
        return None
    if raw[:5] != b"DPAPI":                       # v20 app-bound keys start with "APPB": unusable here
        return None
    return _dpapi_unprotect(raw[5:])


def _chromium_decrypt(value, key, host="", schema=0):
    """Decrypt one Chromium cookie value (v10/v11 AES-GCM). Returns str or None.

    Cookie DB schema v24+ (Chrome 124+) stores ``SHA256(host_key) || value`` as the plaintext. For a
    v24 row the leading 32-byte hash must equal ``SHA256(host)``: it is stripped when it matches, and
    the row is REJECTED (returns None) when it is missing or mismatched, which Chromium treats as a
    cookie that does not belong to that host. Older rows (schema < 24) have no prefix and pass through.
    v20 app-bound and legacy per-value DPAPI formats are not decryptable here and are skipped."""
    if not value or value[:3] not in (b"v10", b"v11"):
        return None                               # v20 app-bound or legacy-DPAPI: skip
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception:
        return None
    nonce, body = value[3:15], value[15:]
    try:
        plain = AESGCM(key).decrypt(nonce, body, None)
    except Exception:
        return None
    if schema >= 24:                              # v24 rows always carry the domain hash
        if len(plain) < 32 or plain[:32] != hashlib.sha256(host.encode("utf-8")).digest():
            return None                           # missing / mismatched hash: not this host's cookie
        plain = plain[32:]
    return plain.decode("utf-8", "replace")


def _host_matches(host, domains):
    host = (host or "").lower()
    for d in domains:
        if host == d or host == "." + d or host.endswith("." + d):
            return True
    return False


def _read_chromium_db(db_path, key, domains):
    """Read and decrypt one provider's cookies from a Chromium cookie DB. Best-effort list."""
    out = []
    try:
        with tempfile.TemporaryDirectory(prefix="atlas_chromium_") as folder:
            copy = Path(folder) / "Cookies"       # the live DB is locked while the browser runs
            shutil.copy2(db_path, copy)
            with contextlib.closing(sqlite3.connect(copy)) as db:
                try:
                    ver = db.execute("SELECT value FROM meta WHERE key='version'").fetchone()
                    schema = int(ver[0]) if ver and ver[0] is not None else 0
                except (sqlite3.Error, ValueError, TypeError):
                    schema = 0                    # unknown version: treat as pre-v24 (no hash)
                rows = db.execute(
                    "SELECT host_key, name, encrypted_value, path, expires_utc, is_secure, "
                    "is_httponly, samesite FROM cookies").fetchall()
    except (OSError, sqlite3.Error):
        return out
    now = time.time()
    for host, cname, enc, path, expires_utc, secure, http_only, same_site in rows:
        if not _host_matches(host, domains):
            continue
        value = _chromium_decrypt(enc, key, host, schema) if key else None
        if value is None:
            continue                              # app-bound / undecryptable: skip quietly
        # Chromium expiry is microseconds since 1601-01-01; 0 means a session cookie.
        expires = (expires_utc / 1_000_000 - 11644473600) if expires_utc else now + 86400
        if expires <= now:
            continue
        cookie = {"name": cname, "value": value, "domain": host, "path": path or "/",
                  "expires": int(expires), "secure": bool(secure), "httpOnly": bool(http_only)}
        if same_site == 1:
            cookie["sameSite"] = "Lax"
        elif same_site == 2:
            cookie["sameSite"] = "Strict"
        elif same_site == 0:
            cookie["sameSite"] = "None"
        out.append(cookie)
    return out


def chromium_cookies(domains, name):
    """Return a provider's SIGNED-IN cookies from the freshest readable Chromium profile, or [].

    A profile is accepted only when its cookies carry a real authentication cookie, so a profile
    holding just a preference cookie never shadows a real session in another profile or browser."""
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local or sys.platform != "win32":
        return []
    for parts in CHROMIUM_USER_DATA.values():
        user_data = Path(local).joinpath(*parts)
        if not user_data.exists():
            continue
        key = _chromium_key(user_data)
        if not key:
            continue
        for cookie_db in sorted(user_data.glob("*/Network/Cookies"),
                                key=lambda p: p.stat().st_mtime, reverse=True):
            found = _read_chromium_db(cookie_db, key, domains)
            if _has_session(name, found):
                return found                      # freshest profile with a real session wins
    return []


def status(timeout=30.0):
    """Raises on failure, so the endpoint answers ok=false instead of fake provider data."""
    return MANAGER._call(MANAGER._status(), timeout=timeout)


def is_web_model(model_id):
    return isinstance(model_id, str) and model_id.startswith("web:")


def _flatten(messages):
    """Flatten the Atlas transcript into one prompt. Atlas owns the thread, so sending the
    whole transcript each turn preserves context natively, including across provider switches."""
    if not isinstance(messages, list):
        return ""
    lines = []
    texts = []
    role_label = {"system": "System", "user": "User", "assistant": "Assistant", "tool": "Tool"}
    for m in messages:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, list):   # multimodal: keep text parts
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
        if not isinstance(content, str) or not content.strip():
            continue
        texts.append((m.get("role"), content.strip()))
        lines.append(f"{role_label.get(m.get('role'), 'User')}: {content.strip()}")
    # A single trailing user turn (the common case) is sent bare, not labelled.
    if len(texts) == 1 and texts[0][0] == "user":
        return texts[0][1]
    return "\n\n".join(lines)


BROWSERS = ("firefox", "chrome", "msedge", "chromium")


def browser_name():
    name = os.environ.get("ATLAS_WEB_BRIDGE_BROWSER", "").strip().lower() or "firefox"
    if name not in BROWSERS:
        raise WebBridgeError(f"ATLAS_WEB_BRIDGE_BROWSER={name!r} is unknown. Use one of: {', '.join(BROWSERS)}.",
                             code=424)
    return name


def profile_dir():
    env = os.environ.get("ATLAS_WEB_BRIDGE_PROFILE", "").strip()
    if env:
        return Path(env)
    # Firefox and Chromium cannot share a profile folder.
    folder = "web_browser_profile_firefox" if browser_name() == "firefox" else "web_browser_profile"
    data = os.environ.get("ATLAS_DATA_DIR", "").strip()
    if data:
        return Path(data) / folder
    # Dev default: inside the git-ignored data folder, so cookies are never committed.
    return HERE / "data" / folder


# --------------------------------------------------------------------------- #
# CLI                                                                          #
# --------------------------------------------------------------------------- #
def _feed_all(provider, chunks):
    """Drive a _Capture with fake stream chunks (last one closes). Returns (tokens, cap)."""
    got = []
    cap = _Capture(PROVIDERS[provider], got.append)
    for i, c in enumerate(chunks):
        cap.feed(c, i == len(chunks) - 1)
    return got, cap


def _selftest():
    """Parse each provider's framing with a fake stream (no browser needed)."""
    # Claude: old {"completion"} + new content_block_delta framings.
    got, cap = _feed_all("claude", [
        'data: {"type":"completion","completion":"Hello"}\n\n',
        'data: {"type":"completion","completion":", world"}\n\n',
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"!"}}\n\n'
        'data: {"type":"message_stop"}\n\n',
    ])
    assert "".join(got) == "Hello, world!" == cap.text, ("claude", got)
    assert cap.done.is_set()
    print("selftest OK claude  ->", repr(cap.text))

    # ChatGPT: initial full message, then append deltas, then a patch array.
    got, cap = _feed_all("chatgpt", [
        'data: {"message":{"content":{"parts":["Hi"]},"status":"in_progress"}}\n\n',
        'data: {"o":"append","p":"/message/content/parts/0","v":" there"}\n\n',
        'data: {"v":"!"}\n\n',
        'data: {"o":"patch","v":[{"o":"append","p":"/message/content/parts/0","v":" Done"}]}\n\n',
        'data: [DONE]\n\n',
    ])
    assert "".join(got) == "Hi there! Done" == cap.text, ("chatgpt", got)
    assert cap.done.is_set()
    print("selftest OK chatgpt ->", repr(cap.text))

    # Gemini: batchexecute, cumulative text per wrb.fr chunk via data[4][0][1][0].
    def _wrb(text):
        inner = json.dumps([None, None, None, None, [[None, [text]]]])
        return json.dumps([["wrb.fr", "abc", inner, None, None, None, "generic"]])
    got, cap = _feed_all("gemini", [
        ")]}'\n\n42\n" + _wrb("The ") + "\n",
        "55\n" + _wrb("The answer is 42.") + "\n",
    ])
    assert "".join(got) == "The answer is 42." == cap.text, ("gemini", got)
    assert cap.done.is_set()
    print("selftest OK gemini  ->", repr(cap.text))
    print("selftest OK: all three provider parsers pass")


def _main(argv=None):
    ap = argparse.ArgumentParser(description="Atlas web-subscription browser bridge")
    ap.add_argument("--login", nargs="?", const="all", metavar="PROVIDER",
                    help="sign in (all, or claude/chatgpt/gemini): import the session from your "
                         "real browser, or open Firefox to sign in")
    ap.add_argument("--signin", action="store_true",
                    help="with --login, always open the browser to sign in afresh")
    ap.add_argument("--status", action="store_true", help="print each provider's login state")
    ap.add_argument("--selftest", action="store_true", help="parse framing with a fake stream (no browser)")
    args = ap.parse_args(argv)

    if args.selftest:
        _selftest()
        return 0
    if args.status:
        print(json.dumps(status(), indent=2))
        return 0
    if args.login is not None:
        provider = None if args.login in ("all", "", None) else args.login
        res = login(provider, signin=args.signin)
        print(json.dumps(res, indent=2))
        opened_ok = [p for p, v in res.items() if v.get("needs_signin") and v.get("signin_opened")]
        opened_fail = [(p, v.get("login_url")) for p, v in res.items()
                       if v.get("needs_signin") and not v.get("signin_opened")]
        if opened_ok:
            print("\nFirefox (else your default browser) opened at the sign-in page(s). Sign in there, then")
            print("re-run --login to import the session into the bridge.")
        if opened_fail:
            print("\nCould not open a browser. Open these pages yourself, sign in, then re-run --login:")
            for p, url in opened_fail:
                print(f"  {p}: {url}")
        if any(v.get("cookies_copied") for v in res.values()):
            print("\nSession imported into the bridge profile. You can start chatting.")
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(_main())
