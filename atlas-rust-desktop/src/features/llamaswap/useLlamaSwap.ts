// Live data hook for the native llama-swap page. llama-swap serves CORS-open
// (Access-Control-Allow-Origin: *) on 127.0.0.1:8080, so the frame can read it
// directly: /v1/models + /running + /logs by fetch, /metrics as Prometheus text,
// and /api/events as a Server-Sent-Events stream for live model state.
import { useCallback, useEffect, useRef, useState } from 'react';

export const LLAMASWAP_BASE = 'http://127.0.0.1:8080';

export interface SwapModel {
  id: string;
  name?: string;
  description?: string;
  state: 'ready' | 'loaded' | 'starting' | 'loading' | 'stopped' | 'unloaded' | string;
  aliases?: string[];
  contextLength?: number;
  functionCalling?: boolean;
  upstream?: string;
  modalities?: { in?: string[]; out?: string[] };
  uptimeMs?: number;
  readySince?: string;
  unlisted?: boolean;
}

export interface RunningModel {
  model: string;
  state: string;
  cmd: string;
  proxy: string;
  ttl: number;
  name: string;
  description: string;
}

export interface GpuMetric {
  id: string;
  name: string;
  utilPercent: number;
  memUtilPercent: number;
  memUsedBytes: number;
  memTotalBytes: number;
  tempCelsius: number;
  fanPercent: number;
  powerWatts: number;
}

export interface HardwareMetrics {
  cpuCores: number[];
  memTotalBytes: number;
  memUsedBytes: number;
  memFreeBytes: number;
  swapTotalBytes: number;
  swapUsedBytes: number;
  loadAverage: Record<string, number>;
  networkBytesTotal: number;
  gpus: GpuMetric[];
}

export interface SwapData {
  online: boolean;
  paused: boolean;
  models: SwapModel[];
  running: RunningModel[];
  inflight: number;
  hardware: HardwareMetrics | null;
}

const RE = /^([a-z_]+)(\{([^}]*)\})?\s+([0-9.eE+-]+)\s*$/;

function parseLabels(raw: string | undefined): Record<string, string> {
  const out: Record<string, string> = {};
  if (!raw) return out;
  for (const pair of raw.split(',')) {
    const m = pair.match(/^\s*([a-z_]+)="([^"]*)"\s*$/);
    if (m) out[m[1]] = m[2];
  }
  return out;
}

export function parsePrometheus(text: string): HardwareMetrics {
  const cpu: Array<{ core: number; v: number }> = [];
  const gpuMap = new Map<string, Partial<GpuMetric> & { id: string; name: string }>();
  const hw: HardwareMetrics = {
    cpuCores: [], memTotalBytes: 0, memUsedBytes: 0, memFreeBytes: 0,
    swapTotalBytes: 0, swapUsedBytes: 0, loadAverage: {}, networkBytesTotal: 0, gpus: [],
  };
  const gpu = (l: Record<string, string>) => {
    const id = l.id ?? '0';
    let g = gpuMap.get(id);
    if (!g) { g = { id, name: l.name || `GPU ${id}` }; gpuMap.set(id, g); }
    return g;
  };
  for (const line of text.split('\n')) {
    if (!line || line[0] === '#') continue;
    const m = line.match(RE);
    if (!m) continue;
    const name = m[1];
    const labels = parseLabels(m[3]);
    const v = Number(m[4]);
    switch (name) {
      case 'llamaswap_cpu_util_percent': cpu.push({ core: Number(labels.core), v }); break;
      case 'llamaswap_memory_total_bytes': hw.memTotalBytes = v; break;
      case 'llamaswap_memory_used_bytes': hw.memUsedBytes = v; break;
      case 'llamaswap_memory_free_bytes': hw.memFreeBytes = v; break;
      case 'llamaswap_swap_total_bytes': hw.swapTotalBytes = v; break;
      case 'llamaswap_swap_used_bytes': hw.swapUsedBytes = v; break;
      case 'llamaswap_load_average': hw.loadAverage[labels.interval ?? '1m'] = v; break;
      case 'llamaswap_network_bytes_total': hw.networkBytesTotal = v; break;
      case 'llamaswap_gpu_util_percent': gpu(labels).utilPercent = v; break;
      case 'llamaswap_gpu_memory_util_percent': gpu(labels).memUtilPercent = v; break;
      case 'llamaswap_gpu_memory_used_bytes': gpu(labels).memUsedBytes = v; break;
      case 'llamaswap_gpu_memory_total_bytes': gpu(labels).memTotalBytes = v; break;
      case 'llamaswap_gpu_temperature_celsius': gpu(labels).tempCelsius = v; break;
      case 'llamaswap_gpu_fan_speed_percent': gpu(labels).fanPercent = v; break;
      case 'llamaswap_gpu_power_draw_watts': gpu(labels).powerWatts = v; break;
    }
  }
  cpu.sort((a, b) => a.core - b.core);
  hw.cpuCores = cpu.map((c) => c.v);
  hw.gpus = [...gpuMap.values()].map((g) => ({
    id: g.id, name: g.name,
    utilPercent: g.utilPercent ?? 0, memUtilPercent: g.memUtilPercent ?? 0,
    memUsedBytes: g.memUsedBytes ?? 0, memTotalBytes: g.memTotalBytes ?? 0,
    tempCelsius: g.tempCelsius ?? 0, fanPercent: g.fanPercent ?? 0, powerWatts: g.powerWatts ?? 0,
  }));
  return hw;
}

function mergeModels(fromApi: SwapModel[], fromEvent: SwapModel[]): SwapModel[] {
  const byId = new Map<string, SwapModel>();
  for (const m of fromApi) byId.set(m.id, m);
  for (const e of fromEvent) byId.set(e.id, { ...byId.get(e.id), ...e });
  return [...byId.values()];
}

export function useLlamaSwap(): SwapData & { refreshLogs: () => Promise<string> } {
  const [data, setData] = useState<SwapData>({
    online: false, paused: false, models: [], running: [], inflight: 0, hardware: null,
  });
  const apiModels = useRef<SwapModel[]>([]);
  const eventModels = useRef<SwapModel[]>([]);

  const apply = useCallback(() => {
    setData((d) => ({ ...d, models: mergeModels(apiModels.current, eventModels.current) }));
  }, []);

  // Poll /v1/models + /running + /metrics.
  useEffect(() => {
    let alive = true;
    const poll = async () => {
      try {
        const [mRes, rRes, pRes] = await Promise.all([
          fetch(`${LLAMASWAP_BASE}/v1/models`), fetch(`${LLAMASWAP_BASE}/running`), fetch(`${LLAMASWAP_BASE}/metrics`),
        ]);
        const mJson = await mRes.json();
        apiModels.current = (mJson.data || []).map((x: Record<string, unknown>) => {
          const meta = (x.meta as { llamaswap?: { aliases?: string[]; upstream?: string } })?.llamaswap || {};
          const arch = x.architecture as { input_modalities?: string[]; output_modalities?: string[] } | undefined;
          return {
            id: x.id as string,
            state: (x.status as { value?: string })?.value || 'unloaded',
            aliases: meta.aliases, upstream: meta.upstream,
            contextLength: (x.context_length as number) || (x.context_window as number),
            functionCalling: (x.capabilities as { function_calling?: boolean })?.function_calling,
            modalities: arch ? { in: arch.input_modalities, out: arch.output_modalities } : undefined,
          } as SwapModel;
        });
        const rJson = await rRes.json();
        const hw = parsePrometheus(await pRes.text());
        if (!alive) return;
        setData((d) => ({ ...d, online: true, running: rJson.running || [], hardware: hw,
          models: mergeModels(apiModels.current, eventModels.current) }));
      } catch {
        if (alive) setData((d) => ({ ...d, online: false }));
      }
    };
    void poll();
    const t = window.setInterval(() => { if (!document.hidden) void poll(); }, 2500);
    return () => { alive = false; window.clearInterval(t); };
  }, []);

  // Live SSE: model state, pause, inflight.
  useEffect(() => {
    let es: EventSource | null = null;
    try {
      es = new EventSource(`${LLAMASWAP_BASE}/api/events`);
      es.onmessage = (ev) => {
        try {
          const outer = JSON.parse(ev.data) as { type: string; data: string };
          if (outer.type === 'modelStatus') {
            const arr = JSON.parse(outer.data) as Array<Record<string, unknown>>;
            eventModels.current = arr.map((m) => ({
              id: m.id as string, name: (m.name as string) || undefined,
              description: (m.description as string) || undefined,
              state: (m.state as string) || 'stopped',
              aliases: m.aliases as string[] | undefined,
              contextLength: m.context_length as number | undefined,
              uptimeMs: m.uptimeMs as number | undefined,
              readySince: m.readySince as string | undefined,
              unlisted: m.unlisted as boolean | undefined,
              modalities: m.modalities as { in?: string[]; out?: string[] } | undefined,
            }));
            apply();
            setData((d) => ({ ...d, online: true }));
          } else if (outer.type === 'pauseChanged') {
            const p = JSON.parse(outer.data) as { paused: boolean };
            setData((d) => ({ ...d, paused: !!p.paused }));
          } else if (outer.type === 'inflight') {
            try {
              const f = JSON.parse(outer.data) as { requests?: unknown[] };
              if (Array.isArray(f.requests)) setData((d) => ({ ...d, inflight: f.requests!.length }));
            } catch { /* snapshot/no-op payloads */ }
          }
        } catch { /* ignore malformed frame */ }
      };
      es.onerror = () => { setData((d) => ({ ...d, online: false })); };
    } catch { /* EventSource unavailable */ }
    return () => { es?.close(); };
  }, [apply]);

  const refreshLogs = useCallback(async () => {
    try {
      const r = await fetch(`${LLAMASWAP_BASE}/logs`);
      return await r.text();
    } catch { return ''; }
  }, []);

  return { ...data, refreshLogs };
}
