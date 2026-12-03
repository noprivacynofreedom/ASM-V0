"""Deadlock-Free Circuit-Breaker Bridge for `llama-swap` (`127.0.0.1:8001` -> Runpod A100).

CRITICAL ARCHITECTURE RULE (avoids `llama-swap` swap-mutex deadlock):
  - `llama-swap` (`:8080`) holds its internal swap lock while proxying `"tasks"` to `:8001`.
  - Therefore `:8001` MUST NEVER call back into `127.0.0.1:8080`!
  - Instead, a 15-second background probe tracks Runpod A100 health (`STATE["runpod_ok"]`).
  - When Runpod is stopped, out of balance (402), or unreachable, `:8001` fails fast in
    `<1 ms` with HTTP `503 Service Unavailable` so `llama-swap` releases its lock immediately
    and top-level `server.py` / `failover_router.py` cascades cleanly to local `"coder"` -> `"mentor"`.
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

RUNPOD_URL = os.environ.get("RUNPOD_URL", "").rstrip("/")
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("BRIDGE_PORT", "8001"))

UA = {"User-Agent": "Atlas-CircuitBridge/2.0", "Content-Type": "application/json"}
HOP_HEADERS = {
    "transfer-encoding", "content-length", "connection", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "te", "trailers", "upgrade",
}

STATE_LOCK = threading.RLock()
STATE = {
    "runpod_ok": False,
    "last_probe": 0.0,
    "last_error": "not probed yet",
}


def probe_once() -> None:
    if not RUNPOD_URL:
        with STATE_LOCK:
            STATE["runpod_ok"] = False
            STATE["last_probe"] = time.time()
            STATE["last_error"] = "RUNPOD_URL not set"
        return
    ok = False
    err_msg = ""
    try:
        req = urllib.request.Request(RUNPOD_URL + "/v1/models", headers={"User-Agent": "Atlas-CircuitBridge/2.0"})
        with urllib.request.urlopen(req, timeout=3.0) as r:
            ok = 200 <= r.status < 300
            if not ok:
                err_msg = f"HTTP {r.status}"
    except Exception as exc:
        ok = False
        err_msg = str(exc)[:160]

    with STATE_LOCK:
        STATE["runpod_ok"] = ok
        STATE["last_probe"] = time.time()
        STATE["last_error"] = "" if ok else err_msg


def _probe_loop() -> None:
    while True:
        time.sleep(15)
        probe_once()


class DeadlockFreeBridgeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        sys.stdout.write(f"[BRIDGE] {self.address_string()} - {fmt % args}\n")
        sys.stdout.flush()

    def _send_json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.startswith("/health") or self.path.startswith("/status"):
            with STATE_LOCK:
                snap = dict(STATE)
            self._send_json(200 if snap["runpod_ok"] else 503, {"ok": snap["runpod_ok"], **snap})
            return
        if "/models" in self.path:
            self._send_json(200, {"object": "list", "data": [{"id": "tasks", "object": "model"}]})
            return
        self._send_json(200, {"default_generation_settings": {"n_ctx": 65536}})

    def do_POST(self) -> None:
        # Fast <1 ms circuit-breaker fail so llama-swap releases its mutex immediately!
        with STATE_LOCK:
            is_ok = STATE["runpod_ok"]
            last_err = STATE["last_error"]
        if not is_ok:
            self._send_json(
                503,
                {"error": {"message": f"Runpod circuit open ({last_err}); cascade to local coder/mentor", "type": "circuit_open"}},
            )
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 16_000_000:
                self._send_json(400, {"error": {"message": "Invalid Content-Length", "type": "invalid_request"}})
                return
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("Payload must be a JSON object")
        except Exception as exc:
            self._send_json(400, {"error": {"message": f"Bad JSON request: {exc}", "type": "invalid_request"}})
            return

        payload["model"] = "cloud-coder"
        req = urllib.request.Request(
            RUNPOD_URL + self.path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=UA,
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                first_chunk = r.read(4096)
                if not first_chunk:
                    raise RuntimeError("Runpod closed stream with 0 bytes")
                self.send_response(r.status)
                for k, v in r.headers.items():
                    if k.lower() not in HOP_HEADERS:
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(first_chunk)
                self.wfile.flush()
                while True:
                    chunk = r.read(4096)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            with STATE_LOCK:
                STATE["runpod_ok"] = False
                STATE["last_error"] = str(exc)[:160]
            self._send_json(
                503,
                {"error": {"message": f"Runpod request failed ({exc}); cascade to local coder/mentor", "type": "upstream_unavailable"}},
            )


def main() -> None:
    probe_once()
    threading.Thread(target=_probe_loop, daemon=True).start()
    with STATE_LOCK:
        print(
            f"Deadlock-Free Circuit Bridge live on {LISTEN_HOST}:{LISTEN_PORT} "
            f"(runpod_ok={STATE['runpod_ok']})",
            flush=True,
        )
    http.server.ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), DeadlockFreeBridgeHandler).serve_forever()


if __name__ == "__main__":
    main()
