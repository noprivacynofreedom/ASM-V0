"""Atlas Cloud, Runpod, Resilient Proxy, and Docker/VNC Operations (stdlib only).

Replaces external ad-hoc scripts (bridge.py on :8001 and detached autopilot-loop.ps1) with
in-process, Job-Object-safe controllers and standardized Problem -> Solution error messages.
"""
from __future__ import annotations

import collections
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

RUNPOD_API_DEFAULT = "https://api.runpod.io/graphql"
_CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_POD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


def problem_solution(problem: str, solution: str, code: str = "error", extra: dict | None = None) -> dict:
    """Standardized concise Problem -> Solution error payload."""
    p = str(problem or "Operation failed").strip()
    s = str(solution or "Check logs and retry.").strip()
    out = {
        "ok": False,
        "code": code,
        "problem": p,
        "solution": s,
        "error": f"Problem: {p} Solution: {s}",
    }
    if extra:
        out.update(extra)
    return out


def pod_state(pod: dict) -> tuple[str, str]:
    """Return (state, note) for a Runpod pod: stopped, starting, running, terminated or unknown.

    `desiredStatus` is what the pod was asked to be, so RUNNING there can still mean "booting". Only a
    pod that reports a `runtime` (its container is up) counts as running. The model inside it may still
    be loading, which only a request to the pod can show."""
    wanted = str((pod or {}).get("desiredStatus") or "").upper()
    if wanted == "EXITED":
        return "stopped", "The pod is stopped. It costs nothing until you start it."
    if wanted == "TERMINATED":
        return "terminated", "The pod was deleted. Deploy a new one."
    if wanted == "RUNNING":
        if (pod or {}).get("runtime"):
            return "running", "The pod is up. The model may still be loading."
        return "starting", "The pod was asked to run but is not ready yet. This takes a few minutes."
    return "unknown", f"Runpod reports the status '{wanted or 'none'}'."


class RunpodController:
    """In-process Runpod GraphQL API client + idle cost-protection watchdog (no external PS scripts)."""

    def __init__(self, api_url: str | None = None):
        self.api_url = (api_url or os.environ.get("ATLAS_RUNPOD_API_URL") or RUNPOD_API_DEFAULT).strip()
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pod_id = ""
        self._repo_dir = ""
        self._max_idle_minutes = 4.0
        self._poll_seconds = 30.0
        self._last_activity = time.monotonic()
        self._started_at: float | None = None
        self._last_action = "idle"
        self._logs: collections.deque[str] = collections.deque(maxlen=120)

    def _log(self, msg: str):
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}"
        with self._lock:
            self._logs.append(line)

    def get_logs(self) -> list[str]:
        with self._lock:
            return list(self._logs)

    def _api_key(self) -> str:
        return (os.environ.get("RUNPOD_API_KEY") or os.environ.get("ATLAS_RUNPOD_API_KEY") or "").strip()

    def _graphql(self, query: str, variables: dict | None = None, timeout: int = 20) -> dict:
        key = self._api_key()
        if not key:
            return problem_solution(
                "RUNPOD_API_KEY is not set.",
                "Set RUNPOD_API_KEY in your environment (from Runpod Settings -> API Keys) and retry.",
                code="missing_api_key",
            )
        payload = {"query": query}
        if variables:
            payload["variables"] = variables
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.api_url,
            data=data,
            method="POST",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "atlas-chat",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return problem_solution(
                    f"Runpod rejected your API key (HTTP {exc.code}).",
                    "Verify RUNPOD_API_KEY has Read/Write permissions in Runpod Settings -> API Keys.",
                    code="auth_failed",
                )
            return problem_solution(
                f"Runpod API returned HTTP {exc.code} ({exc.reason}).",
                "Check Runpod status or retry in a few seconds.",
                code="http_error",
            )
        except urllib.error.URLError as exc:
            return problem_solution(
                f"Cannot reach Runpod API ({exc.reason}).",
                "Check your internet connection or VPN/firewall settings and retry.",
                code="network_error",
            )
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            return problem_solution(
                "Runpod returned an unreadable non-JSON response.",
                "Retry in a moment; Runpod's API gateway may be restarting.",
                code="invalid_json",
            )
        if isinstance(parsed, dict) and parsed.get("errors"):
            first = parsed["errors"][0]
            msg = first.get("message") if isinstance(first, dict) else str(first)
            return problem_solution(
                f"Runpod API error: {msg}",
                "Check your pod ID, GPU availability, and Runpod credit balance.",
                code="graphql_error",
            )
        return {"ok": True, "data": parsed.get("data") if isinstance(parsed, dict) else {}}

    def _validate_pod_id(self, pod_id: str) -> tuple[str | None, dict | None]:
        pid = str(pod_id or "").strip()
        if not pid or not _POD_ID_RE.fullmatch(pid):
            return None, problem_solution(
                "Missing or invalid Runpod pod ID.",
                "Provide a valid pod_id (letters/digits/dashes, e.g. from your Runpod dashboard or deploy response).",
                code="invalid_pod_id",
            )
        return pid, None

    def status(self, pod_id: str) -> dict:
        pid, err = self._validate_pod_id(pod_id)
        if err:
            return err
        res = self._graphql(
            "query($id: String!) { pod(input: {podId: $id}) { id name desiredStatus costPerHr runtime { uptimeInSeconds gpus { id gpuUtilPercent memoryUtilPercent } } machine { gpuDisplayName } } }",
            {"id": pid},
        )
        if not res.get("ok"):
            return res
        pod = (res.get("data") or {}).get("pod")
        if not pod:
            return problem_solution(
                f"Runpod pod '{pid}' was not found.",
                "Verify the pod ID exists in your Runpod account or deploy a new pod.",
                code="pod_not_found",
            )
        state, note = pod_state(pod)
        return {
            "ok": True,
            "pod": pod,
            "state": state,
            "state_note": note,
            "proxy_url": f"https://{pid}-8000.proxy.runpod.net/v1",
            "watchdog": self.watchdog_status(),
        }

    def start_pod(self, pod_id: str, gpu_count: int = 1) -> dict:
        pid, err = self._validate_pod_id(pod_id)
        if err:
            return err
        g = max(1, min(8, int(gpu_count or 1)))
        res = self._graphql(
            "mutation($id: String!, $gpus: Int!) { podResume(input: {podId: $id, gpuCount: $gpus}) { id desiredStatus costPerHr } }",
            {"id": pid, "gpus": g},
        )
        if not res.get("ok"):
            return res
        self.touch_activity()
        pod = (res.get("data") or {}).get("podResume") or {"id": pid}
        self._log(f"Started Runpod pod {pid} (gpus={g})")
        return {"ok": True, "action": "started", "pod": pod, "proxy_url": f"https://{pid}-8000.proxy.runpod.net/v1"}

    def stop_pod(self, pod_id: str) -> dict:
        pid, err = self._validate_pod_id(pod_id)
        if err:
            return err
        res = self._graphql(
            "mutation($id: String!) { podStop(input: {podId: $id}) { id desiredStatus } }",
            {"id": pid},
        )
        if not res.get("ok"):
            return res
        pod = (res.get("data") or {}).get("podStop") or {"id": pid}
        self._log(f"Stopped Runpod pod {pid}")
        return {"ok": True, "action": "stopped", "pod": pod}

    def deploy_pod(
        self,
        name: str = "atlas-vllm",
        image_name: str = "vllm/vllm-openai:latest",
        gpu_type_id: str = "NVIDIA L40S",
        gpu_count: int = 1,
        container_disk_in_gb: int = 60,
        volume_in_gb: int = 0,
        ports: str = "8000/http",
        docker_args: str = "",
        env: dict | None = None,
    ) -> dict:
        env_list = [{"key": str(k), "value": str(v)} for k, v in (env or {}).items() if str(k).strip()]
        inp = {
            "cloudType": "ALL",
            "gpuCount": max(1, min(8, int(gpu_count or 1))),
            "volumeInGb": max(0, int(volume_in_gb or 0)),
            "containerDiskInGb": max(20, int(container_disk_in_gb or 60)),
            "gpuTypeId": str(gpu_type_id or "NVIDIA L40S").strip(),
            "name": str(name or "atlas-vllm").strip()[:64],
            "imageName": str(image_name or "vllm/vllm-openai:latest").strip(),
            "ports": str(ports or "8000/http").strip(),
            "dockerArgs": str(docker_args or "").strip(),
            "env": env_list,
        }
        res = self._graphql(
            "mutation($input: PodFindAndDeployOnDemandInput!) { podFindAndDeployOnDemand(input: $input) { id name desiredStatus costPerHr machine { gpuDisplayName } } }",
            {"input": inp},
        )
        if not res.get("ok"):
            return res
        pod = (res.get("data") or {}).get("podFindAndDeployOnDemand") or {}
        pid = pod.get("id") or ""
        self.touch_activity()
        self._log(f"Deployed new Runpod pod {pid or '(unknown)'} ({inp['gpuTypeId']})")
        return {
            "ok": True,
            "action": "deployed",
            "pod": pod,
            "proxy_url": f"https://{pid}-8000.proxy.runpod.net/v1" if pid else "",
        }

    # ---- In-process Idle Cost-Protection Watchdog (replaces autopilot-loop.ps1) ----
    def touch_activity(self):
        with self._lock:
            self._last_activity = time.monotonic()

    def start_watchdog(
        self,
        pod_id: str,
        max_idle_minutes: float = 4.0,
        repo_dir: str = "",
        poll_seconds: float = 15.0,
    ) -> dict:
        pid, err = self._validate_pod_id(pod_id)
        if err:
            return err
        with self._lock:
            self._pod_id = pid
            self._repo_dir = str(repo_dir or "").strip()
            self._max_idle_minutes = max(0.05, float(max_idle_minutes or 4.0))
            self._poll_seconds = max(0.05, float(poll_seconds or 15.0))
            self._last_activity = time.monotonic()
            if self._thread and self._thread.is_alive():
                self._log(f"Watchdog updated for pod {pid} (idle cutoff={self._max_idle_minutes}m)")
                return {"ok": True, "status": "already_running", "watchdog": self.watchdog_status()}
            self._stop_event.clear()
            self._started_at = time.time()
            self._last_action = "watching"
            self._thread = threading.Thread(target=self._watchdog_loop, name="atlas-runpod-watchdog", daemon=True)
            self._thread.start()
            self._log(f"In-process watchdog started for pod {pid} (idle cutoff={self._max_idle_minutes}m)")
            return {"ok": True, "status": "launched", "watchdog": self.watchdog_status()}

    def stop_watchdog(self) -> dict:
        self._stop_event.set()
        t = None
        with self._lock:
            t = self._thread
            self._last_action = "stopped"
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._log("In-process watchdog stopped")
        return {"ok": True, "status": "stopped", "watchdog": self.watchdog_status()}

    def watchdog_status(self) -> dict:
        with self._lock:
            running = bool(self._thread and self._thread.is_alive())
            idle_sec = max(0.0, time.monotonic() - self._last_activity) if running else 0.0
            return {
                "running": running,
                "pod_id": self._pod_id,
                "max_idle_minutes": self._max_idle_minutes,
                "idle_seconds": round(idle_sec, 1),
                "last_action": self._last_action,
                "started_at": self._started_at,
                "recent_logs": list(self._logs)[-20:],
            }

    def _watchdog_loop(self):
        while not self._stop_event.is_set():
            with self._lock:
                pid = self._pod_id
                repo_dir = self._repo_dir
                max_idle_sec = self._max_idle_minutes * 60.0
                poll_sec = self._poll_seconds
                idle_sec = time.monotonic() - self._last_activity

            # 1. Completion trigger: READY_FOR_REVIEW.md
            if repo_dir and os.path.isfile(os.path.join(repo_dir, "READY_FOR_REVIEW.md")):
                self._log(f"READY_FOR_REVIEW.md detected -> stopping Runpod pod {pid}")
                res = self.stop_pod(pid)
                with self._lock:
                    self._last_action = "stopped_on_ready" if res.get("ok") else f"stop_error: {res.get('code')}"
                break

            # 2. Idle dead-man cutoff
            if idle_sec >= max_idle_sec:
                self._log(f"Idle for {idle_sec:.1f}s (limit {max_idle_sec:.1f}s) -> stopping Runpod pod {pid}")
                res = self.stop_pod(pid)
                with self._lock:
                    self._last_action = "stopped_on_idle" if res.get("ok") else f"stop_error: {res.get('code')}"
                break

            self._stop_event.wait(poll_sec)


def proxy_chat_completion(
    upstream_url: str,
    payload: dict,
    api_key: str = "",
    force_non_streaming: bool = True,
    max_retries: int = 4,
    timeout: int = 180,
    backoff_base: float = 0.5,
) -> dict:
    """In-process buffered & retried OpenAI-compatible proxy (replaces external bridge.py).

    Strips stream_options, optionally forces stream=False to avoid Cloudflare 502 streaming
    disconnects, and retries transient 502/503/504/connection errors with exponential backoff.
    """
    url = str(upstream_url or "").strip()
    if not url.startswith(("http://", "https://")):
        return problem_solution(
            "Cloud proxy upstream URL is missing or invalid.",
            "Set a valid http(s):// upstream endpoint (e.g. https://<pod>-8000.proxy.runpod.net/v1/chat/completions).",
            code="invalid_upstream_url",
        )
    body = dict(payload or {})
    body.pop("stream_options", None)
    if force_non_streaming:
        body["stream"] = False
    raw_body = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "atlas-chat"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    attempts = max(1, min(6, int(max_retries or 4)))
    last_err = ""
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=raw_body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            return {"ok": True, "attempts": attempt, "response": json.loads(raw) if raw else {}}
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code} {exc.reason}"
            if exc.code in (502, 503, 504) and attempt < attempts:
                time.sleep(backoff_base * attempt)
                continue
            if exc.code in (401, 403):
                return problem_solution(
                    f"Cloud model endpoint rejected authentication ({last_err}).",
                    "Check your API key or pod auth settings.",
                    code="upstream_auth",
                )
            return problem_solution(
                f"Cloud model endpoint failed after {attempt} attempt(s): {last_err}.",
                "Verify your Runpod pod is RUNNING and vLLM finished loading the model, then retry.",
                code="upstream_http_error",
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = str(getattr(exc, "reason", exc))
            if attempt < attempts:
                time.sleep(backoff_base * attempt)
                continue
            return problem_solution(
                f"Cloud model endpoint unreachable after {attempt} attempt(s): {last_err}.",
                "Check if the Runpod pod is still running (or start it in-app) and verify network connectivity.",
                code="upstream_unreachable",
            )
        except ValueError:
            return problem_solution(
                "Cloud model returned malformed JSON.",
                "Check vLLM logs on the pod; the model may have run out of VRAM or context length.",
                code="upstream_bad_json",
            )
    return problem_solution(
        f"Cloud proxy failed: {last_err}",
        "Verify the cloud endpoint is healthy and retry.",
        code="upstream_failed",
    )


class DockerVncController:
    """In-app Docker & VNC container status/control with crisp Problem -> Solution errors."""

    def __init__(self, vnc_host: str = "127.0.0.1", vnc_port: int = 6080):
        self.vnc_host = vnc_host
        self.vnc_port = int(vnc_port)

    def _docker_bin(self) -> str | None:
        return shutil.which("docker")

    def _run_docker(self, args: list[str], timeout: int = 12) -> tuple[bool, str, str]:
        exe = self._docker_bin()
        if not exe:
            return False, "", "DOCKER_NOT_INSTALLED"
        try:
            creationflags = 0x08000000 if os.name == "nt" else 0
            cp = subprocess.run(
                [exe, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=creationflags,
            )
            return cp.returncode == 0, cp.stdout.strip(), cp.stderr.strip()
        except subprocess.TimeoutExpired:
            return False, "", "DOCKER_TIMEOUT"
        except OSError as exc:
            return False, "", str(exc)

    def _probe_tcp(self, host: str, port: int, timeout: float = 0.5) -> bool:
        try:
            with socket.create_connection((host, int(port)), timeout=timeout):
                return True
        except OSError:
            return False

    def _diagnose_docker_error(self, stderr: str) -> dict:
        low = (stderr or "").lower()
        if stderr == "DOCKER_NOT_INSTALLED":
            return problem_solution(
                "Docker is not installed on this PC.",
                "Install Docker Desktop (https://www.docker.com/products/docker-desktop/) and restart Atlas.",
                code="docker_not_installed",
            )
        if stderr == "DOCKER_TIMEOUT":
            return problem_solution(
                "Docker did not respond within 12 seconds.",
                "Docker Desktop may still be starting or frozen. Open Docker Desktop and wait until the engine is green.",
                code="docker_timeout",
            )
        if any(k in low for k in ("cannot connect to the docker daemon", "open //./pipe/docker", "dockerdesktoplinuxengine", "is the docker daemon running")):
            return problem_solution(
                "Docker Desktop is installed but not running.",
                "Launch Docker Desktop, wait for the whale icon to turn steady green, then click Retry.",
                code="docker_not_running",
            )
        if "permission denied" in low:
            return problem_solution(
                "Permission denied talking to the Docker daemon.",
                "Ensure your user account has Docker access (or run Docker Desktop under your user session).",
                code="docker_permission",
            )
        return problem_solution(
            f"Docker command failed: {stderr or 'unknown error'}",
            "Open Docker Desktop to inspect engine health and container logs.",
            code="docker_error",
        )

    def status(self) -> dict:
        vnc_up = self._probe_tcp(self.vnc_host, self.vnc_port)
        ok_info, _, err_info = self._run_docker(["info", "--format", "{{.ServerVersion}}"])
        if not ok_info:
            diag = self._diagnose_docker_error(err_info)
            diag["docker_installed"] = err_info != "DOCKER_NOT_INSTALLED"
            diag["docker_running"] = False
            diag["vnc_reachable"] = vnc_up
            diag["vnc_url"] = f"http://{self.vnc_host}:{self.vnc_port}"
            diag["containers"] = []
            return diag

        ok_ps, out_ps, err_ps = self._run_docker(
            ["ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.State}}\t{{.Status}}\t{{.Ports}}"]
        )
        containers = []
        if ok_ps and out_ps:
            for ln in out_ps.splitlines():
                parts = ln.split("\t")
                if len(parts) >= 4:
                    containers.append({
                        "name": parts[0],
                        "image": parts[1],
                        "state": parts[2],
                        "status": parts[3],
                        "ports": parts[4] if len(parts) > 4 else "",
                    })
        vnc_hint = None
        if not vnc_up:
            vnc_hint = problem_solution(
                f"noVNC / VNC viewer is not reachable on {self.vnc_host}:{self.vnc_port}.",
                "Start your sandbox/VNC container from the container list (or enable sandbox autostart) and click Retry.",
                code="vnc_unreachable",
            )
        return {
            "ok": True,
            "docker_installed": True,
            "docker_running": True,
            "containers": containers,
            "vnc_reachable": vnc_up,
            "vnc_url": f"http://{self.vnc_host}:{self.vnc_port}",
            "vnc_hint": vnc_hint,
        }

    def control_container(self, name: str, action: str) -> dict:
        cname = str(name or "").strip()
        act = str(action or "").strip().lower()
        if not _CONTAINER_RE.fullmatch(cname):
            return problem_solution(
                f"Invalid container name '{cname}'.",
                "Use a valid Docker container name (letters, digits, '.', '_', '-').",
                code="invalid_container",
            )
        if act not in ("start", "stop", "restart"):
            return problem_solution(
                f"Unsupported container action '{act}'.",
                "Choose one of: start, stop, restart.",
                code="invalid_action",
            )
        ok, out, err = self._run_docker([act, cname], timeout=30)
        if not ok:
            if "no such container" in (err or "").lower():
                return problem_solution(
                    f"Container '{cname}' does not exist.",
                    "Refresh the container list or pull/create the container first.",
                    code="container_not_found",
                )
            return self._diagnose_docker_error(err)
        return {"ok": True, "container": cname, "action": act, "output": out}
