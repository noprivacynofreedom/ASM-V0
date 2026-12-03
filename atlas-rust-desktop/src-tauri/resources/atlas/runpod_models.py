"""`/models` chat command: manage the Ollama models on the user's RunPod pod.

    /models                      list the models on the pod
    /models id <pod_id>          save the pod id (in settings.json, in the data folder)
    /models use <tag>            make <tag> the model behind the `cloud-coder` and `runpod` names
    /models pull <tag>           download <tag> onto the pod (a Live task with progress and Stop)
    /models rm <tag>             ask before a delete
    /models rm <tag> confirm     delete <tag> from the pod

Safety rules:
- The command runs only when it is the whole message. A `/models rm x` line inside pasted text does nothing.
- A pod id is letters and digits only, so it cannot change which site the request goes to.
- A model tag is a plain Ollama tag. A delete needs a second message with the word `confirm`.
- Nothing here starts, stops or pays for a pod. It talks only to a pod that already runs.
"""
from __future__ import annotations

import http.client
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

POD_PORT = 8000
ALIASES = ("cloud-coder", "runpod")
_COMMAND_RE = re.compile(r"^/models(?:\s+(\S+))?(?:\s+(\S+))?(?:\s+(\S+))?$", re.I)
_POD_ID_RE = re.compile(r"^[a-z0-9]{8,32}$")
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*(?:/[A-Za-z0-9][A-Za-z0-9._\-]*){0,2}(?::[A-Za-z0-9][A-Za-z0-9._\-]*)?$")
_POD_URL_RE = re.compile(r"https://([a-z0-9]{8,32})-\d+\.proxy\.runpod\.net", re.I)
HELP = ("Commands: `/models`, `/models use <tag>`, `/models pull <tag>`, `/models rm <tag>`, "
        "`/models id <pod_id>`.")
_PULLS: dict[str, str] = {}
_PULLS_LOCK = threading.Lock()


def parse(text: Any) -> tuple[str, str, str] | None:
    """Return (subcommand, argument, extra) when the whole message is a /models command, else None."""
    if not isinstance(text, str):
        return None
    match = _COMMAND_RE.match(text.strip())
    if not match:
        return None
    sub = (match.group(1) or "list").lower()
    return sub, match.group(2) or "", (match.group(3) or "").lower()


def last_user_text(messages: Any) -> str:
    """Text of the last message when the user wrote it. Text parts of a multi-part message are joined."""
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        return ""
    last = messages[-1]
    if last.get("role") != "user":
        return ""
    content = last.get("content")
    if isinstance(content, list):
        content = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return content if isinstance(content, str) else ""


def valid_pod_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_POD_ID_RE.match(value))


def valid_tag(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 200 and bool(_TAG_RE.match(value))


def resolve_pod_id(settings: dict[str, Any] | None, environ: dict[str, str] | None = None) -> str:
    """Pod id from, in order: the file named by settings `runpod_url_file` (the file the user's llama-swap
    bridge reads, so both use one source), settings `runpod_pod_id`, env RUNPOD_POD_ID. Empty when none is valid."""
    settings = settings if isinstance(settings, dict) else {}
    url_file = settings.get("runpod_url_file")
    if isinstance(url_file, str) and url_file.strip():
        try:
            with open(url_file.strip(), "r", encoding="utf-8") as handle:
                found = _POD_URL_RE.search(handle.read(2000))
            if found:
                return found.group(1).lower()
        except OSError:
            pass
    for value in (settings.get("runpod_pod_id"), (environ or {}).get("RUNPOD_POD_ID")):
        value = str(value or "").strip().lower()
        if valid_pod_id(value):
            return value
    return ""


def _base_url(pod_id: str) -> str:
    if not valid_pod_id(pod_id):
        raise ValueError("invalid pod id")
    return f"https://{pod_id}-{POD_PORT}.proxy.runpod.net"


def _request(url: str, payload: dict | None = None, method: str = "GET", timeout: float = 15) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"User-Agent": "atlas-chat"}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(4 * 1024 * 1024).decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        return exc.code, {"error": exc.read(4000).decode("utf-8", "replace")}
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except ValueError:
        parsed = {"error": raw[:300]}
    return status, parsed if isinstance(parsed, dict) else {}


def _error_text(result: dict) -> str:
    return " ".join(str(result.get("error") or result or "no detail").split())[:300]


def _list(base: str, pod_id: str) -> str:
    _code, tags = _request(f"{base}/api/tags", timeout=10)
    _code, running = _request(f"{base}/api/ps", timeout=10)
    models = [m for m in (tags.get("models") or []) if isinstance(m, dict) and m.get("name")]
    loaded = {m.get("name") for m in (running.get("models") or []) if isinstance(m, dict)}
    if not models:
        return f"No models on pod `{pod_id}` yet. Download one with `/models pull <tag>`."
    lines = [f"### Ollama models on pod `{pod_id}`", ""]
    for model in models:
        size_gb = round(float(model.get("size") or 0) / (1024 ** 3), 1)
        state = "**loaded**" if model["name"] in loaded else "on disk"
        lines.append(f"- `{model['name']}` ({size_gb} GB), {state}")
    lines += ["", HELP]
    return "\n".join(lines)


def _use(base: str, tag: str) -> str:
    for alias in ALIASES:
        code, result = _request(f"{base}/api/copy", {"source": tag, "destination": alias}, "POST", 15)
        if code != 200:
            return (f"Could not switch to `{tag}`: {_error_text(result)}. "
                    f"If the model is not on the pod, run `/models pull {tag}` first.")
    try:
        _request(f"{base}/api/generate", {"model": tag, "keep_alive": "24h"}, "POST", 90)
    except Exception:  # the names already point at the model; a slow load is not a failure
        return (f"`{', '.join(ALIASES)}` now use **`{tag}`**. The pod is still loading it, "
                "so the first reply can be slow.")
    return f"`{', '.join(ALIASES)}` now use **`{tag}`**. It is loaded on the pod."


def _pull_worker(base: str, tag: str, task_id: str, hub: Any, cancel: threading.Event, box: dict) -> None:
    status, error, last_status, last_time = "done", "", None, 0.0
    conn = None
    try:
        parts = urllib.parse.urlsplit(base)
        conn_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        conn = conn_type(parts.netloc, timeout=120)
        box["conn"] = conn  # Stop shuts this socket down, so a blocked read ends at once
        conn.request("POST", "/api/pull", body=json.dumps({"name": tag, "stream": True}).encode("utf-8"),
                     headers={"Content-Type": "application/json", "User-Agent": "atlas-chat"})
        resp = conn.getresponse()
        if resp.status != 200:
            status, error = "error", f"HTTP {resp.status}: {resp.read(300).decode('utf-8', 'replace')}"
        while status == "done" and not cancel.is_set():
            line = resp.readline(65536)
            if not line:
                break
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("error"):
                status, error = "error", str(row["error"])[:300]
                break
            row_status = str(row.get("status") or "")[:120]
            note = row_status
            total, done = row.get("total"), row.get("completed")
            if isinstance(total, (int, float)) and total > 0 and isinstance(done, (int, float)):
                note += f" {int(done * 100 / total)}% of {round(total / (1024 ** 3), 1)} GB"
            now = time.time()
            # A new step is always shown. Percent lines of one step are shown at most every 2 s.
            if note and (row_status != last_status or now - last_time >= 2.0):
                hub.append_output(task_id, note + "\n")
                last_status, last_time = row_status, now
        if cancel.is_set():
            status, error = "stopped", ""
    except Exception as exc:
        status, error = ("stopped", "") if cancel.is_set() else ("error", f"{type(exc).__name__}: {exc}"[:300])
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        with _PULLS_LOCK:
            _PULLS.pop(tag, None)
        hub.finish_task(task_id, status=status, error=error,
                        output_append="" if status != "done" else f"Pulled {tag}.\n")


def _stop_pull(cancel: threading.Event, box: dict) -> None:
    cancel.set()
    sock = getattr(box.get("conn"), "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _pull(base: str, pod_id: str, tag: str, hub: Any, conversation_id: str) -> str:
    if hub is None:
        return "Cannot start a download: the Live task list is not available."
    with _PULLS_LOCK:
        if tag in _PULLS:
            return f"`{tag}` is already downloading. See the Live sidebar, tab Background."
        task_id = f"pull_{int(time.time() * 1000)}"
        _PULLS[tag] = task_id
    cancel, box = threading.Event(), {}
    hub.start_task(task_id, kind="external", title=f"Pull {tag} onto pod {pod_id}",
                   command=f"/models pull {tag}", status="running", route="cloud",
                   conversation_id=conversation_id, stop_fn=lambda: _stop_pull(cancel, box))
    threading.Thread(target=_pull_worker, args=(base, tag, task_id, hub, cancel, box), daemon=True).start()
    return (f"Download of **`{tag}`** onto pod `{pod_id}` started. Progress and a Stop button are in the "
            "Live sidebar, tab Background. Large models take several minutes. The pod bills while it runs.")


def _remove(base: str, tag: str, extra: str) -> str:
    if extra != "confirm":
        return (f"This deletes `{tag}` from the pod's disk. It cannot be undone, the model must then be "
                f"downloaded again. To delete it, send: `/models rm {tag} confirm`")
    code, result = _request(f"{base}/api/delete", {"name": tag}, "DELETE", 30)
    return f"Deleted `{tag}` from the pod." if code == 200 else f"Could not delete `{tag}`: {_error_text(result)}"


def handle(text: Any, *, settings: dict[str, Any] | None = None, environ: dict[str, str] | None = None,
           save_setting: Callable[[str, str], None] | None = None, hub: Any = None,
           conversation_id: str = "") -> str | None:
    """Run a /models command. Return the reply text, or None when `text` is not such a command."""
    parsed = parse(text)
    if parsed is None:
        return None
    sub, arg, extra = parsed

    if sub == "help":
        return HELP
    if sub == "id":
        if not arg:
            current = resolve_pod_id(settings, environ) or "none"
            return f"Pod id now: `{current}`. To change it: `/models id <pod_id>`"
        pod = arg.strip("<>").lower()
        if not valid_pod_id(pod):
            return "That is not a pod id. A pod id is 8 to 32 letters and digits, for example the id in the RunPod console."
        if save_setting is None:
            return "Cannot save the pod id here."
        save_setting("runpod_pod_id", pod)
        note = ""
        if isinstance((settings or {}).get("runpod_url_file"), str) and (settings or {}).get("runpod_url_file").strip():
            note = " Note: `runpod_url_file` is set in settings.json and wins over this id while that file names a pod."
        return f"Pod id saved: **`{pod}`**.{note}"

    if sub not in ("list", "ls", "use", "switch", "pull", "rm", "delete"):
        return "Unknown `/models` command. " + HELP
    pod_id = resolve_pod_id(settings, environ)
    if not pod_id:
        return "No pod id is saved. Send `/models id <pod_id>` first."
    tag = arg.strip("<>")
    if sub not in ("list", "ls"):
        if not tag:
            return f"A model tag is missing. Example: `/models {sub} <tag>`"
        if not valid_tag(tag):
            return "That is not a model tag. A tag looks like `name:size` or `owner/name:size`."

    base = _base_url(pod_id)
    try:
        if sub in ("list", "ls"):
            return _list(base, pod_id)
        if sub in ("use", "switch"):
            return _use(base, tag)
        if sub == "pull":
            return _pull(base, pod_id, tag, hub, conversation_id)
        return _remove(base, tag, extra)
    except Exception as exc:
        return (f"The pod `{pod_id}` did not answer ({type(exc).__name__}). Check in the RunPod console that it "
                "runs and that the id is right (`/models id`).")


def completion_for(reply_text: str) -> dict[str, Any]:
    """An OpenAI-style completion, so the chat page shows and saves the reply like a model answer."""
    now = int(time.time())
    return {
        "id": f"atlas-models-{now}", "object": "chat.completion", "created": now, "model": "runpod-models",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply_text}, "finish_reason": "stop"}],
    }
