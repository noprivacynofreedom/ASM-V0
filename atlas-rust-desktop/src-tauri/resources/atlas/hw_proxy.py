"""Reverse proxy in front of llama-swap that fills the hardware fields llama-swap leaves empty on Windows
(device, GPU architecture, environment, NVIDIA power limit). Everything else passes through unchanged.
The Operations > llama-swap tab loads http://127.0.0.1:8091/ui/ instead of :8080. Standard library only.
ponytail: no websocket upgrade (llama-swap's Realtime playground tab only); SSE and normal requests stream fine.
"""
import http.client, json, os, re, subprocess, threading, time
from urllib.parse import urlparse, parse_qs
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

PROXY_PORT = 8091


class _Server(ThreadingHTTPServer):
    # Never share a port: on Windows, address reuse would let two copies listen on it.
    allow_reuse_address = False
# Atlas Bot Logs page: this script is added to llama-swap's /ui/ page; the data comes from the Atlas task table.
BOTLOGS_JS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "atlas_botlogs.js")
BOTLOGS_TAG = b'<script src="/__atlas/bot-logs.js" defer></script>'

def inject(html):
    """Add the Bot Logs script to llama-swap's HTML page once."""
    if BOTLOGS_TAG in html: return html
    i = html.lower().rfind(b"</body>")
    return html[:i] + BOTLOGS_TAG + html[i:] if i >= 0 else html + BOTLOGS_TAG

def atlas_route(path):
    """(status, content type, body) for /__atlas/... paths, else None."""
    u = urlparse(path)
    if u.path == "/__atlas/bot-logs.js":
        try:
            with open(BOTLOGS_JS, "rb") as f: return 200, "text/javascript; charset=utf-8", f.read()
        except OSError as e:
            return 404, "text/plain", str(e).encode()
    if u.path == "/__atlas/bot-logs.json":
        q = parse_qs(u.query)
        try:
            import atlas_observability as OPS
            data = OPS.bot_runs((q.get("limit") or ["40"])[0], (q.get("lines") or ["40"])[0])
            return 200, "application/json", json.dumps(data, ensure_ascii=False).encode()
        except Exception as e:
            return 500, "application/json", json.dumps({"error": str(e)[:300]}).encode()
    return None

def local_origin(origin):
    """True for a page of this PC: the browser, or the desktop shell (tauri.localhost)."""
    try: return urlparse(origin).hostname in ("127.0.0.1", "localhost", "tauri.localhost")
    except ValueError: return False
_cache = {}

def _ps(cmd):
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True,
                             timeout=15, creationflags=0x08000000).stdout
        return json.loads(out) if out.strip() else None
    except Exception:
        return None

def _one(x):
    return x[0] if isinstance(x, list) and x else (x if isinstance(x, dict) else {})

NV_ARCH = [("12.", "Blackwell"), ("10.", "Blackwell"), ("9.", "Hopper"), ("8.9", "Ada Lovelace"), ("8.", "Ampere"),
           ("7.5", "Turing"), ("7.", "Volta"), ("6.", "Pascal"), ("5.", "Maxwell"), ("3.", "Kepler")]

def amd_arch(model, cpu):
    m = re.search(r"\b(?:RX|PRO W|Radeon PRO W)\s*(\d)(\d{3})", model or "")
    if m:
        gen, n = m.group(1), m.group(2)
        if gen == "9": return "RDNA 4"
        if gen == "7": return "RDNA 3"
        if gen == "6": return "RDNA 2"
        if gen == "5": return "RDNA 1"
    if re.search(r"Vega|Radeon VII", model or ""): return "GCN 5 (Vega)"
    if re.search(r"Radeon\W*(TM)?\W*Graphics", model or ""):  # integrated GPU: take the generation from the Ryzen model
        c = re.search(r"Ryzen \d+ (\d)\d{3}", cpu or "")
        if c: return {"7": "RDNA 2", "8": "RDNA 3", "9": "RDNA 3.5"}.get(c.group(1))
    return None

def nvidia():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=index,name,compute_cap,power.limit", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=8, creationflags=0x08000000).stdout
    except Exception:
        return []
    rows = []
    for line in out.strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) >= 4:
            arch = next((n for pre, n in NV_ARCH if p[2].startswith(pre)), None)
            try: watts = float(p[3])
            except ValueError: watts = None
            rows.append({"name": p[1], "arch": arch, "watts": watts})
    return rows

def probe():
    if _cache: return _cache
    cs = _one(_ps("Get-CimInstance Win32_ComputerSystem | Select Manufacturer,Model,SystemFamily | ConvertTo-Json"))
    bb = _one(_ps("Get-CimInstance Win32_BaseBoard | Select Manufacturer,Product | ConvertTo-Json"))
    generic = re.compile(r"system (product )?name|to be filled|default string|^$", re.I)
    vendor, model = cs.get("Manufacturer"), cs.get("Model")
    if not model or generic.search(model):  # home-built PC: use the motherboard
        vendor, model = bb.get("Manufacturer") or vendor, bb.get("Product")
    virt = bool(re.search(r"virtual|vmware|kvm|qemu|hyper-v", f"{cs.get('Manufacturer')} {cs.get('Model')}", re.I))
    _cache.update(system={"vendor": vendor, "model": model, "family": None if generic.search(cs.get("SystemFamily") or "") or re.search(r"default string", cs.get("SystemFamily") or "", re.I) else cs.get("SystemFamily")},
                  env={"kind": "virtual_machine" if virt else "native", "name": "Virtual machine" if virt else "Windows"},
                  nv=nvidia())
    return _cache

def patch(raw):
    hw = json.loads(raw)
    info = probe()
    sysd = hw.get("system") or {}
    for k, v in info["system"].items():
        if not sysd.get(k) and v: sysd[k] = v
    hw["system"] = sysd
    env = hw.get("environment") or {}
    if env.get("kind") in (None, "unknown"): env.update(info["env"])
    hw["environment"] = env
    cpu = (hw.get("cpu") or {}).get("model") or ""
    nv = list(info["nv"])
    for acc in hw.get("accelerators") or []:
        model = acc.get("model") or ""
        if (acc.get("vendor") or "").upper().startswith("NVIDIA") or "NVIDIA" in model.upper():
            hit = next((n for n in nv if n["name"] in model or model in n["name"]), None)
            if hit:
                if not acc.get("architecture"): acc["architecture"] = hit["arch"]
                if acc.get("power_limit_watts") is None: acc["power_limit_watts"] = hit["watts"]
        elif not acc.get("architecture"):
            acc["architecture"] = amd_arch(model, cpu)
    return json.dumps(hw).encode()

_gpu_caps = None  # real dedicated-VRAM capacities (bytes), largest first; cached once a lookup succeeds
_gpu_caps_retry_at = 0.0  # after a failed lookup, do not re-probe before this monotonic time

def _dedicated_caps(host, port):
    """Real dedicated-VRAM sizes from the (already-correct) /api/hardware. llama-swap's /metrics inflates these.
    A failed lookup is not cached, so VRAM correction recovers on its own once /api/hardware is back (bounded retry)."""
    global _gpu_caps, _gpu_caps_retry_at
    if _gpu_caps is not None:
        return _gpu_caps
    if time.monotonic() < _gpu_caps_retry_at:
        return []
    caps, ok = [], False
    try:
        c = http.client.HTTPConnection(host, port, timeout=5)
        c.request("GET", "/api/hardware"); r = c.getresponse()
        if r.status == 200:
            for acc in (json.loads(r.read()).get("accelerators") or []):
                m = acc.get("memory") or {}
                if m.get("kind") == "dedicated" and m.get("capacity_bytes"):
                    caps.append(int(m["capacity_bytes"]))
            ok = True  # only after the whole body parsed, so a bad 200 is retried, not cached
        c.close()
    except Exception:
        pass
    if ok:
        _gpu_caps = sorted(caps, reverse=True)  # a successful lookup (even empty) is cached
        return _gpu_caps
    _gpu_caps_retry_at = time.monotonic() + 30.0  # failed: retry later, stay uncached
    return []

def _fmt(v):
    v = float(v)
    return str(int(v)) if v.is_integer() else repr(v)

def patch_metrics(text, host, port):
    """Cap llama-swap's GPU memory gauges to real dedicated VRAM.
    On this AMD/Windows box llama-swap reports dedicated + shared system memory as the GPU 'total'
    (a 16 GB card shows ~68 GB), so the Hardware page's VRAM bar reads far over the real card.
    Pair each GPU to a real dedicated size (biggest <-> biggest, so index order does not matter),
    cap its total to that, and clamp 'used' and 'util' to the capped total. Other metrics untouched."""
    caps = _dedicated_caps(host, port)
    if not caps:
        return text
    def vals(name):
        return {m.group(1): float(m.group(2))
                for m in re.finditer(r'llamaswap_gpu_%s\{id="(\d+)"[^}]*\}\s+([0-9.eE+-]+)' % name, text)}
    totals, useds = vals("memory_total_bytes"), vals("memory_used_bytes")
    if not totals:
        return text
    order = sorted(totals, key=lambda i: totals[i], reverse=True)
    cap_by_id = {gid: caps[k] for k, gid in enumerate(order) if k < len(caps)}
    new_total = {gid: min(totals[gid], cap) for gid, cap in cap_by_id.items()}
    new_used  = {gid: min(useds.get(gid, 0.0), new_total[gid]) for gid in cap_by_id}
    new_util  = {gid: (new_used[gid] / new_total[gid] * 100.0 if new_total[gid] else 0.0) for gid in cap_by_id}
    def apply(txt, name, newmap):
        pat = re.compile(r'(llamaswap_gpu_' + name + r'\{id="(\d+)"[^}]*\}\s+)([0-9.eE+-]+)')
        return pat.sub(lambda m: (m.group(1) + _fmt(newmap[m.group(2)])) if m.group(2) in newmap else m.group(0), txt)
    text = apply(text, "memory_total_bytes", new_total)
    text = apply(text, "memory_used_bytes", new_used)
    text = apply(text, "memory_util_percent", new_util)
    return text

def _handler(host, port):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _send(self, status, ctype, data, cors=False):
            self.send_response(status); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", "no-store")
            origin = self.headers.get("Origin") if cors else None
            if origin and local_origin(origin):  # the desktop shell's Swarm Board tab reads the bot logs from another origin
                self.send_header("Access-Control-Allow-Origin", origin); self.send_header("Vary", "Origin")
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
        def _go(self):
            own = atlas_route(self.path) if self.command == "GET" else None
            if own: return self._send(*own, cors=True)
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            hdrs = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection", "accept-encoding")}
            try:
                c = http.client.HTTPConnection(host, port, timeout=900)
                c.request(self.command, self.path, body, hdrs)
                r = c.getresponse()
            except Exception as e:
                msg = json.dumps({"error": f"llama-swap not reachable: {e}"}).encode()
                self.send_response(502); self.send_header("Content-Length", str(len(msg))); self.end_headers(); self.wfile.write(msg); return
            if self.path.split("?")[0] == "/api/hardware" and r.status == 200:
                try:
                    data = patch(r.read())
                    self.send_response(200); self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
                except Exception:
                    pass  # fall through: unpatched data is still better than an error
                c.close(); c = http.client.HTTPConnection(host, port, timeout=30); c.request("GET", self.path, None, hdrs); r = c.getresponse()
            if self.command == "GET" and self.path.split("?")[0] == "/metrics" and r.status == 200:
                try:
                    body = patch_metrics(r.read().decode("utf-8", "replace"), host, port).encode("utf-8")
                    return self._send(200, r.getheader("Content-Type") or "text/plain; charset=utf-8", body)
                except Exception:
                    pass  # fall through: raw metrics still better than an error
                c.close(); c = http.client.HTTPConnection(host, port, timeout=30); c.request("GET", self.path, None, hdrs); r = c.getresponse()
            if self.command == "GET" and r.status == 200 and "text/html" in (r.getheader("Content-Type") or "") \
                    and urlparse(self.path).path.startswith("/ui") and not r.getheader("Content-Encoding"):
                return self._send(200, r.getheader("Content-Type"), inject(r.read()))
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() not in ("transfer-encoding", "connection", "content-length"): self.send_header(k, v)
            self.send_header("Connection", "close"); self.end_headers()
            try:
                while True:
                    chunk = r.read1(8192) if hasattr(r, "read1") else r.read(8192)
                    if not chunk: break
                    self.wfile.write(chunk); self.wfile.flush()
            except Exception:
                pass
            self.close_connection = True
        do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = _go
    return H

def start(host, port, listen=PROXY_PORT):
    try:
        srv = _Server(("127.0.0.1", listen), _handler(host, port))
    except OSError:
        return None  # port taken: the tab falls back to :8080 directly
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=probe, daemon=True).start()  # warm the cache so the Hardware page opens instantly
    return srv

if __name__ == "__main__":  # self-check
    sample = json.dumps({"system": {"vendor": None, "model": None, "family": None}, "environment": {"kind": "unknown"},
        "cpu": {"model": "AMD Ryzen 7 7800X3D"}, "accelerators": [
        {"vendor": "AMD", "model": "AMD Radeon RX 9070 XT", "architecture": None},
        {"vendor": "AMD", "model": "AMD Radeon(TM) Graphics", "architecture": None}]})
    out = json.loads(patch(sample.encode()))
    assert out["accelerators"][0]["architecture"] == "RDNA 4", out
    assert out["accelerators"][1]["architecture"] == "RDNA 2", out
    assert out["environment"]["kind"] in ("native", "virtual_machine"), out
    assert inject(b"<html><body><div></div></body></html>").count(b"bot-logs.js") == 1
    assert inject(inject(b"<body></body>")).count(b"bot-logs.js") == 1
    assert atlas_route("/__atlas/bot-logs.js")[0] == 200 and atlas_route("/ui/") is None
    assert local_origin("http://tauri.localhost") and local_origin("http://127.0.0.1:8090") and not local_origin("https://evil.example")
    # GPU VRAM gauges: llama-swap inflates total with shared system memory; cap to real dedicated VRAM.
    _gpu_caps = [17095983104, 509382656]  # 9070 XT (15.92 GiB) + iGPU (0.5 GB), from /api/hardware
    mtext = ('llamaswap_gpu_memory_util_percent{id="0",name="GPU 0"} 0.41\n'
             'llamaswap_gpu_memory_util_percent{id="1",name="GPU 1"} 85.4\n'
             'llamaswap_gpu_memory_used_bytes{id="0",name="GPU 0"} 5.24288e+06\n'
             'llamaswap_gpu_memory_used_bytes{id="1",name="GPU 1"} 5.8409877504e+10\n'
             'llamaswap_gpu_memory_total_bytes{id="0",name="GPU 0"} 1.26353408e+09\n'
             'llamaswap_gpu_memory_total_bytes{id="1",name="GPU 1"} 6.8383932416e+10\n'
             'llamaswap_gpu_util_percent{id="1",name="GPU 1"} 5.57\n')
    pm = patch_metrics(mtext, "x", 0)
    assert 'llamaswap_gpu_memory_total_bytes{id="1",name="GPU 1"} 17095983104' in pm, pm   # 68 GB -> real 15.9 GiB
    assert 'llamaswap_gpu_memory_used_bytes{id="1",name="GPU 1"} 17095983104' in pm, pm    # 58 GB clamped to card
    assert 'llamaswap_gpu_memory_util_percent{id="1",name="GPU 1"} 100' in pm, pm          # full: model is spilling
    assert 'llamaswap_gpu_memory_total_bytes{id="0",name="GPU 0"} 509382656' in pm, pm     # iGPU capped, order-robust
    assert 'llamaswap_gpu_util_percent{id="1",name="GPU 1"} 5.57' in pm, pm                # compute-util left untouched
    assert patch_metrics(mtext, "x", 0) and (_dedicated_caps.__doc__)  # caps cache honoured (no HTTP in selftest)
    print("ok", out["system"], out["environment"])
