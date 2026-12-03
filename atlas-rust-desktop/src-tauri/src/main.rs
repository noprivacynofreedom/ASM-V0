#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
mod atlas_node;
mod evidence;
mod plain_path;
mod process_supervisor;
mod sandbox;
mod telemetry;

use serde::{Deserialize, Serialize};
use std::{
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
};
use tauri::{Emitter, Manager, State};
use tauri_plugin_opener::OpenerExt;

#[derive(Default)]
struct RuntimeState {
    children: process_supervisor::OwnedChildren,
    shutdown_started: AtomicBool,
    shutdown_complete: AtomicBool,
}

#[derive(Deserialize)]
struct GoogleTokenResponse {
    id_token: Option<String>,
    access_token: Option<String>,
}

#[derive(Serialize)]
struct OAuthTokens {
    id_token: String,
    access_token: String,
}

#[tauri::command]
async fn start_google_oauth(
    app: tauri::AppHandle,
    window: tauri::Window,
    auth_url: String,
) -> Result<u16, String> {
    let config = tauri_plugin_oauth::OauthConfig {
        response: Some(
            "<html><body style='font-family:sans-serif;text-align:center;padding-top:4rem;'>
            <h2>Authentication complete</h2>
            <p>You can close this browser tab and return to Atlas.</p>
            </body></html>"
                .into(),
        ),
        ..Default::default()
    };

    let port = tauri_plugin_oauth::start_with_config(config, move |url| {
        let _ = window.emit("google-oauth-callback", url);
    })
    .map_err(|e| e.to_string())?;

    let full_url = auth_url.replace("__PORT__", &port.to_string());
    app.opener()
        .open_url(&full_url, None::<&str>)
        .map_err(|e| format!("Failed to open system browser: {e}"))?;

    Ok(port)
}

#[tauri::command]
async fn exchange_google_code(
    code: String,
    code_verifier: String,
    redirect_uri: String,
    client_id: String,
    client_secret: String,
) -> Result<OAuthTokens, String> {
    let client = reqwest::Client::new();
    let params = [
        ("code", code.as_str()),
        ("client_id", client_id.as_str()),
        ("client_secret", client_secret.as_str()),
        ("redirect_uri", redirect_uri.as_str()),
        ("grant_type", "authorization_code"),
        ("code_verifier", code_verifier.as_str()),
    ];

    let res = client
        .post("https://oauth2.googleapis.com/token")
        .form(&params)
        .send()
        .await
        .map_err(|e| format!("Token request failed: {e}"))?;

    if !res.status().is_success() {
        let body = res.text().await.unwrap_or_default();
        return Err(format!("Google token exchange error: {body}"));
    }

    let parsed: GoogleTokenResponse = res
        .json()
        .await
        .map_err(|e| format!("Failed to parse token JSON: {e}"))?;

    Ok(OAuthTokens {
        id_token: parsed.id_token.ok_or("Missing id_token in response")?,
        access_token: parsed.access_token.unwrap_or_default(),
    })
}

/// Everything Atlas Chat stores lives under here: %LOCALAPPDATA%\atlas-chat\data.
/// A private build can name another folder: build-release.ps1 reads "data_root" from
/// local-build.json (never exported) into ATLAS_BUILD_DATA_ROOT at compile time.
/// That folder is used only when it already exists, so the same installer on another PC
/// still uses %LOCALAPPDATA%. Uninstalling never removes the data folder.
const BUILD_DATA_ROOT: Option<&str> = option_env!("ATLAS_BUILD_DATA_ROOT");

fn data_base() -> PathBuf {
    if let Some(root) = BUILD_DATA_ROOT.map(str::trim).filter(|r| !r.is_empty()) {
        let root = PathBuf::from(root);
        if root.is_dir() {
            return root;
        }
    }
    std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
        .join("atlas-chat")
        .join("data")
}

fn f_data(sub: &str) -> PathBuf {
    data_base().join(sub)
}

/// Must run before Tauri creates the window: the WebView reads its data
/// folder at creation, and child processes inherit TEMP and the engine home.
fn pin_storage_to_f() {
    let tmp = f_data("tmp");
    std::fs::create_dir_all(&tmp).unwrap_or_else(|e| {
        panic!("Atlas Chat needs its data folder to be writable: {} ({e})", tmp.display())
    });
    std::env::set_var("WEBVIEW2_USER_DATA_FOLDER", f_data("webview"));
    std::env::set_var("ATLAS_DEV_ENGINE_HOME", f_data("dev-engine"));
    std::env::set_var("TEMP", &tmp);
    std::env::set_var("TMP", &tmp);
}

struct NodeState {
    manager: Arc<atlas_node::NodeManager>,
}
impl NodeState {
    fn new() -> Self {
        Self {
            manager: Arc::new(atlas_node::NodeManager::new(f_data("node"))),
        }
    }
}

#[derive(Serialize)]
struct Health {
    atlas_api: bool,
    llama_swap: bool,
    atlas_api_detail: String,
    llama_detail: String,
}

#[tauri::command]
async fn health_check() -> Health {
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(2))
        .build()
        .unwrap();
    let atlas = client.get("http://127.0.0.1:8090/api/health").send().await;
    let swap = client.get("http://127.0.0.1:8080/v1/models").send().await;
    Health {
        atlas_api: atlas.as_ref().is_ok_and(|r| r.status().is_success()),
        llama_swap: swap.as_ref().is_ok_and(|r| r.status().is_success()),
        atlas_api_detail: atlas
            .map(|r| format!("HTTP {}", r.status()))
            .unwrap_or_else(|e| e.to_string()),
        llama_detail: swap
            .map(|r| format!("HTTP {}", r.status()))
            .unwrap_or_else(|e| e.to_string()),
    }
}

/// Proxy a GET/POST to the local HexStrike AI server (default 127.0.0.1:8888, override
/// with HEXSTRIKE_URL). The HexStrike server sends no CORS headers, so the WebView cannot
/// call it directly — this forwards the request server-side. POST is used for process
/// control and tool dispatch, which the CTF dashboard gates behind a scope-approval modal.
#[tauri::command]
async fn hexstrike_proxy(
    method: String,
    path: String,
    body: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    if !path.starts_with('/') || path.contains("..") {
        return Err("Invalid HexStrike path".into());
    }
    let base =
        std::env::var("HEXSTRIKE_URL").unwrap_or_else(|_| "http://127.0.0.1:8888".to_string());
    let url = format!("{}{}", base.trim_end_matches('/'), path);
    // /api/command answers when the command ends. HexStrike stops it after 300 s.
    let seconds = if path == "/api/command" { 310 } else { 20 };
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(seconds))
        .build()
        .map_err(|e| e.to_string())?;
    let request = match method.to_ascii_uppercase().as_str() {
        "GET" => client.get(&url),
        "POST" => client.post(&url).json(&body.unwrap_or(serde_json::Value::Null)),
        other => return Err(format!("Unsupported method: {other}")),
    };
    let response = request
        .send()
        .await
        .map_err(|e| format!("HexStrike request failed: {e}"))?;
    let status = response.status();
    let value: serde_json::Value = response
        .json()
        .await
        .map_err(|e| format!("Invalid HexStrike response: {e}"))?;
    if !status.is_success() {
        return Err(format!("HexStrike {}: {}", status, value));
    }
    Ok(value)
}

/// Last `n` non-blank lines of a (small) log file, for a startup-failure message.
fn tail_of_log(path: &std::path::Path, n: usize) -> String {
    match std::fs::read_to_string(path) {
        Ok(text) => {
            let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).collect();
            let start = lines.len().saturating_sub(n);
            lines[start..].join("\n")
        }
        Err(_) => "(no log output)".to_string(),
    }
}

/// Start the HexStrike server (`tools/hexstrike/hexstrike_serve.py`) in the background.
/// The script is a dev-tree tool, not bundled in the installer. Lookup order:
/// env `HEXSTRIKE_SERVE` (full path to the script), then the checkout this exe was built from.
/// Demo-only placeholder binaries built from `rust-tools/` (a separate, uncommitted-until-now dev
/// folder): each one prints a line or two and exits. None of them scans, exploits, or connects to
/// anything real; this allow-list exists so the command can never be made to run anything else.
const RUST_TOOL_NAMES: &[&str] = &[
    "rust-scan", "rust-msf", "rust-nuclei", "rust-exploit",
    "rust-c2", "rust-ghost", "rust-stealth", "rust-shell",
];

/// Find `rust-tools/target/release/<tool>` next to this checkout, or in the main checkout when
/// this build is a git worktree (same search `hexstrike_start` uses for `hexstrike-ai`).
fn find_rust_tool(tool: &str) -> Option<PathBuf> {
    if let Ok(dir) = std::env::var("RUST_TOOLS_DIR") {
        let p = PathBuf::from(dir).join(exe_name(tool));
        if p.is_file() {
            return Some(p);
        }
    }
    let built_from = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let mut candidates: Vec<PathBuf> = built_from
        .ancestors()
        .map(|a| a.join("rust-tools").join("target").join("release").join(exe_name(tool)))
        .collect();
    if let Some(main_root) = main_checkout(built_from) {
        candidates.push(main_root.join("rust-tools").join("target").join("release").join(exe_name(tool)));
    }
    candidates.into_iter().find(|p| p.is_file())
}

fn exe_name(tool: &str) -> String {
    if cfg!(windows) { format!("{tool}.exe") } else { tool.to_string() }
}

/// The main repository folder, when `folder` sits inside a linked git worktree (its `.git` is a
/// file: "gitdir: <main>/.git/worktrees/<name>"). Else `None`.
fn main_checkout(folder: &std::path::Path) -> Option<PathBuf> {
    for ancestor in folder.ancestors() {
        let git = ancestor.join(".git");
        if let Ok(text) = std::fs::read_to_string(&git) {
            let text = text.trim();
            if let Some(rest) = text.strip_prefix("gitdir:") {
                let gitdir = PathBuf::from(rest.trim());
                if gitdir.parent()?.file_name()? == "worktrees" && gitdir.parent()?.parent()?.file_name()? == ".git" {
                    return gitdir.parent()?.parent()?.parent().map(PathBuf::from);
                }
            }
            return None;
        }
    }
    None
}

/// Run one of the fixed demo placeholders in `RUST_TOOL_NAMES` with the given flags and return
/// its combined stdout+stderr. Capped at 3s: enough for a stub that sleeps briefly and prints;
/// a stub that loops forever (rust-c2's heartbeat demo) is killed and whatever it printed by then
/// is returned, same as clicking Stop would.
#[tauri::command]
async fn rust_tool_run(tool: String, args: Vec<String>) -> Result<String, String> {
    if !RUST_TOOL_NAMES.contains(&tool.as_str()) {
        return Err(format!("Unknown rust-tools demo: {tool}"));
    }
    let bin = find_rust_tool(&tool).ok_or_else(|| {
        format!(
            "Cannot find the compiled {tool} demo. Build it: cd rust-tools && cargo build --release. \
             Set RUST_TOOLS_DIR to point at its target/release folder if it is built elsewhere."
        )
    })?;
    let mut cmd = std::process::Command::new(&bin);
    cmd.args(&args)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Could not start {tool} ({e})."))?;
    let mut stdout = child.stdout.take();
    let mut stderr = child.stderr.take();
    let (out, status) = tokio::task::spawn_blocking(move || {
        use std::io::Read;
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
        let status = loop {
            if let Ok(Some(s)) = child.try_wait() {
                break Some(s);
            }
            if std::time::Instant::now() >= deadline {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
            std::thread::sleep(std::time::Duration::from_millis(50));
        };
        let mut buf = String::new();
        if let Some(s) = stdout.as_mut() {
            let _ = s.read_to_string(&mut buf);
        }
        if let Some(s) = stderr.as_mut() {
            let _ = s.read_to_string(&mut buf);
        }
        (buf, status)
    })
    .await
    .map_err(|e| e.to_string())?;
    let note = if status.is_none() { "\n(stopped after 3s: this demo loops forever)" } else { "" };
    Ok(format!("{}{}", out.trim_end(), note))
}

/// Python: env `ATLAS_PYTHON`, else `python`. Output goes to `<temp>/atlas-hexstrike.log`.
/// Watches the child ~2s: if it exits in that window (missing hexstrike-ai checkout, Docker not
/// running, bad interpreter) the real reason is returned, instead of a blank 5-minute health poll.
/// Otherwise returns at once; the dashboard polls `/health` to see when it is up.
#[tauri::command]
async fn hexstrike_start(docker: bool) -> Result<String, String> {
    let base =
        std::env::var("HEXSTRIKE_URL").unwrap_or_else(|_| "http://127.0.0.1:8888".to_string());
    if probe_viewer(base.clone()).await {
        return Ok("HexStrike is already running.".into());
    }
    let built_from = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let script = std::env::var("HEXSTRIKE_SERVE")
        .map(PathBuf::from)
        .unwrap_or_else(|_| built_from.join("../tools/hexstrike/hexstrike_serve.py"));
    if !script.is_file() {
        return Err(format!(
            "Cannot find hexstrike_serve.py at {}. Set HEXSTRIKE_SERVE to its full path.",
            script.display()
        ));
    }
    let log_path = std::env::temp_dir().join("atlas-hexstrike.log");
    let log = std::fs::File::create(&log_path).map_err(|e| format!("Cannot write log: {e}"))?;
    let log_err = log.try_clone().map_err(|e| e.to_string())?;
    let python = std::env::var("ATLAS_PYTHON").unwrap_or_else(|_| "python".to_string());
    let mut cmd = std::process::Command::new(python);
    cmd.arg(&script);
    if docker {
        cmd.arg("--docker");
    }
    if let Some(dir) = script.parent() {
        cmd.current_dir(dir);
    }
    cmd.stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::from(log))
        .stderr(std::process::Stdio::from(log_err));
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Could not start Python ({e}). Set ATLAS_PYTHON to python.exe."))?;
    // Fast-fail: a launch that dies in the first ~2s (missing checkout, Docker down, import
    // error) should show the real reason now, not after the dashboard polls /health for minutes.
    // The child is not killed on drop, so if it survives the window it keeps serving.
    for _ in 0..8 {
        tokio::time::sleep(std::time::Duration::from_millis(250)).await;
        match child.try_wait() {
            Ok(Some(status)) => {
                return Err(format!(
                    "HexStrike stopped right after starting ({status}).\n{}",
                    tail_of_log(&log_path, 6)
                ));
            }
            Ok(None) => {}
            Err(e) => return Err(format!("Lost track of the HexStrike process: {e}")),
        }
    }
    Ok(format!(
        "Starting HexStrike{}. Log: {}",
        if docker {
            " in Docker (first start can take minutes)"
        } else {
            ""
        },
        log_path.display()
    ))
}

/// True when something accepts a TCP connection at the URL's host and port.
/// An iframe fires onLoad for error pages too, so the UI asks this first.
#[tauri::command]
async fn probe_viewer(url: String) -> bool {
    tokio::task::spawn_blocking(move || {
        use std::net::{TcpStream, ToSocketAddrs};
        let rest = url.trim().split("://").nth(1).unwrap_or("");
        let host_port = rest.split(['/', '?', '#']).next().unwrap_or("");
        let target = if host_port.contains(':') {
            host_port.to_string()
        } else if url.trim().to_ascii_lowercase().starts_with("https") {
            format!("{host_port}:443")
        } else {
            format!("{host_port}:80")
        };
        target
            .to_socket_addrs()
            .ok()
            .and_then(|mut a| a.next())
            .map(|addr| TcpStream::connect_timeout(&addr, std::time::Duration::from_secs(2)).is_ok())
            .unwrap_or(false)
    })
    .await
    .unwrap_or(false)
}
/// Sandbox desktop (noVNC) for the Operations page: state, Start and Stop. See sandbox.rs.
#[tauri::command]
async fn sandbox_status(sb: tauri::State<'_, Arc<sandbox::Sandbox>>) -> Result<sandbox::View, String> {
    let sb = sb.inner().clone();
    tokio::task::spawn_blocking(move || sandbox::view(&sb))
        .await
        .map_err(|e| e.to_string())
}
#[tauri::command]
async fn sandbox_start(sb: tauri::State<'_, Arc<sandbox::Sandbox>>) -> Result<sandbox::Reply, String> {
    let sb = sb.inner().clone();
    tokio::task::spawn_blocking(move || sandbox::start_now(&sb, &f_data("logs").join("sandbox.log")))
        .await
        .map_err(|e| e.to_string())
}
#[tauri::command]
async fn sandbox_stop(sb: tauri::State<'_, Arc<sandbox::Sandbox>>) -> Result<sandbox::Reply, String> {
    let sb = sb.inner().clone();
    tokio::task::spawn_blocking(move || sandbox::stop_now(&sb, &f_data("logs").join("sandbox.log")))
        .await
        .map_err(|e| e.to_string())
}
#[tauri::command]
fn system_metrics() -> telemetry::SystemMetrics {
    telemetry::snapshot()
}

/// Live GPU load and VRAM. Runs off the UI thread; the Operations page calls it only while visible.
#[tauri::command]
async fn gpu_telemetry() -> Result<Vec<telemetry::GpuLive>, String> {
    tokio::task::spawn_blocking(telemetry::gpu_live)
        .await
        .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn local_ops_snapshot() -> Result<serde_json::Value, String> {
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(3))
        .build()
        .map_err(|e| e.to_string())?;
    let state = client
        .get("http://127.0.0.1:8090/api/state")
        .send()
        .await
        .map_err(|e| format!("Atlas state API unavailable: {e}"))?;
    if !state.status().is_success() {
        return Err(format!("Atlas state API returned HTTP {}", state.status()));
    }
    let app_state = state
        .json::<serde_json::Value>()
        .await
        .map_err(|e| format!("Atlas state JSON invalid: {e}"))?;
    let audit = client
        .get("http://127.0.0.1:8090/api/mcp/audit")
        .send()
        .await;
    let mcp_events = match audit {
        Ok(r) if r.status().is_success() => r
            .json::<serde_json::Value>()
            .await
            .unwrap_or_else(|_| serde_json::json!({"events":[]})),
        _ => serde_json::json!({"events":[]}),
    };
    Ok(
        serde_json::json!({"state":app_state,"mcp_audit":mcp_events,"captured_at_unix":std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_secs()}),
    )
}
#[tauri::command]
async fn ops_conversation_diagnostics(
    conversation_id: String,
) -> Result<serde_json::Value, String> {
    let id = conversation_id.trim();
    if id.is_empty()
        || id.len() > 128
        || !id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
    {
        return Err("Invalid conversation ID".into());
    }
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(8))
        .build()
        .map_err(|e| e.to_string())?;
    let response = client
        .get(format!("http://127.0.0.1:8090/api/ops/conversations/{id}"))
        .send()
        .await
        .map_err(|e| format!("Atlas conversation diagnostics API unavailable: {e}"))?;
    let status = response.status();
    if status == reqwest::StatusCode::NOT_FOUND {
        return Err("Conversation was not found in Atlas saved chat state".into());
    }
    if !status.is_success() {
        return Err(format!("Conversation diagnostics returned HTTP {status}"));
    }
    response
        .json::<serde_json::Value>()
        .await
        .map_err(|e| format!("Invalid conversation diagnostics response: {e}"))
}

#[tauri::command]
async fn start_legacy_services(state: State<'_, RuntimeState>) -> Result<String, String> {
    if state.shutdown_started.load(Ordering::Acquire) {
        return Err("Atlas is shutting down; refusing to start new services".into());
    }
    state.children.start().await
}
#[tauri::command]
async fn stop_owned_services(state: State<'_, RuntimeState>) -> Result<String, String> {
    state.children.stop();
    Ok("Stopped only Atlas-owned child processes.".into())
}
#[tauri::command]
fn record_tool_result(tool: String, ok: bool, summary: String) -> evidence::EvidenceRecord {
    evidence::record_execution(&tool, ok, &summary)
}

#[tauri::command]
fn node_status(state: State<'_, NodeState>) -> Result<atlas_node::NodeStatus, String> {
    state.manager.status()
}
#[tauri::command]
fn node_config_view(state: State<'_, NodeState>) -> Result<atlas_node::NodeConfigView, String> {
    state.manager.config_view()
}
#[tauri::command]
fn node_identity(state: State<'_, NodeState>) -> Result<serde_json::Value, String> {
    state.manager.public_identity()
}
#[tauri::command]
fn node_set_enabled(
    enabled: bool,
    state: State<'_, NodeState>,
) -> Result<atlas_node::NodeStatus, String> {
    state.manager.set_enabled(enabled)
}
#[tauri::command]
fn node_update_policy(
    allow_remote_workloads: bool,
    allow_networked_inference: bool,
    max_cpu_percent: u8,
    max_memory_mb: u64,
    state: State<'_, NodeState>,
) -> Result<atlas_node::NodeStatus, String> {
    state.manager.update_policy(
        allow_remote_workloads,
        allow_networked_inference,
        max_cpu_percent,
        max_memory_mb,
    )
}
#[tauri::command]
fn node_configure(
    gateway_url: String,
    ollama_url: String,
    trusted_scheduler_key_hex: String,
    allowed_images: Vec<String>,
    state: State<'_, NodeState>,
) -> Result<atlas_node::NodeStatus, String> {
    let mut c = state.manager.config_for_ui()?;
    let next_gateway = gateway_url.trim_end_matches('/').to_string();
    if c.gateway_url != next_gateway {
        c.node_token.clear();
    }
    c.gateway_url = next_gateway;
    c.ollama_url = ollama_url.trim_end_matches('/').to_string();
    c.trusted_scheduler_key_hex = trusted_scheduler_key_hex.trim().to_string();
    c.allowed_images = allowed_images
        .into_iter()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .collect();
    state.manager.save_config(c)?;
    state.manager.status()
}
#[tauri::command]
async fn node_register(state: State<'_, NodeState>) -> Result<serde_json::Value, String> {
    state.manager.register().await
}
#[tauri::command]
async fn node_network_status(state: State<'_, NodeState>) -> Result<serde_json::Value, String> {
    state.manager.network_status().await
}
#[tauri::command]
async fn node_submit_inference(
    model: String,
    prompt: String,
    max_tokens: u32,
    state: State<'_, NodeState>,
) -> Result<serde_json::Value, String> {
    state
        .manager
        .submit_inference(model, prompt, max_tokens)
        .await
}
#[tauri::command]
fn node_execute_workload(
    workload: atlas_node::WorkloadEnvelope,
    state: State<'_, NodeState>,
) -> Result<serde_json::Value, String> {
    state.manager.execute_signed_workload(workload)
}
#[tauri::command]
fn node_contribution_ledger(state: State<'_, NodeState>) -> serde_json::Value {
    state.manager.ledger()
}
#[tauri::command]
async fn node_local_models(state: State<'_, NodeState>) -> Result<serde_json::Value, String> {
    state.manager.local_models().await
}
#[tauri::command]
async fn node_benchmark_local(
    model: String,
    prompt: String,
    state: State<'_, NodeState>,
) -> Result<serde_json::Value, String> {
    state.manager.benchmark_local(model, prompt).await
}

fn main() {
    pin_storage_to_f();
    tauri::Builder::default()
        .plugin(tauri_plugin_oauth::init())
        .plugin(tauri_plugin_opener::init())
        .manage(RuntimeState::default())
        .manage(NodeState::new())
        .manage(Arc::new(sandbox::Sandbox::new()))
        .setup(|app| {
            #[cfg(debug_assertions)]
            let runtime_root = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("../..")
                .canonicalize()?;
            #[cfg(not(debug_assertions))]
            let runtime_root = app.path().resource_dir()?.join("atlas");
            // Both sources give `\\?\C:\...`. The backend passes its own path to Node, cmd.exe and git,
            // and they fail on that prefix (browser tools: "no attribute '_playwright'").
            let runtime_root = plain_path::plain_path(runtime_root);
            let data_root = f_data("app");
            std::fs::create_dir_all(&data_root)?;
            if !runtime_root.join("server.py").is_file() {
                return Err(
                    "Atlas backend resources are missing from the selected runtime root".into(),
                );
            }
            let settings_target = data_root.join("settings.json");
            if !settings_target.exists() {
                let bundled = runtime_root.join("settings.json");
                if bundled.is_file() {
                    std::fs::copy(bundled, &settings_target)?;
                } else {
                    // No settings are shipped: this PC only. setup_my_server.py adds the model server.
                    let defaults = serde_json::json!({
                        "upstream_host": "127.0.0.1", "upstream_port": 8080, "server_port": 8090
                    });
                    std::fs::write(&settings_target, defaults.to_string())?;
                }
            }
            std::env::set_var("ATLAS_RUNTIME_ROOT", &runtime_root);
            std::env::set_var("ATLAS_DATA_DIR", &data_root);
            std::env::set_var(
                "ATLAS_OBSERVABILITY_DB",
                data_root.join("data").join("observability.sqlite3"),
            );
            std::env::set_var("PYTHONDONTWRITEBYTECODE", "1");
            // Atlas window chrome: tint the native Windows 11 title bar to the app background so it
            // blends with the dark Atlas theme instead of the default grey. Best-effort: any failure
            // (older Windows, missing attribute) is ignored and leaves the default bar untouched.
            #[cfg(windows)]
            {
                use windows::Win32::Foundation::HWND;
                use windows::Win32::Graphics::Dwm::{
                    DwmSetWindowAttribute, DWMWA_BORDER_COLOR, DWMWA_CAPTION_COLOR, DWMWA_TEXT_COLOR,
                };
                if let Some(win) = app.get_webview_window("main") {
                    if let Ok(h) = win.hwnd() {
                        let hwnd = HWND(h.0 as *mut std::ffi::c_void);
                        let caption: u32 = 0x0021_1A2C; // #2c1a21-ish deep plum (COLORREF 0x00BBGGRR)
                        let text: u32 = 0x00E6_E1F0; // light lavender title text
                        let border: u32 = 0x0021_1A2C;
                        unsafe {
                            let _ = DwmSetWindowAttribute(
                                hwnd,
                                DWMWA_CAPTION_COLOR,
                                &caption as *const _ as *const std::ffi::c_void,
                                4,
                            );
                            let _ = DwmSetWindowAttribute(
                                hwnd,
                                DWMWA_TEXT_COLOR,
                                &text as *const _ as *const std::ffi::c_void,
                                4,
                            );
                            let _ = DwmSetWindowAttribute(
                                hwnd,
                                DWMWA_BORDER_COLOR,
                                &border as *const _ as *const std::ffi::c_void,
                                4,
                            );
                        }
                    }
                }
            }
            #[cfg(debug_assertions)]
            std::env::set_var("ATLAS_PROJECT_ROOT", &runtime_root);
            let manager = app.state::<NodeState>().manager.clone();
            // Fills the cached GPU list and Docker flag. Without this the UI shows 0 GPU(s) forever.
            let hw_manager = manager.clone();
            tauri::async_runtime::spawn(async move {
                hw_manager.run_hardware_discovery().await;
            });
            tauri::async_runtime::spawn(async move {
                manager.run_agent_loop().await;
            });
            // Starts the coder sandbox (Docker) in the background. It is stopped again when Atlas closes.
            // ATLAS_SANDBOX_AUTOSTART=0 turns this off. Details go to <data>\\logs\\sandbox.log.
            sandbox::autostart(
                app.state::<Arc<sandbox::Sandbox>>().inner().clone(),
                f_data("logs").join("sandbox.log"),
            );
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            health_check,
            system_metrics,
            gpu_telemetry,
            probe_viewer,
            sandbox_status,
            sandbox_start,
            sandbox_stop,
            hexstrike_start,
            rust_tool_run,
            local_ops_snapshot,
            ops_conversation_diagnostics,
            start_legacy_services,
            stop_owned_services,
            record_tool_result,
            node_status,
            node_config_view,
            node_identity,
            node_set_enabled,
            node_update_policy,
            node_configure,
            node_register,
            node_network_status,
            node_submit_inference,
            node_execute_workload,
            node_contribution_ledger,
            node_local_models,
            node_benchmark_local,
            start_google_oauth,
            exchange_google_code,
            hexstrike_proxy
        ])
        .build(tauri::generate_context!())
        .expect("error while building Atlas")
        .run(|app, event| {
            match event {
                tauri::RunEvent::ExitRequested { api, .. } => {
                    let runtime = app.state::<RuntimeState>();
                    // Prevent the first close request until the owned children have stopped.
                    // Once shutdown_complete is set, allow the programmatic exit through.
                    if !runtime.shutdown_complete.load(Ordering::Acquire) {
                        api.prevent_exit();
                    }
                    if !runtime.shutdown_complete.load(Ordering::Acquire)
                        && runtime
                            .shutdown_started
                            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
                            .is_ok()
                    {
                        let handle = app.clone();
                        tauri::async_runtime::spawn(async move {
                            handle.state::<NodeState>().manager.shutdown();
                            let state = handle.state::<RuntimeState>();
                            state.children.stop();
                            // Stops the sandbox only if Atlas started it.
                            let sandbox_handle = handle.state::<Arc<sandbox::Sandbox>>().inner().clone();
                            let _ = tokio::task::spawn_blocking(move || {
                                sandbox::stop_at_exit(&sandbox_handle, &f_data("logs").join("sandbox.log"));
                            })
                            .await;
                            state.shutdown_complete.store(true, Ordering::Release);
                            drop(state);
                            handle.exit(0);
                        });
                    }
                }
                tauri::RunEvent::Exit => {
                    // Last-resort exact-handle cleanup if the host forces process exit.
                    app.state::<NodeState>().manager.shutdown();
                    app.state::<RuntimeState>().children.stop();
                    sandbox::stop_at_exit(
                        app.state::<Arc<sandbox::Sandbox>>().inner(),
                        &f_data("logs").join("sandbox.log"),
                    );
                }
                _ => {}
            }
        });
}


#[cfg(test)]
mod hexstrike_tests {
    use super::hexstrike_proxy;

    /// Live: needs `python tools/hexstrike_serve.py` running. HEXSTRIKE_URL picks the port.
    /// Run: cargo test hexstrike -- --ignored
    #[tokio::test]
    #[ignore = "needs a running HexStrike server"]
    async fn proxy_reaches_hexstrike_and_waits_for_a_slow_command() {
        let health = hexstrike_proxy("GET".into(), "/health".into(), None)
            .await
            .expect("health");
        assert_eq!(health["status"], "healthy");
        let processes = hexstrike_proxy("GET".into(), "/api/processes/list".into(), None)
            .await
            .expect("process list");
        assert_eq!(processes["success"], true);
        // Longer than the 20 s limit that suits the status calls.
        let slow = if cfg!(windows) {
            "ping -n 26 127.0.0.1"
        } else {
            "sleep 25"
        };
        let body = serde_json::json!({ "command": slow, "use_cache": false });
        let result = hexstrike_proxy("POST".into(), "/api/command".into(), Some(body))
            .await
            .expect("slow command");
        assert_eq!(result["return_code"], 0, "{result}");
    }
}
