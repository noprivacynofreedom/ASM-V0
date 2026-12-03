"""Auto-fit: choose -ngl / --n-cpu-moe / -c for any .gguf so it loads inside the GPU with VRAM to spare.
Standard library only (runs in the bundled Python).

  python model_fit.py --runtime <resources\\atlas> --data <data folder> --model <file.gguf or name> [--measure]

Steps
  1. plan     llama.cpp answers "how much memory does this setting need" itself: `llama-fit-params --fit-print on`
              loads no weights and takes under a second. The search keeps the wanted context and moves MoE expert
              weights to the CPU (--n-cpu-moe) until the GPU part fits with the target left free. A dense model
              gets a smaller context first, then fewer GPU layers.
  2. measure  (--measure) start llama-server with those flags on a spare port, read the dedicated and shared GPU
              memory of that process, its RAM, and tok/s from one short prompt. When the target is missed, the
              shortfall is added to the reserve and the plan runs again (at most --tries times). When it passes,
              the gap between estimate and real use is known: one tighter plan is loaded and kept if it passes too.
  3. save     <data>/model-map.json gets {"fit": {<file name>: {...}}}. model_discovery.apply_fits writes the flags
              into the llama-swap config Atlas generates at the next start.
A config the user wrote by hand (--config) is only read. The proposed line is printed, never written.

Free VRAM comes from the Windows GPU counters, not from llama.cpp: its own "free" number ignores what other
programs hold (see real_free). The fit is made for the programs open at that moment, so run it with the usual ones open.
--as-is checks the flags a config has now, without choosing new ones. Nothing is saved then.
"""
import argparse
import ctypes
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import model_discovery as md

TARGET_FREE_MIB = 2048   # VRAM to leave free on the card (the old hand rule: --fit-target 2048)
EST_MARGIN_MIB = 256     # allowance for what the estimate cannot see (driver overhead, draft heads)
SPILL_MIB = 512          # shared GPU memory beyond the CPU part of the model, above this = it spilled out of the card
RAM_LOW_MIB = 1024       # PC RAM left free while the model is loaded: below this the report warns
TIGHTEN_SAFETY_MIB = 128  # kept back when a passed run shows the estimate was too high and the plan is tightened
CTX_WANT = 32768
CTX_MIN = 8192
CTX_LADDER = (32768, 24576, 16384, 12288, 8192, 4096)
FULL_NGL = 99
# Flags of a model block when no config names the file yet (same as model_discovery.extra_model_blocks).
DEFAULT_EXTRA = [("-fa", "on"), ("-np", "1"), ("--jinja", None), ("--load-mode", "none")]
PROMPT = ("# Python module\n" + "def add(a, b):\n    \"\"\"Return the sum of a and b.\"\"\"\n    return a + b\n\n"
          "def mean(values):\n    \"\"\"Return the average of a list of numbers.\"\"\"\n    total = 0\n"
          "    for v in values:\n        total = add(total, v)\n    return total / len(values)\n\n") * 6 + "def median(values):\n"
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


# ------------------------------------------------------------------ .gguf header

_SCALAR = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}


def gguf_meta(path):
    """Numbers, booleans and short strings from the key/value header of a .gguf file. Arrays are skipped."""
    out = {}
    with open(path, "rb") as f:
        if f.read(4) != b"GGUF":
            raise ValueError(f"not a GGUF file: {path}")
        f.read(4)  # version
        _tensors, n_kv = struct.unpack("<QQ", f.read(16))

        def text():
            (n,) = struct.unpack("<Q", f.read(8))
            return f.read(n)

        for _ in range(n_kv):
            key = text().decode("utf-8", "replace")
            (kind,) = struct.unpack("<I", f.read(4))
            if kind in _SCALAR:
                fmt = _SCALAR[kind]
                out[key] = struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]
            elif kind == 8:
                raw = text()
                if len(raw) <= 256:
                    out[key] = raw.decode("utf-8", "replace")
            elif kind == 9:
                item, count = struct.unpack("<IQ", f.read(12))
                if item in _SCALAR:
                    f.seek(count * struct.calcsize(_SCALAR[item]), 1)
                elif item == 8:
                    for _ in range(count):
                        text()
                else:
                    raise ValueError(f"unsupported array in {path}: {key}")
            else:
                raise ValueError(f"unsupported value type {kind} in {path}: {key}")
    return out


def model_info(path):
    """What the search needs to know about a model file. Unknown values are 0."""
    path = Path(path)
    info = {"file": path.name, "arch": "", "n_layer": 0, "n_ctx_train": 0, "experts": 0, "size_bytes": 0}
    try:
        info["size_bytes"] = path.stat().st_size
        shard = md.SHARD.search(path.name)
        if shard:  # a split model: add the other parts
            stem = path.name[:shard.start()]
            info["size_bytes"] = sum(p.stat().st_size for p in path.parent.glob(stem + "-*-of-*.gguf"))
        meta = gguf_meta(path)
    except (OSError, ValueError, struct.error):
        return info
    arch = str(meta.get("general.architecture") or "")
    info["arch"] = arch
    for key, name in (("n_layer", "block_count"), ("n_ctx_train", "context_length"), ("experts", "expert_count")):
        value = meta.get(f"{arch}.{name}")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            info[key] = value
    return info


# ------------------------------------------------------------------ llama.cpp tools

def _run(argv, timeout=120):
    """(exit code, stdout, stderr) of a short tool run."""
    try:
        done = subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return done.returncode, done.stdout or "", done.stderr or ""


def llama_tools(runtime, llama_dir=None):
    """{'server': path, 'fit': path or None} for the llama.cpp build Atlas starts."""
    if llama_dir:
        server = Path(llama_dir) / "llama-server.exe"
        if not server.is_file():
            server = Path(llama_dir) / "llama-server"
    else:
        server = md.server_exe(runtime)
    if server is None or not Path(server).is_file():
        return {"server": None, "fit": None}
    fit = Path(server).with_name(Path(server).name.replace("llama-server", "llama-fit-params"))
    return {"server": Path(server), "fit": fit if fit.is_file() else None}


_DEVICE_LINE = re.compile(r"(?m)^\s*(\S+):\s*(.*?)\s*\((\d+)\s*MiB,\s*(\d+)\s*MiB free\)\s*$")


def parse_devices(text):
    return [{"id": m.group(1), "name": m.group(2), "total_mib": int(m.group(3)), "free_mib": int(m.group(4))}
            for m in _DEVICE_LINE.finditer(text or "")]


def list_devices(server, run=_run):
    """The GPUs llama.cpp sees, with total and free memory in MiB."""
    code, out, err = run([server, "--list-devices"], 30)
    return parse_devices(out + "\n" + err)


_EST_LINE = re.compile(r"(?m)^(\S+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$")
_BAD_ARG = re.compile(r"invalid argument:\s*(\S+)")


def estimate(fit_exe, model, ngl, n_cpu_moe, ctx, extra, run=_run):
    """Ask llama-fit-params how much memory one setting needs. No weights are loaded.
    `extra` = the other flags as llama-server will get them. Returns {'gpu': {device: MiB}, 'host': MiB,
    'skipped': [flags the tool does not know]} or None.
    Server-only flags (--jinja, --spec-type, --mmproj ...) are dropped one by one when the tool rejects them."""
    pairs = [(f, v) for f, v in extra if f != "--mmproj"]
    skipped = []
    for _ in range(len(pairs) + 1):
        argv = [fit_exe, "-m", model, "-c", ctx, "-ngl", ngl, "--fit-print", "on"]
        if n_cpu_moe:
            argv += ["--n-cpu-moe", n_cpu_moe]
        for flag, value in pairs:
            argv += [flag] if value is None else [flag, value]
        code, out, err = run(argv, 180)
        bad = _BAD_ARG.search(err or "") or _BAD_ARG.search(out or "")
        if bad and any(f == bad.group(1) for f, _ in pairs):
            skipped.append(bad.group(1))
            pairs = [(f, v) for f, v in pairs if f != bad.group(1)]
            continue
        rows = _EST_LINE.findall(out or "")
        if code != 0 or not rows:
            return None
        gpu, host = {}, 0
        for name, weights, context, compute in rows:
            total = int(weights) + int(context) + int(compute)
            if name.lower() in ("host", "cpu"):
                host += total
            else:
                gpu[name] = gpu.get(name, 0) + total
        return {"gpu": gpu, "host": host, "skipped": skipped}
    return None


# ------------------------------------------------------------------ plan

def plan(info, devices, est, ctx_want=CTX_WANT, ctx_min=CTX_MIN, target=TARGET_FREE_MIB, margin=EST_MARGIN_MIB,
         reserve=0, extra_gpu_mib=0):
    """Choose ngl / n_cpu_moe / ctx. `est(ngl, n_cpu_moe, ctx)` returns an estimate() result.
    `reserve` is extra MiB to keep free (grows when a measured run missed the target).
    `extra_gpu_mib` is GPU memory the estimate cannot see (the vision projector file).
    Returns a dict, or None when llama.cpp gave no estimate."""
    free = {d["id"]: d["free_mib"] for d in devices}
    cache = {}

    def ask(ngl, moe, ctx):
        key = (ngl, moe, ctx)
        if key not in cache:
            cache[key] = est(ngl, moe, ctx)
        return cache[key]

    def need(e):
        return sum(e["gpu"].values()) + extra_gpu_mib

    def fits(e):
        if e is None:
            return False
        if not e["gpu"]:
            return True
        room = sum(free.get(dev, min(free.values()) if free else 0) for dev in e["gpu"])
        return need(e) + reserve + margin + target * len(e["gpu"]) <= room

    n_layer = info.get("n_layer") or 0
    moe_model = bool(info.get("experts")) and n_layer > 0
    top = min(ctx_want, info["n_ctx_train"]) if info.get("n_ctx_train") else ctx_want
    low = min(ctx_min, top)
    ladder = [top] + [c for c in CTX_LADDER if low <= c < top]
    if ask(FULL_NGL, 0, ladder[-1]) is None:
        return None

    def result(ngl, moe, ctx, why):
        e = ask(ngl, moe, ctx)
        return {"ngl": ngl, "n_cpu_moe": moe, "ctx": ctx, "why": why,
                "estimate": {"gpu_mib": need(e), "host_mib": e["host"], "devices": dict(e["gpu"]),
                             "free_before_mib": {d: free.get(d) for d in e["gpu"]}, "skipped_flags": e["skipped"]}}

    for ctx in ladder:
        if fits(ask(FULL_NGL, 0, ctx)):
            return result(FULL_NGL, 0, ctx, "all on the GPU" if ctx == top else "all on the GPU, context reduced")
        if moe_model and fits(ask(FULL_NGL, n_layer, ctx)):
            lo, hi = 1, n_layer  # smallest number of layers whose experts go to the CPU
            while lo < hi:
                mid = (lo + hi) // 2
                if fits(ask(FULL_NGL, mid, ctx)):
                    hi = mid
                else:
                    lo = mid + 1
            return result(FULL_NGL, lo, ctx, f"experts of {lo} of {n_layer} layers on the CPU")
    # Nothing fits whole: smallest context, all experts on the CPU, then as many layers on the GPU as fit.
    ctx = ladder[-1]
    moe = n_layer if moe_model else 0
    lo, hi = 0, (n_layer + 1) if n_layer else FULL_NGL
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(ask(mid, moe, ctx)):
            lo = mid
        else:
            hi = mid - 1
    if ask(lo, moe, ctx) is None:
        return None
    return result(lo, moe, ctx, f"only {lo} layers fit on the GPU")


def fit_args(fit):
    """The three flags a fit owns, as text."""
    moe = f" --n-cpu-moe {fit['n_cpu_moe']}" if fit.get("n_cpu_moe") else ""
    return f"-ngl {fit['ngl']}{moe} -c {fit['ctx']}"


# ------------------------------------------------------------------ measure (real load)

class _Value(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("long_value", ctypes.c_long), ("double_value", ctypes.c_double), ("large_value", ctypes.c_longlong)]
    _anonymous_ = ("u",)
    _fields_ = [("status", ctypes.c_uint32), ("u", _U)]


class _Item(ctypes.Structure):
    _fields_ = [("name", ctypes.c_wchar_p), ("value", _Value)]


class Counters:
    """Windows GPU memory counters (PDH, English names, so any Windows language works). read() -> {key: {instance: MiB}}."""
    PATHS = {"proc_dedicated": r"\GPU Process Memory(*)\Dedicated Usage", "proc_shared": r"\GPU Process Memory(*)\Shared Usage",
             "adapter_dedicated": r"\GPU Adapter Memory(*)\Dedicated Usage", "adapter_shared": r"\GPU Adapter Memory(*)\Shared Usage"}

    def __init__(self):
        self.handles, self.query, self.pdh = {}, None, None
        if os.name != "nt":
            return
        try:
            pdh = ctypes.WinDLL("pdh")
            pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            pdh.PdhGetFormattedCounterArrayW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                                         ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
            for fn in (pdh.PdhOpenQueryW, pdh.PdhAddEnglishCounterW, pdh.PdhCollectQueryData, pdh.PdhCloseQuery,
                       pdh.PdhGetFormattedCounterArrayW):
                fn.restype = ctypes.c_uint32
            query = ctypes.c_void_p()
            if pdh.PdhOpenQueryW(None, None, ctypes.byref(query)) != 0:
                return
            for key, path in self.PATHS.items():
                handle = ctypes.c_void_p()
                if pdh.PdhAddEnglishCounterW(query, path, None, ctypes.byref(handle)) == 0:
                    self.handles[key] = handle
            self.pdh, self.query = pdh, query
        except (OSError, AttributeError):
            self.handles = {}

    def read(self):
        out = {key: {} for key in self.PATHS}
        if not self.handles:
            return out
        self.pdh.PdhCollectQueryData(self.query)
        for key, handle in self.handles.items():
            size, count = ctypes.c_uint32(0), ctypes.c_uint32(0)
            first = self.pdh.PdhGetFormattedCounterArrayW(handle, 0x400, ctypes.byref(size), ctypes.byref(count), None)
            if first != 0x800007D2 or not size.value:  # PDH_MORE_DATA
                continue
            buf = ctypes.create_string_buffer(size.value)
            if self.pdh.PdhGetFormattedCounterArrayW(handle, 0x400, ctypes.byref(size), ctypes.byref(count), buf) != 0:
                continue
            items = ctypes.cast(buf, ctypes.POINTER(_Item))
            for i in range(count.value):
                name = items[i].name or ""
                out[key][name] = out[key].get(name, 0) + items[i].value.large_value // (1024 * 1024)
        return out

    def close(self):
        if self.pdh and self.query:
            self.pdh.PdhCloseQuery(self.query)
            self.query = None


def gpu_use(sample, pid):
    """From one Counters.read(): the model process's dedicated/shared MiB and the total use of the card it sits on."""
    tag = f"pid_{pid}_"
    mine = {k: v for k, v in sample.get("proc_dedicated", {}).items() if k.startswith(tag)}
    if not mine:
        return {}
    instance = max(mine, key=mine.get)
    adapter = instance[len(tag):]  # luid_0x..._0x..._phys_0
    shared = sum(v for k, v in sample.get("proc_shared", {}).items() if k.startswith(tag))
    return {"vram_mib": sum(mine.values()), "shared_mib": shared, "card": adapter,
            "card_used_mib": sample.get("adapter_dedicated", {}).get(adapter),
            "card_shared_mib": sample.get("adapter_shared", {}).get(adapter)}


class _Luid(ctypes.Structure):
    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_int32)]


class _CardDesc(ctypes.Structure):
    _fields_ = [("name", ctypes.c_wchar * 128), ("vendor", ctypes.c_uint32), ("device", ctypes.c_uint32),
                ("subsys", ctypes.c_uint32), ("revision", ctypes.c_uint32), ("dedicated", ctypes.c_size_t),
                ("dedicated_system", ctypes.c_size_t), ("shared_system", ctypes.c_size_t), ("luid", _Luid),
                ("flags", ctypes.c_uint32)]


def graphics_cards():
    """[{'name', 'luid', 'total_mib'}] from DXGI: links a card's name to its counter instance. [] off Windows."""
    if os.name != "nt":
        return []
    out = []

    def call(obj, index, *argtypes):
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p, *argtypes)(table[index])

    try:
        dxgi = ctypes.WinDLL("dxgi")
        dxgi.CreateDXGIFactory1.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        dxgi.CreateDXGIFactory1.restype = ctypes.c_uint32
        iid = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le)
        factory = ctypes.c_void_p()
        if dxgi.CreateDXGIFactory1(iid, ctypes.byref(factory)) != 0 or not factory:
            return out
        for index in range(16):
            card = ctypes.c_void_p()
            if call(factory, 12, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))(factory, index, ctypes.byref(card)) != 0 or not card:
                break  # EnumAdapters1: no more cards
            desc = _CardDesc()
            if call(card, 10, ctypes.POINTER(_CardDesc))(card, ctypes.byref(desc)) == 0 and not desc.flags & 2:  # 2 = software
                out.append({"name": desc.name, "total_mib": desc.dedicated // (1024 * 1024),
                            "luid": f"luid_0x{desc.luid.high & 0xFFFFFFFF:08X}_0x{desc.luid.low:08X}_phys_0"})
            call(card, 2)(card)  # Release
        call(factory, 2)(factory)
    except (OSError, AttributeError, ValueError):
        pass
    return out


def real_free(devices, sample, cards):
    """Free VRAM per device from the Windows counters instead of llama.cpp's own number.
    Measured 2026-11-28 on an RX 9070 XT: llama.cpp said 15427 MiB free while other programs held 3223 MiB of the
    16304 MiB card. A plan made from that number overfills the card. A device that cannot be matched keeps its number."""
    used = {k.lower(): v for k, v in sample.get("adapter_dedicated", {}).items()}
    out = []
    for d in devices:
        d = dict(d)
        name = d["name"].strip().lower()
        card = next((c for c in cards if c["name"].strip().lower() == name), None) \
            or next((c for c in cards if c["total_mib"] and c["total_mib"] == d["total_mib"]), None)
        if card and card["luid"].lower() in used:
            d.update({"free_reported_mib": d["free_mib"], "used_mib": used[card["luid"].lower()], "card": card["luid"],
                      "free_mib": max(d["total_mib"] - used[card["luid"].lower()], 0)})
        out.append(d)
    return out


def gpu_state(server):
    """list_devices() with the free memory corrected by the Windows counters."""
    devices = list_devices(server)
    if not devices or os.name != "nt":
        return devices
    counters = Counters()
    try:
        return real_free(devices, counters.read(), graphics_cards())
    finally:
        counters.close()


class _MemCounters(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32)] + [
        (name, ctypes.c_size_t) for name in ("peak_ws", "ws", "q1", "q2", "q3", "q4", "pagefile", "peak_pagefile", "private")]


class _MemStatus(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
        (name, ctypes.c_uint64) for name in ("total", "avail", "page_total", "page_avail", "virt_total", "virt_avail", "ext")]


def ram_use(pid):
    """{'ram_mib': working set, 'ram_private_mib': commit, 'ram_free_mib': free on the PC}. Empty off Windows."""
    if os.name != "nt":
        return {}
    out = {}
    try:
        k32 = ctypes.WinDLL("kernel32")
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k32.OpenProcess(0x1010, False, int(pid))  # QUERY_LIMITED_INFORMATION | VM_READ
        if handle:
            mem = _MemCounters()
            mem.cb = ctypes.sizeof(mem)
            if k32.K32GetProcessMemoryInfo(handle, ctypes.byref(mem), mem.cb):
                out["ram_mib"] = mem.ws // (1024 * 1024)
                out["ram_private_mib"] = mem.private // (1024 * 1024)
            k32.CloseHandle(handle)
        status = _MemStatus()
        status.length = ctypes.sizeof(status)
        if k32.GlobalMemoryStatusEx(ctypes.byref(status)):
            out["ram_free_mib"] = status.avail // (1024 * 1024)
    except (OSError, AttributeError):
        pass
    return out


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never send 127.0.0.1 through a proxy


def _http(url, body=None, timeout=10):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    with _OPENER.open(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def server_argv(server, port, model, fit, extra):
    argv = [str(server), "--host", "127.0.0.1", "--port", str(port), "-m", str(model), "-ngl", str(fit["ngl"])]
    if fit.get("n_cpu_moe"):
        argv += ["--n-cpu-moe", str(fit["n_cpu_moe"])]
    argv += ["-c", str(fit["ctx"])]
    for flag, value in extra:
        argv += [flag] if value is None else [flag, str(value).strip('"')]
    return argv


_BUFFER_LINE = re.compile(r"(\w+) (model|KV|compute) buffer size\s*=\s*([\d.]+) MiB")


def measure(server, model, fit, extra, n_predict=128, load_timeout=300, log_path=None):
    """Load the model for real with the chosen flags, read memory and speed, stop it again.
    This uses the GPU: nothing else should be loaded while it runs."""
    port = _free_port()
    argv = server_argv(server, port, model, fit, extra)
    log_path = Path(log_path) if log_path else Path(tempfile.gettempdir()) / f"atlas-model-fit-{port}.log"
    out = {"cmd": " ".join(md.arg(a) if i == 0 or "/" in a or "\\" in a else a for i, a in enumerate(argv[5:], 5))}
    counters = Counters()
    before = counters.read().get("adapter_dedicated", {})
    started = time.time()
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        try:
            base = f"http://127.0.0.1:{port}"
            while True:
                if proc.poll() is not None:
                    out["error"] = f"llama-server stopped during load (exit {proc.returncode})"
                    break
                if time.time() - started > load_timeout:
                    out["error"] = f"model did not load in {load_timeout} s"
                    break
                try:
                    if _http(base + "/health", timeout=3)[0] == 200:
                        break
                except (urllib.error.URLError, OSError, ValueError):
                    pass
                time.sleep(0.5)
            if "error" not in out:
                out["load_s"] = round(time.time() - started, 1)
                try:
                    _, raw = _http(base + "/completion", {"prompt": PROMPT, "n_predict": n_predict, "temperature": 0,
                                                          "cache_prompt": False, "stream": False}, timeout=300)
                    timings = (json.loads(raw) or {}).get("timings") or {}
                    out["tok_s"] = round(float(timings.get("predicted_per_second") or 0), 1)
                    out["prompt_tok_s"] = round(float(timings.get("prompt_per_second") or 0), 1)
                    out["prompt_tokens"] = int(timings.get("prompt_n") or 0)
                    out["tokens"] = int(timings.get("predicted_n") or 0)
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    out["error"] = f"test prompt failed: {exc}"
                time.sleep(1.5)  # the GPU counters refresh about once a second
                out.update(gpu_use(counters.read(), proc.pid))
                if out.get("card") in before:
                    out["card_used_before_mib"] = before[out["card"]]
                out.update(ram_use(proc.pid))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=15)
            counters.close()
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    buffers = {}
    for device, kind, mib in _BUFFER_LINE.findall(text):
        buffers[f"{device}_{kind.lower()}"] = buffers.get(f"{device}_{kind.lower()}", 0) + round(float(mib))
    if buffers:
        out["buffers_mib"] = buffers
    if "error" in out:
        out["log_tail"] = "\n".join(text.splitlines()[-12:])
    out["log"] = str(log_path)
    return out


def verdict(measured, card_total_mib, target=TARGET_FREE_MIB, host_est_mib=0, spill=SPILL_MIB):
    """(ok, [problems]) for one measured run. ok is None when the GPU counters gave nothing to judge.
    Weights kept on the CPU (--n-cpu-moe, fewer GPU layers) sit in Vulkan host memory, which Windows counts as
    shared GPU memory. That is wanted. A spill is shared memory beyond that CPU part (`host_est_mib`)."""
    if measured.get("error"):
        return False, [measured["error"]]
    problems = []
    shared = measured.get("shared_mib")
    used = measured.get("card_used_mib")
    if shared is not None:
        measured["spill_mib"] = max(shared - host_est_mib, 0)
        if measured["spill_mib"] > spill:
            problems.append(f"{measured['spill_mib']} MiB more shared GPU memory than the CPU part needs (spill)")
    if measured.get("ram_free_mib") is not None and measured["ram_free_mib"] < RAM_LOW_MIB:
        measured["warnings"] = [f"PC RAM is nearly full while this model is loaded: {measured['ram_free_mib']} MiB free"]
    if used is not None and card_total_mib:
        measured["vram_free_mib"] = card_total_mib - used
        if measured["vram_free_mib"] < target:
            problems.append(f"{measured['vram_free_mib']} MiB VRAM left free, target {target}")
    if shared is None and used is None:
        return None, ["no GPU memory counters on this system"]
    return not problems, problems


# ------------------------------------------------------------------ one model, end to end

def fit_model(model, extra, tools, devices, target=TARGET_FREE_MIB, ctx_want=CTX_WANT, ctx_min=CTX_MIN, do_measure=False,
              tries=3, mmproj=None, batch_rule=True, fixed=None, tighten=True, estimator=None, measurer=None,
              say=lambda text: None):
    """Plan (and with do_measure also load and check) one model. Returns the entry for model-map.json.
    tighten: after a measured pass, one more load to use VRAM the estimate left unused (see TIGHTEN_SAFETY_MIB).
    batch_rule: Atlas adds -ub/-b 2048 to a block with CPU experts (model_discovery.add_batch_flags), so the plan
    counts that memory. False for a config the user runs as written.
    fixed: {'ngl','n_cpu_moe','ctx'} to check flags as they are instead of choosing them (one try)."""
    model = Path(model)
    info = model_info(model)

    def flags(moe):
        return md.effective_extra(extra, moe if batch_rule else 0)

    est = estimator or (lambda ngl, moe, ctx: estimate(tools["fit"], model, ngl, moe, ctx, flags(moe)))
    measurer = measurer or (lambda fit: measure(tools["server"], model, fit, flags(fit.get("n_cpu_moe"))))
    projector_mib = 0
    if mmproj and Path(mmproj).is_file():
        projector_mib = Path(mmproj).stat().st_size // (1024 * 1024)
    entry = {"file": model.name, "flags": md.fit_signature(flags(0), 0), "target_free_mib": target, "ok": None, "tries": 0,
             "info": {k: info[k] for k in ("arch", "n_layer", "n_ctx_train", "experts")},
             "gb": round(info["size_bytes"] / 1024 ** 3, 1), "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    reserve, card_total = 0, 0
    for attempt in range(1, (1 if fixed else max(1, tries)) + 1):
        if fixed:
            e = est(fixed["ngl"], fixed.get("n_cpu_moe") or 0, fixed["ctx"])
            chosen = e and {"ngl": fixed["ngl"], "n_cpu_moe": fixed.get("n_cpu_moe") or 0, "ctx": fixed["ctx"],
                            "why": "the flags as they are in the config",
                            "estimate": {"gpu_mib": sum(e["gpu"].values()) + projector_mib, "host_mib": e["host"],
                                         "devices": dict(e["gpu"]), "skipped_flags": e["skipped"],
                                         "free_before_mib": {d["id"]: d["free_mib"] for d in devices if d["id"] in e["gpu"]}}}
        else:
            chosen = plan(info, devices, est, ctx_want=ctx_want, ctx_min=ctx_min, target=target, reserve=reserve,
                          extra_gpu_mib=projector_mib)
        if not chosen:
            entry.update({"ok": False, "problems": ["llama.cpp gave no memory estimate for this file"]})
            return entry
        entry.update({k: chosen[k] for k in ("ngl", "n_cpu_moe", "ctx", "why", "estimate")})
        entry["flags"] = md.fit_signature(flags(chosen["n_cpu_moe"]), 0)
        entry["tries"] = attempt
        used_devices = list(chosen["estimate"]["devices"]) or [d["id"] for d in devices[:1]]
        card_total = sum(d["total_mib"] for d in devices if d["id"] in used_devices)
        if not do_measure:
            return entry
        say(f"  try {attempt}: {fit_args(chosen)}  (estimate {chosen['estimate']['gpu_mib']} MiB on the GPU). Loading ...")
        measured = measurer(chosen)
        ok, problems = verdict(measured, card_total, target, chosen["estimate"]["host_mib"])
        entry.update({"measured": measured, "ok": ok, "problems": problems})
        if ok and tighten and not fixed:
            # The run passed, so the gap between estimate and real use is now known. Plan once more with that gap
            # in place of the blind margin, and keep a tighter fit only when its own measured run passes too.
            gap = chosen["estimate"]["gpu_mib"] - (measured.get("vram_mib") or chosen["estimate"]["gpu_mib"])
            better = plan(info, devices, est, ctx_want=ctx_want, ctx_min=ctx_min, target=target, margin=0,
                          reserve=TIGHTEN_SAFETY_MIB - gap, extra_gpu_mib=projector_mib)

            def rank(fit):  # more context, then fewer expert layers on the CPU, then more GPU layers
                return fit["ctx"], -fit["n_cpu_moe"], fit["ngl"]

            if better and rank(better) > rank(chosen):
                say(f"  passed with {measured.get('vram_free_mib')} MiB free. Real use was {gap} MiB under the estimate, "
                    f"so trying the tighter {fit_args(better)} ...")
                second = measurer(better)
                ok2, problems2 = verdict(second, card_total, target, better["estimate"]["host_mib"])
                if ok2:
                    entry.update({k: better[k] for k in ("ngl", "n_cpu_moe", "ctx", "why", "estimate")})
                    entry.update({"flags": md.fit_signature(flags(better["n_cpu_moe"]), 0), "measured": second,
                                  "problems": problems2, "tries": attempt + 1,
                                  "first_pass": {"args": fit_args(chosen), "vram_free_mib": measured.get("vram_free_mib"),
                                                 "tok_s": measured.get("tok_s")}})
                else:
                    entry["tighter_failed"] = {"args": fit_args(better), "problems": problems2}
                    say(f"  the tighter fit missed ({'; '.join(problems2)}). Keeping {fit_args(chosen)}.")
            return entry
        if ok is not False or measured.get("error") or fixed:
            return entry
        # How far real use was above the estimate, and how far the target was missed: keep at least that much more free.
        over = (measured.get("vram_mib") or 0) + measured.get("spill_mib", 0) - chosen["estimate"]["gpu_mib"]
        short = max(target - measured.get("vram_free_mib", target), 0) + measured.get("spill_mib", 0)
        reserve = max(reserve + short + 128, over - EST_MARGIN_MIB + 128)
        say(f"  missed: {'; '.join(problems)}. Keeping {reserve} MiB more free and trying again.")
    return entry


def save_fit(data, entry):
    """Add one fit to <data>/model-map.json. The user's alias choices in that file stay."""
    path = md.overrides_path(data)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    fits = raw.get("fit") if isinstance(raw.get("fit"), dict) else {}
    fits[entry["file"].lower()] = entry
    raw["fit"] = fits
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def report(name, entry):
    """Plain-text lines for one model."""
    info = entry.get("info", {})
    kind = f"MoE, {info.get('experts')} experts" if info.get("experts") else "dense"
    lines = [f"{name}: {entry['file']}  ({entry.get('gb')} GB, {kind}, {info.get('n_layer')} layers)"]
    if "ngl" not in entry:
        return lines + [f"  no fit: {'; '.join(entry.get('problems', []))}"]
    est = entry["estimate"]
    lines.append(f"  flags     {fit_args(entry)}   ({entry['why']})")
    lines.append(f"  estimate  GPU {est['gpu_mib']} MiB, CPU {est['host_mib']} MiB, card free before {est['free_before_mib']}")
    if est["host_mib"] > 2048:
        lines.append(f"            the CPU part needs about {est['host_mib']} MiB of RAM")
    m = entry.get("measured")
    if m and not m.get("error"):
        lines.append(f"  measured  VRAM {m.get('vram_mib')} MiB, left free on the card {m.get('vram_free_mib')} MiB "
                     f"(target {entry['target_free_mib']}), other programs held {m.get('card_used_before_mib')} MiB")
        lines.append(f"            shared GPU memory {m.get('shared_mib')} MiB = CPU part {est['host_mib']} MiB "
                     f"+ {m.get('spill_mib')} MiB (spill when above {SPILL_MIB})")
        lines.append(f"            RAM {m.get('ram_mib')} MiB (commit {m.get('ram_private_mib')} MiB), "
                     f"PC RAM free {m.get('ram_free_mib')} MiB, load {m.get('load_s')} s")
        lines.append(f"            {m.get('tok_s')} tok/s, prompt {m.get('prompt_tok_s')} tok/s "
                     f"({m.get('prompt_tokens')} in, {m.get('tokens')} out)")
    result = {True: "PASS", False: "FAIL", None: "not measured"}[entry.get("ok")]
    if entry.get("measured") and entry.get("ok") is None:
        result = "loaded, GPU memory not readable"
    tail = f" on try {entry['tries']}" if entry.get("measured") else ""
    lines.append(f"  result    {result}{tail}" + (f": {'; '.join(entry['problems'])}" if entry.get("problems") else ""))
    for warning in (m or {}).get("warnings", []):
        lines.append(f"  warning   {warning}")
    first = entry.get("first_pass")
    if first:
        lines.append(f"  note      the first try ({first['args']}) passed with {first['vram_free_mib']} MiB free at {first['tok_s']} tok/s; "
                     "this tighter fit was then checked too")
    if entry.get("tighter_failed"):
        lines.append(f"  note      a tighter fit ({entry['tighter_failed']['args']}) was tried and missed the target, so it was not kept")
    return lines


# ------------------------------------------------------------------ command line

def config_blocks(path):
    """[(name, aliases, parsed command)] for the llama-server blocks of a llama-swap config."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for name, block in md._split_blocks(text)[1]:
        cmd = md.block_cmd(block)
        parsed = md.parse_cmd(cmd) if cmd else None
        if parsed and parsed.get("model"):
            out.append((name, md._block_aliases(block), parsed))
    return out


def resolve(target, blocks, files):
    """A --model value -> (display name, .gguf path, block command or None). It may be a file, a model name or part of a file name."""
    want = target.strip().strip('"')
    for name, aliases, parsed in blocks:
        if want.lower() == name.lower() or want.lower() in (a.lower() for a in aliases):
            return name, Path(parsed["model"]), parsed
    path = Path(want)
    if not path.is_file():
        hits = [p for p in files if want.lower() in p.name.lower() or want.lower() == p.parent.name.lower()]
        if len(hits) != 1:
            return None
        path = hits[0]
    for name, _aliases, parsed in blocks:
        if Path(parsed["model"]).name.lower() == path.name.lower():
            return name, path, parsed
    return path.parent.name or path.stem, path, None


def loaded_models(port):
    """Model names llama-swap holds right now (a measure run must not fight them for the GPU)."""
    try:
        _, raw = _http(f"http://127.0.0.1:{port}/running", timeout=3)
        return [str(m.get("model")) for m in (json.loads(raw) or {}).get("running", []) if m.get("model")]
    except (urllib.error.URLError, OSError, ValueError):
        return []


def main(argv=None):
    ap = argparse.ArgumentParser(description="Choose and check llama-server flags so a model fits the GPU.")
    ap.add_argument("--runtime", required=True, help="the resources\\atlas folder (holds runtime\\llama-vulkan)")
    ap.add_argument("--data", required=True, help="the Atlas data folder (model-map.json is written here)")
    ap.add_argument("--model", action="append", default=[], help="a .gguf file, a model name from the config, or part of a file name")
    ap.add_argument("--all", action="store_true", help="every .gguf found in the models folders")
    ap.add_argument("--config", default="", help="your own llama-swap config: each model's other flags are read from it and "
                    "used exactly as written. It is never changed. Default: the config Atlas generates")
    ap.add_argument("--models", action="append", default=[], help="extra models folder")
    ap.add_argument("--llama-dir", default="", help="folder with llama-server and llama-fit-params (default: the bundled build)")
    ap.add_argument("--ctx", type=int, default=CTX_WANT, help="context wanted")
    ap.add_argument("--ctx-min", type=int, default=CTX_MIN, help="smallest context before GPU layers are given up")
    ap.add_argument("--target-free", type=int, default=TARGET_FREE_MIB, help="MiB of VRAM to leave free")
    ap.add_argument("--measure", action="store_true", help="load each model for real and check memory and speed (uses the GPU)")
    ap.add_argument("--as-is", action="store_true", help="check the flags the config has now instead of choosing new ones (nothing is saved)")
    ap.add_argument("--tries", type=int, default=3)
    ap.add_argument("--no-tighten", action="store_true", help="with --measure: keep the first passing fit, no second load to use spare VRAM")
    ap.add_argument("--force", action="store_true", help="measure even when llama-swap holds a model")
    ap.add_argument("--no-save", action="store_true")
    ap.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    a = ap.parse_args(argv)

    def say(text):
        if not a.json:
            print(text, flush=True)

    tools = llama_tools(a.runtime, a.llama_dir or None)
    if not tools["server"] or not tools["fit"]:
        print("llama-server or llama-fit-params was not found. Pass --llama-dir.", file=sys.stderr)
        return 2
    devices = gpu_state(tools["server"])
    if not devices:
        print("llama.cpp reports no GPU. Nothing to fit.", file=sys.stderr)
        return 2
    config = a.config or str(Path(a.data) / "llama-swap.generated.yaml")
    blocks = config_blocks(config)
    files = [p for p, _size in md.find_models(md.search_dirs(a.runtime, a.data, a.models))]
    targets = list(a.model) + ([str(p) for p in files] if a.all else [])
    if not targets:
        print("Name a model with --model, or pass --all.", file=sys.stderr)
        return 2
    if a.measure and not a.force:
        port = 8080
        try:
            port = int(json.loads((Path(a.data) / "settings.json").read_text(encoding="utf-8")).get("upstream_port") or 8080)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        busy = loaded_models(port)
        if busy:
            print(f"llama-swap holds a model right now ({', '.join(busy)}). A measure run would fight it for the GPU. "
                  "Wait until it unloads, or pass --force.", file=sys.stderr)
            return 3
    for d in devices:
        note = f" (llama.cpp reports {d['free_reported_mib']})" if "free_reported_mib" in d else " (llama.cpp's own number)"
        say(f"GPU: {d['id']} {d['name']}, {d['total_mib']} MiB, {d['free_mib']} MiB free now{note}")
    results, seen = {}, set()
    for target in targets:
        hit = resolve(target, blocks, files)
        if hit is None:
            say(f"{target}: not found (or more than one file matches).")
            continue
        name, path, parsed = hit
        if str(path).lower() in seen:
            continue
        seen.add(str(path).lower())
        extra = parsed["extra"] if parsed else list(DEFAULT_EXTRA)
        mmproj = (parsed or {}).get("mmproj") or md.find_mmproj(path)
        if mmproj and not any(f == "--mmproj" for f, _ in extra):
            extra = extra + [("--mmproj", str(mmproj))]
        if a.measure:
            say(f"{name}: loading on the GPU for a short test ...")
        fixed = None
        if a.as_is:
            if not parsed or not isinstance(parsed.get("ngl"), int) or not isinstance(parsed.get("ctx"), int):
                say(f"{name}: --as-is needs a config block with -ngl and -c as numbers.")
                continue
            fixed = {"ngl": parsed["ngl"], "n_cpu_moe": parsed.get("n_cpu_moe") or 0, "ctx": parsed["ctx"]}
        entry = fit_model(path, extra, tools, devices, target=a.target_free, ctx_want=a.ctx, ctx_min=a.ctx_min,
                          do_measure=a.measure, tries=a.tries, mmproj=mmproj, batch_rule=not a.config, fixed=fixed,
                          tighten=not a.no_tighten, say=say)
        for line in report(name, entry):
            say(line)
        if parsed and "ngl" in entry and not a.as_is:
            before = fit_args({"ngl": parsed.get("ngl") or FULL_NGL, "n_cpu_moe": parsed.get("n_cpu_moe"), "ctx": parsed.get("ctx") or "?"})
            if before != fit_args(entry) and a.config:
                say(f"  config    {config}\n            \"{name}\" has {before}\n            proposed  {fit_args(entry)}   (not written: that file is yours)")
            elif before != fit_args(entry):
                say(f"  config    at the next start Atlas changes \"{name}\" from {before} to {fit_args(entry)} in the config it generates")
        if not a.no_save and not a.as_is and "ngl" in entry and entry.get("ok") is not False:
            say(f"  saved     {save_fit(a.data, entry)}")
        results[name] = entry
        if a.measure:
            time.sleep(2)  # let Windows hand the memory back before the next model is planned
            devices = gpu_state(tools["server"]) or devices
    if a.json:
        print(json.dumps({"devices": devices, "models": results}))
    return 0 if results and all(e.get("ok") is not False for e in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
