import { Suspense, lazy, useCallback, useEffect, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { LiveSidebar } from './features/live-sidebar/LiveSidebar';
import { PaneBoundary } from './features/PaneBoundary';
import { openExternal } from './openExternal';
import './features/live-sidebar/live-sidebar.css';
import './atlas-web-theme.css';

const CtfApp = lazy(() => import('./features/ctf/App'));
const ConduitApp = lazy(() => import('./features/conduit/App'));
const SwarmCoordApp = lazy(() => import('./features/swarm-coord/App'));
const LlamaSwapApp = lazy(() => import('./features/llamaswap/App'));

type Health = { atlas_api: boolean; llama_swap: boolean; atlas_api_detail: string; llama_detail: string };
type Metrics = { cpu_percent: number; memory_used_bytes: number; memory_total_bytes: number };
type Gpu = { name: string; vendor: string; vram_total_mb: number | null; vram_free_mb: number | null; utilization_percent: number | null; source: string };
type NodeStatus = { node_id:string; enabled:boolean; registered:boolean; remote_workloads_allowed:boolean; cpu_percent:number; memory_total_mb:number; memory_available_mb:number; gpus:Gpu[]; gateway_configured:boolean; trusted_scheduler_configured:boolean; sandbox_available:boolean; local_ledger_entries:number };
type NodeConfig = { enabled:boolean; allow_remote_workloads:boolean; allow_networked_inference:boolean; max_cpu_percent:number; max_memory_mb:number; gateway_url:string; ollama_url:string; trusted_scheduler_key_hex:string; allowed_images:string[]; registered:boolean };

// Fields the user edits by hand. While any is changed and unsaved, the timer must not overwrite them.
const EDITABLE:(keyof NodeConfig)[]=['allow_remote_workloads','allow_networked_inference','max_cpu_percent','max_memory_mb','gateway_url','ollama_url','trusted_scheduler_key_hex','allowed_images'];
const pick=(o:NodeConfig,keys:(keyof NodeConfig)[])=>Object.fromEntries(keys.map(k=>[k,o[k]])) as Partial<NodeConfig>;

function NodeDashboard() {
  const [status,setStatus]=useState<NodeStatus|null>(null); const [config,setConfig]=useState<NodeConfig|null>(null);
  const [models,setModels]=useState<string[]>([]); const [model,setModel]=useState(''); const [benchmark,setBenchmark]=useState<any>(null);
  const dirtyRef=useRef(false);
  const inFlightRef=useRef(false);
  const edit=(patch:Partial<NodeConfig>)=>{dirtyRef.current=true;setConfig(cur=>cur?{...cur,...patch}:cur);};
  const [liveGpus,setLiveGpus]=useState<GpuLive[]>([]);
  const [network,setNetwork]=useState<any>(null); const [ledger,setLedger]=useState<any>(null); const [busy,setBusy]=useState(''); const [notice,setNotice]=useState(''); const [error,setError]=useState('');
  const refresh=useCallback(async()=>{if(inFlightRef.current)return;inFlightRef.current=true;try{const [s,c,l]=await Promise.all([invoke<NodeStatus>('node_status'),invoke<NodeConfig>('node_config_view'),invoke<any>('node_contribution_ledger')]);setStatus(s);setConfig(cur=>dirtyRef.current&&cur?{...c,...pick(cur,EDITABLE)}:c);setLedger(l);}catch(e){setError(String(e));}finally{inFlightRef.current=false;}
    invoke<GpuLive[]>('gpu_telemetry').then(setLiveGpus).catch(()=>setLiveGpus([]));},[]);
  const loadModels=useCallback(async()=>{try{const m=await invoke<any>('node_local_models');const names=(m.models||[]).map((x:any)=>x.name as string);setModels(names);if(names.length)setModel(current=>current||names[0]);}catch(e){setError(`Local model discovery: ${String(e)}`);}},[]);
  useEffect(()=>{void refresh();void loadModels();const t=window.setInterval(()=>{if(!document.hidden)void refresh();},10000);const onShow=()=>{if(!document.hidden)void refresh();};document.addEventListener('visibilitychange',onShow);return()=>{window.clearInterval(t);document.removeEventListener('visibilitychange',onShow);};},[refresh,loadModels]);
  const run=async(label:string,fn:()=>Promise<any>)=>{setBusy(label);setError('');setNotice('');try{const v=await fn();setNotice(typeof v==='string'?v:JSON.stringify(v));await refresh();return v;}catch(e){setError(String(e));return null;}finally{setBusy('');}};
  if(!config)return <div className="node-page"><p>Loading Atlas Node profile…</p>{error&&<pre className="node-error">{error}</pre>}</div>;
  const save=()=>run('save',async()=>{await invoke('node_configure',{gatewayUrl:config.gateway_url,ollamaUrl:config.ollama_url,trustedSchedulerKeyHex:config.trusted_scheduler_key_hex,allowedImages:config.allowed_images});await invoke('node_update_policy',{allowRemoteWorkloads:config.allow_remote_workloads,allowNetworkedInference:config.allow_networked_inference,maxCpuPercent:config.max_cpu_percent,maxMemoryMb:config.max_memory_mb});dirtyRef.current=false;return 'Node configuration saved.';});
  const toggle=async(enabled:boolean)=>run('consent',async()=>{await invoke('node_set_enabled',{enabled});return enabled?'Atlas Node enabled locally. Remote execution remains separately disabled.':'Atlas Node disabled; remote permissions revoked.';});
  const register=()=>run('register',()=>invoke('node_register'));
  const refreshNetwork=()=>run('network',async()=>{const v=await invoke<any>('node_network_status');setNetwork(v);return v;});
  const doBenchmark=()=>run('benchmark',async()=>{const v=await invoke<any>('node_benchmark_local',{model,prompt:'Explain in one concise sentence what local AI inference means.'});setBenchmark(v);return v;});
  const imagesText=config.allowed_images.join('\n');
  const benchmarkRate=benchmark&&Number.isFinite(Number(benchmark.tokens_per_second))?Number(benchmark.tokens_per_second).toFixed(1):'—';
  const benchmarkRateLabel=benchmark?.tokens_per_second_label||(benchmark?.tokens_per_second_kind==='generation_only'?'GENERATION RATE':benchmark?.tokens_per_second_kind==='total_request_estimate'?'END-TO-END ESTIMATE':'RATE');
  const formatDuration=(value:unknown)=>Number.isFinite(Number(value))?`${(Number(value)/1_000_000_000).toFixed(2)} s`:null;
  return <main className="node-page">
    <div className="node-heading"><div><div className="eyebrow">ATLAS COMPUTE NETWORK / DEVICE CONTROL</div><h1>Atlas Node</h1><p>Your hardware. Your rules. Contribute compute only when you explicitly allow it.</p></div><button className="node-refresh" onClick={()=>void refresh()} disabled={!!busy}>↻ Refresh</button></div>
    <section className="node-summary">
      <div className="node-state"><span className={status?.enabled?'pulse on':'pulse'}></span><div><small>LOCAL NODE</small><strong>{status?.enabled?'ENABLED':'DISABLED'}</strong><span>{status?.registered?'Identity registered':'Not registered with a gateway'}</span></div></div>
      <div><small>NODE FINGERPRINT</small><code title={status?.node_id}>{status?.node_id?`${status.node_id.slice(0,24)}…`:'Generating…'}</code></div>
      <div><small>AVAILABLE MEMORY</small><strong>{status?`${(status.memory_available_mb/1024).toFixed(1)} GB`:'—'}</strong></div>
      <div><small>LOCAL RECEIPTS</small><strong>{status?.local_ledger_entries??0}</strong></div>
    </section>
    <div className="node-columns">
      <section className="node-panel hardware-panel"><div className="panel-title"><div><span className="eyebrow">01 / MACHINE PROFILE</span><h2>Hardware telemetry</h2></div><span className="live-label">LOCAL</span></div>
        <div className="metric-row"><div><small>CPU LOAD</small><strong>{status?`${status.cpu_percent.toFixed(1)}%`:'—'}</strong></div><div><small>SYSTEM RAM</small><strong>{status?`${(status.memory_total_mb/1024).toFixed(1)} GB`:'—'}</strong></div><div><small>RAM FREE</small><strong>{status?`${(status.memory_available_mb/1024).toFixed(1)} GB`:'—'}</strong></div></div>
        <h3>GPU devices</h3>{status?.gpus.length?status.gpus.map((g,i)=><div className="gpu-card" key={i}><div className="gpu-icon">◈</div><div className="gpu-info"><strong>{g.name}</strong><small>{g.vendor} · {g.source}</small></div>{(()=>{const live=liveGpus.find(x=>x.name===g.name);return <div className="gpu-vram"><strong>{g.vram_total_mb?`${(g.vram_total_mb/1024).toFixed(1)} GB`:'—'}</strong><small>{live&&live.vram_used_mb!==null?`VRAM ${(live.vram_used_mb/1024).toFixed(1)} GB used · load ${live.utilization_percent===null?'—':live.utilization_percent.toFixed(0)+'%'}`:g.vram_free_mb!==null?`VRAM ${g.vram_free_mb} MB free`:'VRAM use not measured'}</small></div>;})()}</div>):<div className="empty-state">No supported GPU telemetry detected. CPU and memory profiling remain available.</div>}
        <div className="subsection"><div className="panel-title"><div><span className="eyebrow">02 / LOCAL MODEL RUNTIME</span><h2>Model benchmark</h2></div><span className="live-label">LOCAL API</span></div><div className="inline-controls"><select aria-label="Local model to benchmark" value={model} onChange={e=>setModel(e.target.value)}><option value="">Select local model</option>{models.map(m=><option key={m}>{m}</option>)}</select><button onClick={()=>void loadModels()} disabled={!!busy}>Load models</button><button onClick={doBenchmark} disabled={!model||!!busy}> {busy==='benchmark'?'TESTING…':'Run benchmark'}</button></div>{benchmark&&<><div className="benchmark-result"><div><strong>{benchmarkRate}</strong><small>{benchmarkRateLabel}</small></div><div><strong>{Number.isFinite(Number(benchmark.wall_time_ms))?`${benchmark.wall_time_ms} ms`:'—'}</strong><small>WALL TIME</small></div><div><strong>{Number.isFinite(Number(benchmark.generated_tokens))?benchmark.generated_tokens:'—'}</strong><small>GENERATED</small></div></div>{benchmark.tokens_per_second_kind==='generation_only'&&<div className="benchmark-result"><div><strong>{formatDuration(benchmark.load_duration_ns)||'—'}</strong><small>MODEL LOAD</small></div><div><strong>{formatDuration(benchmark.prompt_eval_duration_ns)||'—'}</strong><small>PROMPT EVAL</small></div><div><strong>{formatDuration(benchmark.eval_duration_ns)||'—'}</strong><small>GENERATION</small></div></div>}</>}<p className="fineprint">Generation rate uses Ollama evaluation time. OpenAI-compatible rate is a total-request estimate that includes load and prompt processing.</p></div>
      </section>
      <section className="node-panel controls-panel"><div className="panel-title"><div><span className="eyebrow">03 / OWNER CONSENT</span><h2>Contribution controls</h2></div><span className={config.enabled?'status-enabled':'status-disabled'}>{config.enabled?'ACTIVE':'OFF'}</span></div>
        <div className="consent-card"><div><strong>Join Atlas Node</strong><p>Allow this PC to be visible as an available compute node. This does not automatically allow remote workloads.</p></div><button className={config.enabled?'danger-button':'primary-button'} onClick={()=>void toggle(!config.enabled)} disabled={!!busy}>{config.enabled?'Disable node':'Enable node'}</button></div>
        <label className="switch-row"><span><strong>Remote sandbox workloads</strong><small>Run only scheduler-signed jobs in Docker with network disabled and resource limits.</small></span><input type="checkbox" checked={config.allow_remote_workloads} disabled={!config.enabled} onChange={e=>edit({allow_remote_workloads:e.target.checked})}/></label>
        <label className="switch-row"><span><strong>Network inference requests</strong><small>Permit this node to participate in routed inference requests.</small></span><input type="checkbox" checked={config.allow_networked_inference} disabled={!config.enabled} onChange={e=>edit({allow_networked_inference:e.target.checked})}/></label>
        {!config.enabled&&<p className="fineprint">Enable the node first. The two switches above stay locked while the node is off.</p>}
        <div className="limit-setting"><div><strong>CPU ceiling</strong><b>{config.max_cpu_percent}%</b></div><input type="range" aria-label="CPU ceiling" aria-valuetext={`${config.max_cpu_percent} percent`} min="10" max="100" step="5" value={config.max_cpu_percent} onChange={e=>edit({max_cpu_percent:Number(e.target.value)})}/></div>
        <div className="limit-setting"><div><strong>Memory ceiling</strong><b>{(config.max_memory_mb/1024).toFixed(1)} GB</b></div><input type="range" aria-label="Memory ceiling" aria-valuetext={`${(config.max_memory_mb/1024).toFixed(1)} gigabytes`} min="512" max={Math.max(512,Math.floor((status?.memory_total_mb||8192)*0.8/512)*512)} step="512" value={config.max_memory_mb} onChange={e=>edit({max_memory_mb:Number(e.target.value)})}/></div>
        <div className="subsection"><div className="eyebrow">04 / SECURE REGISTRATION</div><label className="field-label">Atlas gateway URL<input value={config.gateway_url} placeholder="https://api.atlas.example" onChange={e=>edit({gateway_url:e.target.value})}/></label><label className="field-label">Local inference endpoint<input value={config.ollama_url} onChange={e=>edit({ollama_url:e.target.value})}/></label><label className="field-label">Trusted scheduler Ed25519 public key (hex)<input value={config.trusted_scheduler_key_hex} placeholder="64 hexadecimal characters" onChange={e=>edit({trusted_scheduler_key_hex:e.target.value})}/></label><label className="field-label">Allowed container image digests<textarea rows={2} value={imagesText} placeholder={'registry.example/model-worker@sha256:…'} onChange={e=>edit({allowed_images:e.target.value.split('\n').map(x=>x.trim()).filter(Boolean)})}/></label>{dirtyRef.current&&<p className="node-unsaved" role="status">Unsaved changes. Switches, ceilings and fields apply only after Save policy. Leaving this page drops them.</p>}<div className="inline-controls"><button onClick={save} disabled={!!busy}>{busy==='save'?'SAVING…':'Save policy'}</button><button onClick={register} disabled={!config.gateway_url||!!busy}>{busy==='register'?'REGISTERING…':status?.registered?'Re-register':'Register node'}</button></div><p className="fineprint">Registration uses a server-issued challenge signed by this device's Ed25519 identity. Remote workload execution requires a separately trusted scheduler key and image allowlist.</p></div>
      </section>
    </div>
    <section className="node-panel"><div className="panel-title"><div><span className="eyebrow">05 / HOME NETWORK</span><h2>Compute sharing (PC and laptop)</h2></div></div><iframe title="Compute sharing" src="http://127.0.0.1:8090/compute" style={{width:'100%',height:520,border:'1px solid #2d2248',background:'transparent'}}/></section>
    <section className="node-panel network-panel"><div className="panel-title"><div><span className="eyebrow">06 / DISTRIBUTED COMPUTE</span><h2>Network & contribution ledger</h2></div><button onClick={refreshNetwork} disabled={!!busy}>Check network</button></div><div className="network-grid"><div className="network-card"><small>GATEWAY</small><strong>{status?.gateway_configured?'CONFIGURED':'NOT CONFIGURED'}</strong><span>{network?.available?'Reachable':'No confirmed connection'}</span></div><div className="network-card"><small>SANDBOX RUNTIME</small><strong>{status?.sandbox_available?'DOCKER READY':'NOT AVAILABLE'}</strong><span>Signed workload execution only</span></div><div className="network-card"><small>ACCOUNTING</small><strong>LOCAL RECEIPTS</strong><span>Server settlement not yet connected</span></div></div>{network&&<pre className="node-json">{JSON.stringify(network,null,2)}</pre>}<div className="ledger-head"><h3>Contribution receipts</h3><span>EXECUTED ≠ VERIFIED</span></div><pre className="node-json">{JSON.stringify(ledger||{entries:[]},null,2)}</pre><p className="fineprint">Receipts are locally recorded as unverified. Only a trusted platform-signed settlement can establish billable or payable contribution. This desktop package does not claim remote scheduling, settlement or payments are live without the matching gateway services.</p></section>
    {notice&&<div className="node-notice">{notice}</div>}{error&&<pre className="node-error">{error}</pre>}
    <footer className="node-footer">ATLAS NODE · LOCAL-FIRST · OWNER-CONTROLLED · FAIL-CLOSED SECURITY</footer>
  </main>;
}


type OpsEvent = { id:number; at:string; level:'INFO'|'WARN'|'ERROR'; source:string; message:string };
type OpsSample = { at:string; cpu:number; ram:number; gpu:number|null };
type SandboxView = { found:boolean; docker_ready:boolean; running:boolean; vnc_up:boolean };
type SandboxReply = { ok:boolean; message:string };
type GpuLive = { name:string; vendor:string; utilization_percent:number|null; vram_used_mb:number|null; vram_total_mb:number|null; source:string };
const gb=(mb:number|null)=>mb===null?'—':`${(mb/1024).toFixed(1)} GB`;
type OpsSnapshot = { state?: { bots?: any[]; chats?: any[]; queue?: any[]; queuePaused?: boolean }; mcp_audit?: { events?: any[] }; captured_at_unix?: number };
function MiniTrend({title,values,unit}:{title:string;values:number[];unit:string}){
  if(!values.length)return <div className="ops-trend"><div><small>{title}</small><strong>—</strong></div><span className="ops-trend-empty">No samples yet</span></div>;
  const max=Math.max(100,...values); const points=values.map((v,i)=>`${values.length<2?0:i*100/(values.length-1)},${36-(Math.min(max,v)/max)*32}`).join(' ');
  return <div className="ops-trend"><div><small>{title}</small><strong>{values.length?`${values[values.length-1].toFixed(1)}${unit}`:'—'}</strong></div><svg viewBox="0 0 100 40" preserveAspectRatio="none" role="img" aria-label={`${title} recent trend`}><polyline points={points} fill="none" stroke="#38bdf8" strokeWidth="1.8" vectorEffect="non-scaling-stroke"/><line x1="0" y1="38" x2="100" y2="38" stroke="#2d2248" strokeWidth=".7"/></svg></div>;
}
type ConversationDiagnostics = {
  conversation?: { id:string; title:string; bot_id:string; bot_name:string; model:string; message_count:number };
  tasks?: any[]; events?: any[]; mcp_audit?: any[];
};
function OperationsDashboard({selectedConversationId,onOpenSwarmBoard}:{selectedConversationId:string|null;onOpenSwarmBoard:()=>void}){
  const [status,setStatus]=useState<NodeStatus|null>(null); const [models,setModels]=useState<string[]>([]); const [selected,setSelected]=useState(''); const [opsSnapshot,setOpsSnapshot]=useState<OpsSnapshot|null>(null);
  const [events,setEvents]=useState<OpsEvent[]>([]); const [samples,setSamples]=useState<OpsSample[]>([]);
  const [gpus,setGpus]=useState<GpuLive[]|null>(null); const [gpuError,setGpuError]=useState('');
  const [viewerUrl,setViewerUrl]=useState(()=>localStorage.getItem('atlas.ops.viewerUrl')||'http://127.0.0.1:6080/'); const [terminalUrl,setTerminalUrl]=useState(()=>localStorage.getItem('atlas.ops.terminalUrl')||'');
  const [snapshotUrl,setSnapshotUrl]=useState(()=>localStorage.getItem('atlas.ops.snapshotUrl')||''); const [mode,setMode]=useState<'desktop'|'terminal'|'snapshot'>('desktop');
  const [sandbox,setSandbox]=useState<SandboxView|null>(null); const [sandboxBusy,setSandboxBusy]=useState<''|'start'|'stop'>(''); const [viewerMsg,setViewerMsg]=useState('');
  const aliveRef=useRef(true);
  const [viewerConnected,setViewerConnected]=useState(false); const [viewerNoAnswer,setViewerNoAnswer]=useState(false); const [refreshTick,setRefreshTick]=useState(0);
  const [diagnostics,setDiagnostics]=useState<ConversationDiagnostics|null>(null); const [diagnosticsError,setDiagnosticsError]=useState(''); const [diagnosticsBusy,setDiagnosticsBusy]=useState(false);
  const inFlightRef=useRef(false);
  const modeRef=useRef(mode);
  modeRef.current=mode;
  const push=(level:OpsEvent['level'],source:string,message:string)=>setEvents(old=>[{id:Date.now()+Math.random(),at:new Date().toLocaleTimeString(),level,source,message},...old].slice(0,150));
  // Models change rarely: load on open and on "Refresh all", not every poll (each call hits llama-swap).
  const loadModels=useCallback(async()=>{try{const m=await invoke<any>('node_local_models');const names=(m.models||[]).map((x:any)=>String(x.name));setModels(names);setSelected(v=>v||names[0]||'');}catch(e){push('ERROR','MODELS',String(e));}},[]);
  const refresh=useCallback(async()=>{
    if(inFlightRef.current)return;
    inFlightRef.current=true;
    // GPU is read on its own: no GPU counters must not hide CPU, RAM and bot state.
    const gpuCall=invoke<GpuLive[]>('gpu_telemetry').then(g=>{setGpus(g);setGpuError('');return g;}).catch(e=>{setGpuError(String(e));return null;});
    try{const [s,o]=await Promise.all([invoke<NodeStatus>('node_status'),invoke<OpsSnapshot>('local_ops_snapshot')]);const g=await gpuCall;setStatus(s);setOpsSnapshot(o);setSamples(old=>[...old,{at:new Date().toLocaleTimeString(),cpu:s.cpu_percent,ram:s.memory_total_mb?100*(s.memory_total_mb-s.memory_available_mb)/s.memory_total_mb:0,gpu:g?.[0]?.utilization_percent??null}].slice(-36));if(modeRef.current==='snapshot')setRefreshTick(v=>v+1);}catch(e){push('ERROR','LOCAL NODE',String(e));}finally{inFlightRef.current=false;}
  },[]);
  // One 3 s poll, only while this page is shown (it unmounts on other tabs) and the window is visible.
  useEffect(()=>{void refresh();void loadModels();const timer=window.setInterval(()=>{if(!document.hidden)void refresh();},3000);const onShow=()=>{if(!document.hidden)void refresh();};document.addEventListener('visibilitychange',onShow);return()=>{window.clearInterval(timer);document.removeEventListener('visibilitychange',onShow);};},[refresh,loadModels]);
  const loadSandbox=useCallback(async()=>{try{const v=await invoke<SandboxView>('sandbox_status');if(aliveRef.current)setSandbox(v);}catch(e){if(aliveRef.current)setSandbox({found:false,docker_ready:false,running:false,vnc_up:false});push('ERROR','SANDBOX',String(e));}},[]);
  // Docker is asked on open, after Start or Stop, and every 10 s while this page is shown (each ask runs one docker command).
  useEffect(()=>{aliveRef.current=true;void loadSandbox();const t=window.setInterval(()=>{if(!document.hidden)void loadSandbox();},10000);return()=>{aliveRef.current=false;window.clearInterval(t);};},[loadSandbox]);
  const startSandbox=async()=>{
    setSandboxBusy('start');setViewerMsg('Starting the sandbox desktop (Docker). The first start builds an image and can take several minutes…');
    try{
      const r=await invoke<SandboxReply>('sandbox_start');
      push(r.ok?'INFO':'ERROR','SANDBOX',r.message);setViewerMsg(r.message);
      if(r.ok){ // noVNC answers a few seconds after the container is up
        for(let i=0;i<30&&aliveRef.current;i++){if(await invoke<boolean>('probe_viewer',{url:viewerUrl}).catch(()=>false))break;await new Promise(done=>window.setTimeout(done,2000));}
        if(aliveRef.current){setViewerConnected(false);setRefreshTick(v=>v+1);}
      }
    }catch(e){setViewerMsg(String(e));push('ERROR','SANDBOX',String(e));}
    finally{if(aliveRef.current)setSandboxBusy('');await loadSandbox();}
  };
  const stopSandbox=async()=>{
    setSandboxBusy('stop');setViewerMsg('Stopping the sandbox desktop…');
    try{const r=await invoke<SandboxReply>('sandbox_stop');push(r.ok?'INFO':'ERROR','SANDBOX',r.message);setViewerMsg(r.message);if(aliveRef.current){setViewerConnected(false);setViewerNoAnswer(false);setRefreshTick(v=>v+1);}}
    catch(e){setViewerMsg(String(e));push('ERROR','SANDBOX',String(e));}
    finally{if(aliveRef.current)setSandboxBusy('');await loadSandbox();}
  };
  const loadDiagnostics=useCallback(async()=>{
    if(!selectedConversationId){setDiagnostics(null);setDiagnosticsError('');return;}
    setDiagnosticsBusy(true);setDiagnosticsError('');
    try{const result=await invoke<ConversationDiagnostics>('ops_conversation_diagnostics',{conversationId:selectedConversationId});setDiagnostics(result);}
    catch(error){setDiagnostics(null);setDiagnosticsError(String(error));}
    finally{setDiagnosticsBusy(false);}
  },[selectedConversationId]);
  useEffect(()=>{void loadDiagnostics();},[loadDiagnostics]);
  const saveViewer=()=>{localStorage.setItem('atlas.ops.viewerUrl',viewerUrl.trim());localStorage.setItem('atlas.ops.terminalUrl',terminalUrl.trim());localStorage.setItem('atlas.ops.snapshotUrl',snapshotUrl.trim());setViewerConnected(false);push('INFO','SESSION','Session and screenshot endpoints saved in this desktop profile');setViewerMsg('Saved. The desktop, terminal and screenshot addresses are kept in this desktop profile and used the next time you open this page.');};
  const openViewerWindow=async()=>{if(!valid(activeUrl)){setViewerMsg('Nothing to open: the address above is not an http or https address.');return;}try{await openExternal(activeUrl);setViewerMsg(`Opened ${activeUrl.trim()} in your default browser.`);}catch(e){setViewerMsg(String(e));}};
  const refreshFrame=()=>{setViewerConnected(false);setViewerNoAnswer(false);setRefreshTick(v=>v+1);setViewerMsg(mode==='snapshot'?'Screenshot fetched again.':'Frame reloaded.');};
  const valid=(v:string)=>/^https?:\/\//i.test(v.trim()); const activeUrl=mode==='desktop'?viewerUrl:terminalUrl;
  const selectedIndex=models.indexOf(selected); const activeSnapshot=valid(snapshotUrl)?`${snapshotUrl}${snapshotUrl.includes('?')?'&':'?'}_atlas=${refreshTick}`:'';
  return <main className="node-page ops-page">
    <div className="node-heading"><div><div className="eyebrow">ATLAS OPERATIONS / HOST &amp; TELEMETRY</div><h1>Agent operations</h1><p>Inspect host telemetry, model endpoints, remote desktop, and conversation diagnostics. Swarm runs live in the unified Swarm Board.</p></div><div className="node-heading-actions"><button className="node-refresh" onClick={onOpenSwarmBoard}>Open Swarm Board</button><button className="node-refresh" onClick={()=>{void refresh();void loadModels();void loadDiagnostics();void loadSandbox();}}>↻ Refresh all</button></div></div>
    {selectedConversationId&&<section className="node-panel conversation-diagnostics">
      <div className="panel-title"><div><span className="eyebrow">CONVERSATION DIAGNOSTICS</span><h2>{diagnostics?.conversation?.title||'Loading conversation…'}</h2><p>{diagnostics?.conversation?.bot_name||'Atlas bot'} · {diagnostics?.conversation?.model||'model unavailable'} · ID {selectedConversationId}</p></div><button onClick={()=>void loadDiagnostics()} disabled={diagnosticsBusy}>{diagnosticsBusy?'LOADING…':'REFRESH HISTORY'}</button></div>
      {diagnosticsError&&<pre className="node-error">{diagnosticsError}</pre>}
      {diagnostics&&<><div className="ops-queue-line"><strong>{diagnostics.conversation?.message_count||0} CHAT MESSAGES</strong><span>{diagnostics.tasks?.length||0} LINKED TASKS</span><span>{diagnostics.events?.length||0} EXECUTION EVENTS</span><span>{diagnostics.mcp_audit?.length||0} MCP AUDIT RECORDS</span></div>
      <div className="conversation-task-list"><h3>Linked tasks</h3>{(diagnostics.tasks||[]).length?(diagnostics.tasks||[]).map((task:any)=><article className="conversation-task" key={task.task_id}><div><strong>{task.task_type}</strong><small>{task.task_id}</small></div><span className={'task-status task-'+String(task.status||'unknown')}>{task.status}</span><small>Agent {task.assigned_agent||'unassigned'} · attempts {task.attempts||0}</small><small>Trace {task.trace_id||'—'}</small>{task.error&&<p>{task.error}</p>}</article>):<p className="empty-state">No swarm tasks have been linked to this conversation yet. New tasks carrying this conversation ID will appear here.</p>}</div>
      <div className="conversation-event-list"><h3>Execution history</h3>{(diagnostics.events||[]).length?(diagnostics.events||[]).slice().reverse().map((event:any)=><article className="ops-event conversation-event" key={event.event_id||event.seq}><time>{event.ts?new Date(Number(event.ts)*1000).toLocaleString():'—'}</time><b className={'level-'+String(event.level||'info').toLowerCase()}>{String(event.level||'INFO').toUpperCase()}</b><strong>{event.kind||'event'}</strong><span>{event.message||''}</span><small>{event.agent_id?`Agent ${event.agent_id} · `:''}{event.task_id?`Task ${event.task_id} · `:''}Trace {event.trace_id||'—'}</small></article>):<p className="empty-state">No execution events recorded for this conversation yet.</p>}</div>
      </>}
    </section>}
    <section className="node-summary ops-summary"><div><small>LOCAL NODE</small><strong>{status?.enabled?'ONLINE':'LOCAL / DISABLED'}</strong><span>{status?.registered?'Gateway identity registered':'Not registered with gateway'}</span></div><div><small>MODEL ENDPOINTS</small><strong>{models.length}</strong><span>Discovered from local model runtime</span></div><div><small>CPU LOAD</small><strong>{status?`${status.cpu_percent.toFixed(1)}%`:'—'}</strong><span>Host telemetry · 3 s polling</span></div><div><small>RAM AVAILABLE</small><strong>{status?`${(status.memory_available_mb/1024).toFixed(1)} GB`:'—'}</strong><span>Host telemetry</span></div>{gpus&&gpus.length?gpus.map((g,i)=><div className="ops-gpu" key={i}><small>GPU {gpus.length>1?i+1:''} LOAD</small><strong>{g.utilization_percent===null?'—':`${g.utilization_percent.toFixed(0)}%`}</strong><span title={g.source}>{g.name}</span><span>VRAM {gb(g.vram_used_mb)} / {gb(g.vram_total_mb)}</span>{g.vram_used_mb!==null&&g.vram_total_mb?<progress max={g.vram_total_mb} value={g.vram_used_mb} aria-label={`${g.name} VRAM used`}/>:null}</div>):<div className="ops-gpu"><small>GPU</small><strong>—</strong><span>{gpus?'No GPU found':gpuError||'Reading GPU counters…'}</span></div>}</section>
    <section className="ops-trends"><MiniTrend title="CPU UTILISATION" values={samples.map(x=>x.cpu)} unit="%"/><MiniTrend title="RAM UTILISATION" values={samples.map(x=>x.ram)} unit="%"/><MiniTrend title="GPU UTILISATION" values={samples.flatMap(x=>x.gpu===null?[]:[x.gpu])} unit="%"/><div className="ops-sample-note">{samples.length} samples · rolling window · local host only</div></section>
    <section className="node-panel ops-bot-overview"><div className="panel-title"><div><span className="eyebrow">LIVE LOCAL AGENT REGISTRY</span><h2>Configured bots & workload activity</h2></div><span className="live-label">3s POLL</span></div>
      <div className="ops-bot-grid">{(opsSnapshot?.state?.bots||[]).map((bot:any)=>{const chats=(opsSnapshot?.state?.chats||[]).filter((c:any)=>c.botId===bot.id);const jobs=(opsSnapshot?.state?.queue||[]).filter((q:any)=>q.botId===bot.id);const latest=chats.reduce((n:number,c:any)=>Math.max(n,Array.isArray(c.messages)?c.messages.length:0),0);const state=jobs.some((q:any)=>!q.hold)?'QUEUED':jobs.length?'HELD':'IDLE';return <div className="ops-agent-row" key={bot.id}><div className="ops-agent-name"><span className={state==='IDLE'?'pulse':'pulse on'}></span><strong>{String(bot.name||'Unnamed agent')}</strong><small>{state}</small></div><div className="ops-agent-meta"><span>MODEL <b>{String(bot.model||'—')}</b></span><span>CHATS <b>{chats.length}</b></span><span>MESSAGES <b>{latest}</b></span><span>QUEUE <b>{jobs.length}</b></span></div><p>{String(bot.desc||'No description configured')}</p></div>})}{!(opsSnapshot?.state?.bots||[]).length&&<div className="empty-state">Waiting for local bot state from Atlas Chat.</div>}</div>
      <div className="ops-queue-line"><strong>WORK QUEUE</strong><span>{opsSnapshot?.state?.queue?.length||0} pending</span><span>{opsSnapshot?.state?.queuePaused?'PAUSED':'QUEUE ACTIVE'}</span><span>{(opsSnapshot?.state?.bots||[]).length} configured agents</span></div>
      <p className="fineprint">This inventory is sourced from Atlas Chat's persisted bot/chat/queue state. These are configured agent personas, not separate operating-system processes; per-run PID isolation and true parallel swarm workers are not yet exposed.</p>
    </section>
    <div className="ops-grid">
      <section className="node-panel ops-agents"><div className="panel-title"><div><span className="eyebrow">01 / INSTANCE INVENTORY</span><h2>Host & model endpoints</h2></div><span className="live-label">3s POLL</span></div>
        <div className="ops-instance selected"><div className="ops-instance-top"><span className={status?.enabled?'pulse on':'pulse'}></span><strong>LOCAL HOST</strong><small>{status?.enabled?'NODE ENABLED':'NODE NOT ENABLED'}</small></div><code>{status?.node_id||'Discovering node identity…'}</code><div className="ops-instance-meta"><span>CPU {status?status.cpu_percent.toFixed(1)+'%':'—'}</span><span>RAM {status?(status.memory_available_mb/1024).toFixed(1)+' GB free':'—'}</span><span>{status?.gpus.length||0} GPU(s)</span></div></div>
        <h3>Available model endpoints</h3>{models.length?models.map(name=><button key={name} className={'ops-model '+(selected===name?'chosen':'')} aria-pressed={selected===name} onClick={()=>setSelected(name)}><span className="pulse on"></span><strong>{name}</strong><small>{selected===name?'SELECTED':'MODEL DISCOVERED'}</small></button>):<div className="empty-state">No models returned by the local runtime yet.</div>}
        {selected&&<div className="ops-selected-detail"><small>SELECTED ENDPOINT</small><strong>{selected}</strong><span>Inventory index {selectedIndex+1} / {models.length} · process PID and per-agent task state are not currently exposed by the local runtime API.</span></div>}
        <p className="fineprint">This build reports real host telemetry and discovered model names. It does not mislabel model names as running bot processes. The agent-instance registry and agent heartbeat/task API still need to be connected.</p>
      </section>
      <section className="node-panel ops-viewer"><div className="panel-title"><div><span className="eyebrow">02 / REMOTE SESSION INSPECTOR</span><h2>{mode==='desktop'?'Wayland / VNC desktop':mode==='terminal'?'SSH / terminal':'Agent screenshot feed'}</h2></div><span className={viewerConnected?'status-enabled':'status-disabled'}>{viewerConnected?'FRAME LOADED':viewerNoAnswer?'NO ANSWER':'AWAITING SESSION'}</span></div>
        <div className="ops-mode"><button className={mode==='desktop'?'chosen':''} aria-pressed={mode==='desktop'} onClick={()=>{setMode('desktop');setViewerConnected(false);}}>DESKTOP / VNC</button><button className={mode==='terminal'?'chosen':''} aria-pressed={mode==='terminal'} onClick={()=>{setMode('terminal');setViewerConnected(false);}}>SSH / WEB TERMINAL</button><button className={mode==='snapshot'?'chosen':''} aria-pressed={mode==='snapshot'} onClick={()=>{setMode('snapshot');setViewerConnected(false);}}>SCREENSHOT FEED</button></div>
        <div className="ops-screen">{mode==='snapshot'?(activeSnapshot?<img className="ops-snapshot" src={activeSnapshot} alt={`Latest remote agent screenshot, refresh ${refreshTick}`} onLoad={()=>setViewerConnected(true)} onError={()=>setViewerConnected(false)}/>:<div className="ops-screen-empty"><span>▧</span><strong>SCREENSHOT SOURCE NOT CONFIGURED</strong><p>Enter an authenticated screenshot endpoint below. The endpoint must return an image/png or image/jpeg response.</p></div>):valid(activeUrl)?<iframe key={`${mode}-${refreshTick}`} title={mode==='desktop'?'Remote VNC desktop':'Remote terminal'} src={activeUrl} onLoad={async()=>{const up=await invoke<boolean>('probe_viewer',{url:activeUrl}).catch(()=>false);setViewerNoAnswer(!up);setViewerConnected(up);}} allow="clipboard-read; clipboard-write; fullscreen"/>:<div className="ops-screen-empty"><span>◫</span><strong>SESSION VIEWER STANDBY</strong><p>Connect a trusted noVNC / wayvnc web endpoint or ttyd / web terminal endpoint below.</p><small>No desktop feed is being simulated.</small></div>}</div>
        {mode==='desktop'&&<div className="ops-sandbox" role="group" aria-label="Sandbox desktop">
          <div className="inline-controls"><span className={sandbox?.running?'status-enabled':'status-disabled'} data-testid="sandbox-state">SANDBOX DESKTOP: {!sandbox?'CHECKING…':!sandbox.found?'NOT FOUND':!sandbox.docker_ready?'DOCKER NOT RUNNING':sandbox.running?(sandbox.vnc_up?'RUNNING':'RUNNING, noVNC NOT UP YET'):'STOPPED'}</span>
            <button onClick={()=>void startSandbox()} disabled={!!sandboxBusy||!sandbox?.found||!!sandbox?.running}>{sandboxBusy==='start'?'STARTING…':'START SANDBOX DESKTOP'}</button>
            <button onClick={()=>void stopSandbox()} disabled={!!sandboxBusy||!sandbox?.running}>{sandboxBusy==='stop'?'STOPPING…':'STOP'}</button></div>
          <p className="fineprint">Start runs <code>docker compose up -d</code> in <code>docker/atlas-coder-sandbox</code>: one Docker container with a small Linux desktop, shown here through noVNC at 127.0.0.1:6080. It is not your Windows desktop. Stop runs <code>docker compose stop</code> (the container and its workspace stay). Atlas also starts it when Atlas opens and stops it when Atlas closes, but only if Atlas started it.</p>
        </div>}
        {mode==='desktop'?<label className="field-label">noVNC / VNC web client URL<input value={viewerUrl} onChange={e=>setViewerUrl(e.target.value)} placeholder="https://host.example/vnc.html?autoconnect=1"/></label>:mode==='terminal'?<label className="field-label">SSH web terminal URL<input value={terminalUrl} onChange={e=>setTerminalUrl(e.target.value)} placeholder="https://host.example/"/></label>:<label className="field-label">Agent screenshot endpoint URL<input value={snapshotUrl} onChange={e=>setSnapshotUrl(e.target.value)} placeholder="https://agent-host/screenshot.png"/></label>}
        <div className="inline-controls"><button onClick={saveViewer}>SAVE SESSION SETTINGS</button>{mode!=='snapshot'&&<button onClick={()=>void openViewerWindow()}>OPEN IN WINDOW</button>}<button onClick={refreshFrame}>REFRESH FRAME</button></div>
        {viewerMsg&&<p className="node-notice" role="status">{viewerMsg}</p>}
        <p className="fineprint">Desktop and terminal views embed an existing HTTPS web client. Screenshot mode re-fetches the configured image URL every 3 seconds while this page is open. The sandbox desktop is the only VNC server Atlas starts. Atlas does not provision Wayland capture, SSH tunnels or per-agent credentials; use a VPN or authenticated reverse proxy for anything else. SAVE SESSION SETTINGS keeps the three addresses, OPEN IN WINDOW opens the address in your default browser, REFRESH FRAME reloads the frame.</p>
      </section>
      <section className="node-panel ops-feed"><div className="panel-title"><div><span className="eyebrow">03 / DIAGNOSTIC EVENT TRAIL</span><h2>Activity & connection events</h2></div><button onClick={()=>setEvents([])}>CLEAR</button></div>{[...(opsSnapshot?.mcp_audit?.events||[]).slice(0,80).map((ev:any,i:number)=>({id:'mcp-'+i,at:ev.timestamp?new Date(Number(ev.timestamp)*1000).toLocaleTimeString():'—',level:ev.status==='FAILED'?'ERROR':'INFO',source:ev.tool||ev.server||'MCP',message:ev.error||ev.summary||ev.status||'MCP tool event'})),...events].slice(0,150).map(ev=><div className="ops-event" key={ev.id}><time>{ev.at}</time><b className={'level-'+ev.level.toLowerCase()}>{ev.level}</b><strong>{ev.source}</strong><span>{ev.message}</span></div>)}{!events.length&&!(opsSnapshot?.mcp_audit?.events||[]).length&&<div className="empty-state">No diagnostic events yet. MCP audit and local connection failures appear here.</div>}<p className="fineprint">Live local feed combines MCP audit events and dashboard connection errors. It does not yet claim distributed trace correlation across remote worker processes.</p></section>
    </div>
  </main>;
}
export default function App() {
  const [health, setHealth] = useState<Health | null>(null); const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [message, setMessage] = useState('Starting Atlas services…'); const [error, setError] = useState(''); const [ready, setReady] = useState(false); const [busy, setBusy] = useState(false); const [view,setView]=useState<'chat'|'node'|'ops'|'swap'|'ctf'|'conduit'|'workflows'>('chat'); const [testsLoaded,setTestsLoaded]=useState(false); const [testsOpen,setTestsOpen]=useState(false);
  const [selectedConversationId,setSelectedConversationId]=useState<string|null>(null);
  const [activeChatId,setActiveChatId]=useState<string|null>(null);
  const [activeChatTitle,setActiveChatTitle]=useState('');
  const [liveSidebarOpen,setLiveSidebarOpen]=useState<boolean>(()=>localStorage.getItem('atlas.liveSidebar.open')!=='0');
  const [liveRunningCount,setLiveRunningCount]=useState(0);
  const [requestedLiveDoc,setRequestedLiveDoc]=useState<{path:string;nonce:number}|null>(null);
  const chatFrameRef=useRef<HTMLIFrameElement|null>(null); const testsFrameRef=useRef<HTMLIFrameElement|null>(null);
  const healthInFlightRef=useRef(false);
  const toggleLiveSidebar=useCallback(()=>{
    setLiveSidebarOpen(prev=>{
      const next=!prev;
      localStorage.setItem('atlas.liveSidebar.open',next?'1':'0');
      return next;
    });
  },[]);
  useEffect(()=>{
    const onKey=(e:KeyboardEvent)=>{
      if((e.ctrlKey||e.metaKey)&&e.shiftKey&&e.key.toLowerCase()==='l'){
        e.preventDefault();
        toggleLiveSidebar();
      }
    };
    window.addEventListener('keydown',onKey);
    return()=>window.removeEventListener('keydown',onKey);
  },[toggleLiveSidebar]);
  useEffect(()=>{
    const suppressShareMenu=(event:MouseEvent)=>{
      const target=event.target as HTMLElement|null;
      const selected=String(window.getSelection?.()||'').trim();
      if(selected||target?.closest('input,textarea,select,[contenteditable="true"]'))return;
      event.preventDefault();
    };
    window.addEventListener('contextmenu',suppressShareMenu);
    return()=>window.removeEventListener('contextmenu',suppressShareMenu);
  },[]);
  useEffect(()=>{
    const onKey=(e:KeyboardEvent)=>{
      if(e.key==='Escape'&&testsOpen){e.preventDefault();setTestsOpen(false);}
      else if(e.ctrlKey&&e.shiftKey&&(e.key==='T'||e.key==='t')){e.preventDefault();setTestsLoaded(true);setTestsOpen(o=>!o);}
    };
    const onSuiteMessage=(event:MessageEvent)=>{
      if(event.origin!=='http://127.0.0.1:8090'||event.source!==testsFrameRef.current?.contentWindow)return;
      const data=event.data;
      if(!data||typeof data!=='object'||data.version!==1)return;
      if(data.type==='atlas:close-test-suite')setTestsOpen(false);
      else if(data.type==='atlas:toggle-test-suite')setTestsOpen(o=>!o);
      else if(data.type==='atlas:open-quality-board'){
        // The Quality Board button lives in the Test Suite; the board itself is in the chat page.
        setTestsOpen(false);
        setView('chat');
        window.requestAnimationFrame(()=>{
          try{chatFrameRef.current?.contentWindow?.postMessage({type:'atlas:open-quality-board',version:1},'http://127.0.0.1:8090');}
          catch{/* chat frame not ready */}
        });
      }
    };
    window.addEventListener('keydown',onKey);
    window.addEventListener('message',onSuiteMessage);
    return()=>{window.removeEventListener('keydown',onKey);window.removeEventListener('message',onSuiteMessage);};
  },[testsOpen]);
  useEffect(()=>{ if(testsOpen) window.requestAnimationFrame(()=>testsFrameRef.current?.focus()); },[testsOpen]);
  useEffect(()=>{
    const onMessage=(event:MessageEvent)=>{
      const frame=chatFrameRef.current;
      if(event.origin!=='http://127.0.0.1:8090'||event.source!==frame?.contentWindow)return;
      const data=event.data;
      if(!data||typeof data!=='object'||data.version!==1)return;
      if(data.type==='atlas:open-conversation'){
        const id=typeof data.conversationId==='string'?data.conversationId:'';
        if(!/^[A-Za-z0-9_-]{1,128}$/.test(id))return;
        setSelectedConversationId(id);
        setView('ops');
      }else if(data.type==='atlas:active-chat'){
        const id=typeof data.conversationId==='string'?data.conversationId:'';
        setActiveChatId(id||null);
        setActiveChatTitle(typeof data.title==='string'?data.title:'');
      }else if(data.type==='atlas:open-live-doc'){
        const docPath=typeof data.path==='string'?data.path.trim():'';
        if(docPath){
          setLiveSidebarOpen(true);
          localStorage.setItem('atlas.liveSidebar.open','1');
          setRequestedLiveDoc({path:docPath,nonce:Date.now()});
        }
      }else if(data.type==='atlas:ui-theme'){
        const theme=data.theme==='optik'||data.theme==='dedsec'?data.theme:'atlasweb';
        document.documentElement.setAttribute('data-theme',theme);
      }else if(data.type==='atlas:toggle-live-sidebar'){
        if(typeof data.enabled==='boolean'&&data.enabled){
          setLiveSidebarOpen(true);
          localStorage.setItem('atlas.liveSidebar.open','1');
        }
      }
    };
    window.addEventListener('message',onMessage);
    return()=>window.removeEventListener('message',onMessage);
  },[]);
  const refresh = useCallback(async () => {
    if (healthInFlightRef.current) return;
    healthInFlightRef.current = true;
    try {
      const h = await invoke<Health>('health_check');
      setHealth(prev => prev && prev.atlas_api === h.atlas_api && prev.llama_swap === h.llama_swap && prev.atlas_api_detail === h.atlas_api_detail && prev.llama_detail === h.llama_detail ? prev : h);
      if (!h.atlas_api) {
        setMetrics(await invoke<Metrics>('system_metrics'));
      }
      if (h.atlas_api) {
        setReady(true);
        setError(prev => prev ? '' : prev);
      }
    } catch (e) {
      setError(String(e));
    } finally {
      healthInFlightRef.current = false;
    }
  }, []);
  const start = useCallback(async () => {setBusy(true);setError('');setMessage('Starting local inference and Atlas API…');try{const result=await invoke<string>('start_legacy_services');setMessage(result);await refresh();setReady(true);}catch(e){setError(String(e));setMessage('Atlas could not start. See the error and project logs.');}finally{setBusy(false);}},[refresh]);
  useEffect(()=>{void start();},[start]);
  // Fast checks only while starting. Once ready, a slow health check feeds the llama-swap banner; none while the window is hidden.
  useEffect(()=>{const timer=window.setInterval(()=>{if(!document.hidden)void refresh();},ready?15000:2500);return()=>window.clearInterval(timer);},[ready,refresh]);
  // Cache-bust the chat iframe URL once per app launch. WebView2 serves a stale cached
  // document for http://127.0.0.1:8090 even with Cache-Control: no-cache, which made every
  // frontend (index.html) change appear not to land. A fresh query each launch forces a real
  // fetch. Same origin, so chat history (data.json via /api/state) and localStorage are untouched.
  const chatUrlRef = useRef('http://127.0.0.1:8090/?v=' + Date.now());
  const openChatView = useCallback(() => {
    setView('chat');
    window.requestAnimationFrame(() => {
      const frame = chatFrameRef.current;
      if (!frame) return;
      try {
        if (!frame.src || !frame.src.startsWith('http://127.0.0.1:8090')) {
          frame.src = chatUrlRef.current;
          return;
        }
        frame.contentWindow?.postMessage({ type: 'atlas:show-chat', version: 1 }, 'http://127.0.0.1:8090');
        frame.contentWindow?.dispatchEvent(new Event('resize'));
      } catch {
        frame.src = chatUrlRef.current;
      }
    });
  }, []);
  const openSwarmBoard = useCallback(() => {
    setView('chat');
    window.requestAnimationFrame(() => {
      const frame = chatFrameRef.current;
      if (!frame) return;
      try {
        if (!frame.src || !frame.src.startsWith('http://127.0.0.1:8090')) {
          frame.src = chatUrlRef.current;
          return;
        }
        frame.contentWindow?.postMessage({ type: 'atlas:open-swarm-board', version: 1 }, 'http://127.0.0.1:8090');
        frame.contentWindow?.dispatchEvent(new Event('resize'));
      } catch {
        frame.src = chatUrlRef.current;
      }
    });
  }, []);
  const openChatById = useCallback((conversationId: string, runId?: string) => {
    setView('chat');
    window.requestAnimationFrame(() => {
      const frame = chatFrameRef.current;
      if (!frame) return;
      try {
        frame.contentWindow?.postMessage({ type: 'atlas:open-chat', conversation_id: conversationId, run_id: runId || '', version: 1 }, 'http://127.0.0.1:8090');
      } catch {
        /* ignore */
      }
    });
  }, []);
  const syncLiveHarnessToChat = useCallback((enabled: boolean) => {
    try {
      chatFrameRef.current?.contentWindow?.postMessage(
        { type: 'atlas:live-harness-sync', enabled, applyToActiveChat: true, version: 1 },
        'http://127.0.0.1:8090',
      );
    } catch {
      /* ignore */
    }
  }, []);
  const memoryPct=metrics?.memory_total_bytes?metrics.memory_used_bytes/metrics.memory_total_bytes*100:0;
  const chatFrameActive = view === 'chat';
  if(ready)return <div className="app-frame"><div className="frame-bar"><span className="frame-brand" lang="el" title="Parrhesia">✦ παρρησία</span><div className={`frame-status${health&&!health.atlas_api?' offline':''}`} title="MCP via Atlas Host"><i/> {health&&!health.atlas_api?'API OFFLINE':'ONLINE'}</div><nav className="desktop-nav" aria-label="Pages"><button className={view==='chat'?'selected':''} aria-current={view==='chat'?'page':undefined} onClick={openChatView}>CHAT</button><button className={view==='node'?'selected':''} aria-current={view==='node'?'page':undefined} onClick={()=>setView('node')}>ATLAS NODE</button><button className={view==='ops'?'selected':''} aria-current={view==='ops'?'page':undefined} onClick={()=>setView('ops')}>OPERATIONS</button><button className={view==='ctf'?'selected':''} aria-current={view==='ctf'?'page':undefined} onClick={()=>setView('ctf')}>IED</button><button className={view==='conduit'?'selected':''} aria-current={view==='conduit'?'page':undefined} onClick={()=>setView('conduit')}>CONDUIT</button><button className={view==='workflows'?'selected':''} aria-current={view==='workflows'?'page':undefined} onClick={()=>setView('workflows')}>WORKFLOWS</button><button className={view==='swap'?'selected':''} aria-current={view==='swap'?'page':undefined} onClick={()=>setView('swap')}>LLAMA-SWAP</button></nav><button className={`frame-tests-btn${testsOpen?' selected':''}`} aria-haspopup="dialog" aria-expanded={testsOpen} title="Open the Test Suite over this page (Ctrl+Shift+T)" onClick={()=>{setTestsLoaded(true);setTestsOpen(o=>!o);}}>TEST SUITE</button><button className={`frame-live-btn${liveSidebarOpen?' active':''}`} aria-pressed={liveSidebarOpen} onClick={toggleLiveSidebar} title="Toggle Live Task &amp; Docs Sidebar (Ctrl+Shift+L)"><span className={`ls-dot${liveRunningCount>0?' live':''}`}/>LIVE{liveRunningCount>0?<span className="ls-badge">{liveRunningCount}</span>:null}</button><button className="frame-refresh" onClick={()=>void refresh()} title="Refresh service status" aria-label="Refresh status">↻ STATUS</button></div><div className="app-workspace"><div className="app-main-pane"><iframe ref={chatFrameRef} title="Atlas Chat" src={chatUrlRef.current} style={{display:chatFrameActive?'block':'none'}} aria-hidden={!chatFrameActive} tabIndex={chatFrameActive?0:-1}/>{view==='node'?<NodeDashboard/>:view==='ops'?<OperationsDashboard selectedConversationId={selectedConversationId} onOpenSwarmBoard={openSwarmBoard}/>:view==='swap'?<div className="feature-pane dark"><PaneBoundary key='swap' name='LlamaSwap'><Suspense fallback={<div style={{padding:24,color:'#a99abf'}}>Loading llama-swap…</div>}><LlamaSwapApp onOpenChat={openChatById}/></Suspense></PaneBoundary></div>:view==='ctf'?<div className="feature-pane dark"><PaneBoundary key='ctf' name='CTF'><Suspense fallback={<div style={{padding:24,color:'#a99abf'}}>Loading IED…</div>}><CtfApp/></Suspense></PaneBoundary></div>:view==='conduit'?<div className="feature-pane dark"><PaneBoundary key='conduit' name='Conduit'><Suspense fallback={<div style={{padding:24,color:'#a99abf'}}>Loading Conduit…</div>}><ConduitApp/></Suspense></PaneBoundary></div>:view==='workflows'?<div className="feature-pane dark"><PaneBoundary key='workflows' name='Workflows'><Suspense fallback={<div style={{padding:24,color:'#a99abf'}}>Loading Workflows…</div>}><SwarmCoordApp/></Suspense></PaneBoundary></div>:null}</div><LiveSidebar open={liveSidebarOpen} activeChatId={activeChatId} activeChatTitle={activeChatTitle} requestedDoc={requestedLiveDoc} onClose={()=>{setLiveSidebarOpen(false);localStorage.setItem('atlas.liveSidebar.open','0');}} onRunningCountChange={setLiveRunningCount} onOpenChat={openChatById} onHarnessSync={syncLiveHarnessToChat}/>{testsLoaded&&<div className="tests-overlay" hidden={!testsOpen} onMouseDown={e=>{if(e.target===e.currentTarget)setTestsOpen(false);}}><div className="tests-overlay-panel" role="dialog" aria-modal="true" aria-label="Atlas Test Suite"><div className="tests-overlay-bar"><span>ATLAS TEST SUITE</span><button type="button" onClick={()=>setTestsOpen(false)}>CLOSE (ESC)</button></div><iframe ref={testsFrameRef} title="Atlas Test Suite" src="http://127.0.0.1:8090/test-suite" tabIndex={testsOpen?0:-1}/></div></div>}</div></div>;
  return <main className="shell"><header><div className="brand"><span className="mark">✦</span><b>ATLAS</b><small>RUST DESKTOP // LOCAL-FIRST RUNTIME</small></div><button onClick={start} disabled={busy}>{busy?'STARTING…':'RETRY START'}</button></header><section className="hero"><div><label>DESKTOP BOOTSTRAP</label><h1>Your local AI workspace is coming online.</h1><p>The Rust desktop shell supervises only the processes it starts. Your existing Atlas web interface, chats, MCP host and local models remain in the project folder.</p><p className="message">{message}</p></div><div className="ctx">LOCAL FIRST<br/><strong>RUST + REACT</strong><br/><small>PYTHON COMPATIBILITY BRIDGE</small></div></section><section className="grid"><article><label>ATLAS API · 8090</label><strong className={health?.atlas_api?'ok':'bad'}>{health?.atlas_api?'ONLINE':'WAITING'}</strong><small>{health?.atlas_api_detail||'Checking readiness…'}</small></article><article><label>LLAMA-SWAP · 8080</label><strong className={health?.llama_swap?'ok':'bad'}>{health?.llama_swap?'ONLINE':'WAITING'}</strong><small>{health?.llama_detail||'Checking readiness…'}</small></article><article><label>CPU</label><strong>{metrics?metrics.cpu_percent.toFixed(1)+'%':'—'}</strong><small>System-wide usage</small></article><article><label>MEMORY</label><strong>{metrics?(metrics.memory_used_bytes/1073741824).toFixed(1)+' GB':'—'}</strong><small>{metrics?`${memoryPct.toFixed(1)}% of ${(metrics.memory_total_bytes/1073741824).toFixed(1)} GB`:'Waiting'}</small><div className="bar"><i style={{width:`${memoryPct}%`}}/></div></article></section>{error&&<pre className="error">{error}{'\n\n'}Check that Python 3, llama-swap and the configured files in settings.json are available. Logs: logs/atlas-server.log and logs/llama-swap.log.</pre>}<section className="activity"><label>RUNTIME CONTRACT</label><p>Existing UI and Python orchestration are retained as a compatibility layer for this test build. MCP discovery and tool execution are wired into normal model chat. Rust owns desktop startup, health checks, system telemetry and shutdown. Tool execution is audited; execution alone is never labelled VERIFIED.</p><div className="states"><span className="verified">VERIFIED · independent proof</span><span className="unverified">EXECUTED_UNVERIFIED · tool ran</span><span className="failed">FAILED · execution/verification failed</span></div></section><footer>ATLAS · NO GLOBAL TASKKILL · NO DATA RESET · EXISTING PYTHON UI PRESERVED</footer></main>;
}
