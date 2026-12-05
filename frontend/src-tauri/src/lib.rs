use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::ffi::OsString;
use std::fs;
use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
#[cfg(not(target_os = "windows"))]
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};
use tauri::menu::{CheckMenuItem, Menu, MenuItem};
use tauri::tray::TrayIconBuilder;
use tauri::{
    AppHandle, Emitter, LogicalSize, Manager, PhysicalPosition, Position, RunEvent, Size, State,
    WindowEvent,
};
use tauri_plugin_autostart::ManagerExt as AutostartManagerExt;
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};
use tauri_plugin_notification::NotificationExt;
use uuid::Uuid;

#[cfg(target_os = "windows")]
mod single_instance;

#[cfg(target_os = "windows")]
use std::os::windows::ffi::OsStrExt;
#[cfg(target_os = "windows")]
use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, WAIT_OBJECT_0, WAIT_TIMEOUT};
#[cfg(target_os = "windows")]
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
#[cfg(target_os = "windows")]
use windows_sys::Win32::System::Threading::{
    CreateProcessW, GetExitCodeProcess, ResumeThread, TerminateProcess, WaitForSingleObject,
    CREATE_NO_WINDOW, CREATE_SUSPENDED, CREATE_UNICODE_ENVIRONMENT, PROCESS_INFORMATION,
    STARTUPINFOW,
};

#[derive(Debug, Deserialize)]
struct AppYamlRoot {
    server: Option<ServerYaml>,
    ui: Option<UiYaml>,
}

#[derive(Debug, Deserialize)]
struct ServerYaml {
    host: Option<String>,
    port: Option<u16>,
}

#[derive(Debug, Deserialize)]
struct UiYaml {
    dashboard_hotkey: Option<String>,
}

#[derive(Debug, Deserialize)]
struct UiStateResponse {
    hud_x: Option<i32>,
    hud_y: Option<i32>,
}

#[derive(Debug, Clone, Serialize)]
pub struct BackendConfigPayload {
    pub base_url: String,
    pub ws_url: String,
    pub token: String,
}

#[derive(Debug, Clone, Serialize)]
struct DashboardVisibilityPayload {
    visible: bool,
    module_id: Option<String>,
}

enum WindowVisibilityAction {
    ShowDashboard(Option<String>),
    HideDashboard,
    ToggleDashboard,
    ToggleHud,
}

#[derive(Debug, Clone, Serialize)]
struct BackendStatusPayload {
    status: String,
    attempt: u32,
    message: String,
}

#[derive(Debug, Clone)]
struct RuntimePaths {
    is_installed: bool,
    launch_dir: PathBuf,
    base_dir: PathBuf,
    isolated_data: bool,
    config_dir: PathBuf,
    example_config_dir: Option<PathBuf>,
    plugins_dir: Option<PathBuf>,
    secrets_path: PathBuf,
    dpapi_path: PathBuf,
}

#[cfg(target_os = "windows")]
struct JobHandle(HANDLE);

#[cfg(target_os = "windows")]
unsafe impl Send for JobHandle {}

#[cfg(target_os = "windows")]
unsafe impl Sync for JobHandle {}

#[cfg(target_os = "windows")]
impl Drop for JobHandle {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                CloseHandle(self.0);
            }
            self.0 = std::ptr::null_mut();
        }
    }
}

struct BackendProcess {
    #[cfg(target_os = "windows")]
    handle: HANDLE,
    #[cfg(not(target_os = "windows"))]
    child: Child,
}

#[cfg(target_os = "windows")]
unsafe impl Send for BackendProcess {}

#[cfg(target_os = "windows")]
unsafe impl Sync for BackendProcess {}

impl BackendProcess {
    fn try_wait(&mut self) -> Result<Option<i32>, String> {
        #[cfg(target_os = "windows")]
        unsafe {
            let wait = WaitForSingleObject(self.handle, 0);
            if wait == WAIT_OBJECT_0 {
                let mut code: u32 = 0;
                GetExitCodeProcess(self.handle, &mut code);
                Ok(Some(code as i32))
            } else if wait == WAIT_TIMEOUT {
                Ok(None)
            } else {
                Err(format!("WaitForSingleObject failed: {wait}"))
            }
        }
        #[cfg(not(target_os = "windows"))]
        {
            self.child
                .try_wait()
                .map(|opt| opt.map(|s| s.code().unwrap_or(-1)))
                .map_err(|e| e.to_string())
        }
    }

    fn kill_and_wait(&mut self) {
        #[cfg(target_os = "windows")]
        unsafe {
            TerminateProcess(self.handle, 1);
            WaitForSingleObject(self.handle, 3000);
        }
        #[cfg(not(target_os = "windows"))]
        {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

#[cfg(target_os = "windows")]
impl Drop for BackendProcess {
    fn drop(&mut self) {
        if !self.handle.is_null() {
            unsafe {
                CloseHandle(self.handle);
            }
            self.handle = std::ptr::null_mut();
        }
    }
}

struct AppState {
    backend_ready: AtomicBool,
    backend_instance: String,
    runtime: Mutex<RuntimePaths>,
    host: Mutex<String>,
    port: Mutex<u16>,
    token: String,
    backend_child: Mutex<Option<BackendProcess>>,
    #[cfg(target_os = "windows")]
    job_handle: Mutex<Option<JobHandle>>,
    shutting_down: AtomicBool,
    hud_pos_restored: AtomicBool,
    pending_hud_pos: Mutex<Option<(i32, i32, Instant)>>,
    hud_before_dashboard: Mutex<Option<bool>>,
    toggle_hud_item: Mutex<Option<MenuItem<tauri::Wry>>>,
    click_through: Mutex<bool>,
    click_through_item: Mutex<Option<CheckMenuItem<tauri::Wry>>>,
    mute_item: Mutex<Option<CheckMenuItem<tauri::Wry>>>,
    autostart_item: Mutex<Option<CheckMenuItem<tauri::Wry>>>,
}

fn get_runtime_paths(state: &AppState) -> RuntimePaths {
    state
        .runtime
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .clone()
}

fn get_host_port(state: &AppState) -> (String, u16) {
    let host = state
        .host
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .clone();
    let port = *state.port.lock().unwrap_or_else(|p| p.into_inner());
    (host, port)
}

fn find_project_root_opt() -> Option<PathBuf> {
    let mut candidates = Vec::new();
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.clone());
        let mut cur = cwd.parent().map(Path::to_path_buf);
        for _ in 0..4 {
            if let Some(dir) = cur {
                candidates.push(dir.clone());
                cur = dir.parent().map(Path::to_path_buf);
            }
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        let mut cur = exe.parent().map(Path::to_path_buf);
        for _ in 0..6 {
            if let Some(dir) = cur {
                candidates.push(dir.clone());
                cur = dir.parent().map(Path::to_path_buf);
            }
        }
    }

    for dir in candidates {
        if dir.join("backend").join("main.py").exists() {
            return Some(dir);
        }
    }
    None
}

fn detect_runtime_paths(resource_dir: Option<PathBuf>) -> RuntimePaths {
    let is_installed = !cfg!(debug_assertions);
    let dev_root = if is_installed {
        None
    } else {
        find_project_root_opt()
    };

    let default_root = if is_installed {
        if let Ok(val) = std::env::var("LOCALAPPDATA") {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                PathBuf::from(trimmed).join("jkxt-public")
            } else {
                std::env::current_exe()
                    .ok()
                    .and_then(|p| p.parent().map(Path::to_path_buf))
                    .unwrap_or_else(|| PathBuf::from("."))
            }
        } else {
            std::env::current_exe()
                .ok()
                .and_then(|p| p.parent().map(Path::to_path_buf))
                .unwrap_or_else(|| PathBuf::from("."))
        }
    } else {
        dev_root.unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")))
    };
    let base_dir = std::env::var("MONITOR_BASE_DIR")
        .ok()
        .filter(|value| !value.trim().is_empty())
        .map(|value| default_root.join(value.trim()))
        .unwrap_or_else(|| default_root.clone());
    let isolated_data = base_dir != default_root && !matches!(
        (fs::canonicalize(&base_dir), fs::canonicalize(&default_root)),
        (Ok(base), Ok(default)) if base == default
    );
    // Development Python imports resolve from the source tree, including for an isolated data root.
    let launch_dir = if is_installed { base_dir.clone() } else { default_root };

    let config_dir = match std::env::var("MONITOR_CONFIG_DIR") {
        Ok(val) if !val.trim().is_empty() => base_dir.join(val.trim()),
        _ => base_dir.join("config"),
    };

    let example_config_dir = if is_installed {
        resource_dir.and_then(|res| {
            let cfg_sub = res.join("config");
            if cfg_sub.join("app.example.yaml").exists() {
                Some(cfg_sub)
            } else if res.join("app.example.yaml").exists() {
                Some(res)
            } else {
                Some(cfg_sub)
            }
        })
    } else {
        Some(launch_dir.join("config"))
    };

    let plugins_dir = match std::env::var("MONITOR_PLUGINS_DIR") {
        Ok(val) if !val.trim().is_empty() => Some(base_dir.join(val.trim())),
        _ if is_installed => Some(base_dir.join("plugins")),
        _ => None,
    };

    let data_dir = base_dir.join("data");
    let secrets_path = match std::env::var("MONITOR_SECRETS_PATH") {
        Ok(val) if !val.trim().is_empty() => base_dir.join(val.trim()),
        _ => data_dir.join("secrets.enc"),
    };
    let dpapi_path = match std::env::var("MONITOR_DPAPI_PATH") {
        Ok(val) if !val.trim().is_empty() => base_dir.join(val.trim()),
        _ => data_dir.join("master.dpapi"),
    };

    let _ = fs::create_dir_all(&config_dir);
    let _ = fs::create_dir_all(&data_dir);
    if let Some(ref pdir) = plugins_dir {
        let _ = fs::create_dir_all(pdir);
    }

    RuntimePaths {
        is_installed,
        launch_dir,
        base_dir,
        isolated_data,
        config_dir,
        example_config_dir,
        plugins_dir,
        secrets_path,
        dpapi_path,
    }
}

fn load_runtime_settings(runtime: &RuntimePaths) -> (String, u16, String) {
    let mut host = "127.0.0.1".to_string();
    let mut port: u16 = 18776;
    let mut hotkey = "Ctrl+Alt+M".to_string();

    let mut candidates = vec![
        runtime.config_dir.join("app.yaml"),
        runtime.config_dir.join("app.example.yaml"),
    ];
    if let Some(ref ex_dir) = runtime.example_config_dir {
        candidates.push(ex_dir.join("app.example.yaml"));
    }

    let chosen = candidates.into_iter().find(|p| p.exists());
    if let Some(path) = chosen {
        if let Ok(content) = fs::read_to_string(path) {
            if let Ok(parsed) = serde_yaml::from_str::<AppYamlRoot>(&content) {
                if let Some(srv) = parsed.server {
                    if let Some(h) = srv.host {
                        if !h.is_empty() {
                            host = h;
                        }
                    }
                    if let Some(p) = srv.port {
                        port = p;
                    }
                }
                if let Some(ui) = parsed.ui {
                    if let Some(hk) = ui.dashboard_hotkey {
                        if !hk.is_empty() {
                            hotkey = hk;
                        }
                    }
                }
            }
        }
    }

    if let Ok(port_env) = std::env::var("MONITOR_PORT") {
        if let Ok(parsed_port) = port_env.trim().parse::<u16>() {
            port = parsed_port;
        }
    }

    (host, port, hotkey)
}

fn resolve_python_executable(root: &Path) -> PathBuf {
    #[cfg(target_os = "windows")]
    let venv_py = root.join("backend").join(".venv").join("Scripts").join("python.exe");
    #[cfg(not(target_os = "windows"))]
    let venv_py = root.join("backend").join(".venv").join("bin").join("python");

    if venv_py.exists() {
        venv_py
    } else {
        PathBuf::from("python")
    }
}

fn resolve_backend_executable(runtime: &RuntimePaths) -> Option<(PathBuf, Vec<String>)> {
    if runtime.is_installed {
        if let Ok(exe) = std::env::current_exe() {
            if let Some(dir) = exe.parent() {
                let sidecar = dir.join("monitor-backend.exe");
                if sidecar.exists() {
                    return Some((sidecar, Vec::new()));
                }
                let sidecar_triple = dir.join("monitor-backend-x86_64-pc-windows-msvc.exe");
                if sidecar_triple.exists() {
                    return Some((sidecar_triple, Vec::new()));
                }
            }
        }
        None
    } else {
        let py = resolve_python_executable(&runtime.launch_dir);
        Some((py, Vec::new()))
    }
}

#[cfg(all(test, debug_assertions))]
mod runtime_tests;

#[cfg(target_os = "windows")]
fn create_kill_on_close_job() -> Option<JobHandle> {
    unsafe {
        let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if handle.is_null() {
            return None;
        }
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let ok = SetInformationJobObject(
            handle,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const core::ffi::c_void,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        );
        if ok == 0 {
            CloseHandle(handle);
            return None;
        }
        Some(JobHandle(handle))
    }
}

#[cfg(target_os = "windows")]
fn quote_win_arg(arg: &str) -> String {
    if !arg.is_empty() && !arg.contains([' ', '\t', '"', '\n', '\r']) {
        return arg.to_string();
    }
    let mut out = String::from("\"");
    let mut backslashes = 0usize;
    for ch in arg.chars() {
        if ch == '\\' {
            backslashes += 1;
        } else if ch == '"' {
            out.push_str(&"\\".repeat(backslashes * 2 + 1));
            out.push('"');
            backslashes = 0;
        } else {
            if backslashes > 0 {
                out.push_str(&"\\".repeat(backslashes));
                backslashes = 0;
            }
            out.push(ch);
        }
    }
    if backslashes > 0 {
        out.push_str(&"\\".repeat(backslashes * 2));
    }
    out.push('"');
    out
}

#[cfg(target_os = "windows")]
fn to_wide_null(s: &std::ffi::OsStr) -> Vec<u16> {
    s.encode_wide().chain(std::iter::once(0)).collect()
}

fn build_backend_env(runtime: &RuntimePaths, port: u16, token: &str) -> Vec<(String, OsString)> {
    let mut vars = vec![
        (
            "MONITOR_BASE_DIR".to_string(),
            runtime.base_dir.as_os_str().to_os_string(),
        ),
        (
            "MONITOR_CONFIG_DIR".to_string(),
            runtime.config_dir.as_os_str().to_os_string(),
        ),
        ("MONITOR_PORT".to_string(), OsString::from(port.to_string())),
        ("MONITOR_LOCAL_TOKEN".to_string(), OsString::from(token)),
    ];
    if let Some(ref ex_dir) = runtime.example_config_dir {
        vars.push((
            "MONITOR_EXAMPLE_CONFIG_DIR".to_string(),
            ex_dir.as_os_str().to_os_string(),
        ));
    }
    if let Some(ref pdir) = runtime.plugins_dir {
        vars.push((
            "MONITOR_PLUGINS_DIR".to_string(),
            pdir.as_os_str().to_os_string(),
        ));
    }
    if runtime.is_installed || runtime.isolated_data {
        vars.push((
            "MONITOR_SECRETS_PATH".to_string(),
            runtime.secrets_path.as_os_str().to_os_string(),
        ));
        vars.push((
            "MONITOR_DPAPI_PATH".to_string(),
            runtime.dpapi_path.as_os_str().to_os_string(),
        ));
    }
    if runtime.isolated_data && std::env::var("MONITOR_KEYRING_SERVICE").unwrap_or_default().trim().is_empty() {
        vars.push((
            "MONITOR_KEYRING_SERVICE".to_string(),
            OsString::from(format!("jkxt-public:{}", runtime.base_dir.display())),
        ));
    }
    vars
}

fn spawn_backend_process(
    app: &AppHandle,
    runtime: &RuntimePaths,
    host: &str,
    port: u16,
    token: &str,
) -> Result<BackendProcess, String> {
    let (exe_path, mut extra_args) = resolve_backend_executable(runtime)
        .ok_or_else(|| "未找到内置后端 Sidecar 可执行文件".to_string())?;

    if !runtime.is_installed {
        extra_args = vec![
            "-m".to_string(),
            "uvicorn".to_string(),
            "backend.main:app".to_string(),
            "--host".to_string(),
            host.to_string(),
            "--port".to_string(),
            port.to_string(),
        ];
    }

    let mut env_overrides = build_backend_env(runtime, port, token);
    env_overrides.push(("JKXT_BACKEND_INSTANCE".to_string(), OsString::from(app.state::<AppState>().backend_instance.as_str())));

    #[cfg(target_os = "windows")]
    {
        let mut cmd_parts = vec![quote_win_arg(&exe_path.to_string_lossy())];
        for arg in &extra_args {
            cmd_parts.push(quote_win_arg(arg));
        }
        let mut cmd_wide: Vec<u16> = cmd_parts
            .join(" ")
            .encode_utf16()
            .chain(std::iter::once(0))
            .collect();
        let cwd_wide = to_wide_null(runtime.launch_dir.as_os_str());

        let mut env_map: BTreeMap<String, (OsString, OsString)> = BTreeMap::new();
        for (k, v) in std::env::vars_os() {
            let k_upper = k.to_string_lossy().to_uppercase();
            env_map.insert(k_upper, (k, v));
        }
        for (k, v) in env_overrides {
            env_map.insert(k.to_uppercase(), (OsString::from(k), v));
        }
        let mut env_block: Vec<u16> = Vec::new();
        for (_, (k, v)) in env_map {
            env_block.extend(k.encode_wide());
            env_block.push('=' as u16);
            env_block.extend(v.encode_wide());
            env_block.push(0);
        }
        env_block.push(0);

        unsafe {
            let mut startup: STARTUPINFOW = std::mem::zeroed();
            startup.cb = std::mem::size_of::<STARTUPINFOW>() as u32;
            let mut proc_info: PROCESS_INFORMATION = std::mem::zeroed();

            let ok = CreateProcessW(
                std::ptr::null(),
                cmd_wide.as_mut_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                0,
                CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT,
                env_block.as_ptr() as *const core::ffi::c_void,
                cwd_wide.as_ptr(),
                &startup,
                &mut proc_info,
            );
            if ok == 0 {
                return Err(format!("启动监控后端进程失败: {}", std::io::Error::last_os_error()));
            }

            let state = app.state::<AppState>();
            let assigned = {
                let guard = state.job_handle.lock().unwrap_or_else(|p| p.into_inner());
                if let Some(ref job) = *guard {
                    AssignProcessToJobObject(job.0, proc_info.hProcess) != 0
                } else {
                    false
                }
            };
            if !assigned {
                TerminateProcess(proc_info.hProcess, 1);
                CloseHandle(proc_info.hThread);
                CloseHandle(proc_info.hProcess);
                return Err("无法将后端进程绑定到 Windows Job Object".to_string());
            }

            if ResumeThread(proc_info.hThread) == u32::MAX {
                TerminateProcess(proc_info.hProcess, 1);
                CloseHandle(proc_info.hThread);
                CloseHandle(proc_info.hProcess);
                return Err("恢复后端挂起主线程失败".to_string());
            }
            CloseHandle(proc_info.hThread);
            Ok(BackendProcess {
                handle: proc_info.hProcess,
            })
        }
    }

    #[cfg(not(target_os = "windows"))]
    {
        let _ = app;
        let mut cmd = Command::new(exe_path);
        cmd.current_dir(&runtime.launch_dir)
            .args(&extra_args)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        for (k, v) in env_overrides {
            cmd.env(k, v);
        }
        let child = cmd
            .spawn()
            .map_err(|e| format!("启动监控后端进程失败: {e}"))?;
        Ok(BackendProcess { child })
    }
}

fn resolve_socket_addr(host: &str, port: u16) -> Option<std::net::SocketAddr> {
    (host, port).to_socket_addrs().ok()?.next()
}

fn is_port_in_use(host: &str, port: u16) -> bool {
    if let Some(addr) = resolve_socket_addr(host, port) {
        return TcpStream::connect_timeout(&addr, Duration::from_millis(250)).is_ok();
    }
    false
}

fn http_request_local(
    host: &str,
    port: u16,
    method: &str,
    path: &str,
    token: &str,
    body: Option<&str>,
    timeout_ms: u64,
) -> Option<(u16, String)> {
    let addr = resolve_socket_addr(host, port)?;
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(timeout_ms)).ok()?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(timeout_ms)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(timeout_ms)));

    let payload = body.unwrap_or("");
    let mut req = format!("{method} {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n");
    if !token.is_empty() {
        req.push_str(&format!("X-Local-Token: {token}\r\n"));
    }
    if !payload.is_empty() {
        req.push_str("Content-Type: application/json\r\n");
        req.push_str(&format!("Content-Length: {}\r\n", payload.len()));
    }
    req.push_str("\r\n");
    if !payload.is_empty() {
        req.push_str(payload);
    }

    stream.write_all(req.as_bytes()).ok()?;
    let mut raw = Vec::new();
    let _ = stream.read_to_end(&mut raw);
    let text = String::from_utf8_lossy(&raw).to_string();
    let first_line = text.lines().next()?;
    let status_code = first_line
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse::<u16>().ok())?;
    let body_part = text
        .split_once("\r\n\r\n")
        .map(|(_, b)| b.to_string())
        .unwrap_or_default();
    Some((status_code, body_part))
}

fn emit_backend_status(app: &AppHandle, status: &str, attempt: u32, message: &str) {
    let payload = BackendStatusPayload {
        status: status.to_string(),
        attempt,
        message: message.to_string(),
    };
    let _ = app.emit_to("hud", "backend:status", payload.clone());
    let _ = app.emit_to("dashboard", "backend:status", payload);
}

fn wait_for_backend_ready(app: &AppHandle, timeout: Duration) -> Result<(), String> {
    let state = app.state::<AppState>();
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if state.shutting_down.load(Ordering::SeqCst) {
            return Err("系统正在退出".to_string());
        }
        {
            let mut guard = state.backend_child.lock().unwrap_or_else(|p| p.into_inner());
            if let Some(child) = guard.as_mut() {
                match child.try_wait() {
                    Ok(Some(code)) => return Err(format!("后端进程提前退出 ({code})")),
                    Err(e) => return Err(format!("检查后端进程状态失败: {e}")),
                    Ok(None) => {}
                }
            } else {
                return Err("后端进程句柄不存在".to_string());
            }
        }

        let (host, port) = get_host_port(&state);
        if let Some((code, body)) = http_request_local(
            &host,
            port,
            "GET",
            "/health",
            "",
            None,
            600,
        ) {
            if code == 200 && serde_json::from_str::<serde_json::Value>(&body)
                .ok().and_then(|reply| reply["instance"].as_str().map(str::to_owned))
                == Some(state.backend_instance.clone())
            {
                return Ok(());
            }
        }
        std::thread::sleep(Duration::from_millis(200));
    }
    Err("等待后端鉴权健康检查超时".to_string())
}

fn restore_hud_position(app: &AppHandle) {
    let state = app.state::<AppState>();
    let (host, port) = get_host_port(&state);
    let mut target_pos: Option<(i32, i32)> = None;

    if let Some((200, body)) = http_request_local(
        &host,
        port,
        "GET",
        "/api/v1/ui/state",
        &state.token,
        None,
        800,
    ) {
        if let Ok(parsed) = serde_json::from_str::<UiStateResponse>(&body) {
            if let (Some(x), Some(y)) = (parsed.hud_x, parsed.hud_y) {
                target_pos = Some((x, y));
            }
        }
    }

    if let Some(win) = app.get_webview_window("hud") {
        let mut final_pos = (40i32, 40i32);
        if let Ok(monitors) = win.available_monitors() {
            if let Some((saved_x, saved_y)) = target_pos {
                let in_work_area = monitors.iter().any(|m| {
                    let wa = m.work_area();
                    let min_x = wa.position.x - 40;
                    let max_x = wa.position.x + wa.size.width as i32 - 80;
                    let min_y = wa.position.y;
                    let max_y = wa.position.y + wa.size.height as i32 - 32;
                    saved_x >= min_x && saved_x <= max_x && saved_y >= min_y && saved_y <= max_y
                });
                if in_work_area {
                    final_pos = (saved_x, saved_y);
                } else if let Ok(Some(primary)) = win.primary_monitor() {
                    let wa = primary.work_area();
                    final_pos = (wa.position.x + 40, wa.position.y + 40);
                }
            }
        }
        if target_pos.is_some() {
            let _ = win.set_position(Position::Physical(PhysicalPosition::new(
                final_pos.0,
                final_pos.1,
            )));
        }
    }

    state.hud_pos_restored.store(true, Ordering::SeqCst);
}

fn start_hud_position_saver(app: AppHandle) {
    std::thread::spawn(move || {
        loop {
            let state = app.state::<AppState>();
            if state.shutting_down.load(Ordering::SeqCst) {
                break;
            }
            let ready_to_save = {
                let mut guard = state.pending_hud_pos.lock().unwrap_or_else(|p| p.into_inner());
                if let Some((x, y, at)) = *guard {
                    if at.elapsed() >= Duration::from_millis(500) {
                        *guard = None;
                        Some((x, y))
                    } else {
                        None
                    }
                } else {
                    None
                }
            };

            if let Some((x, y)) = ready_to_save.filter(|_| state.backend_ready.load(Ordering::SeqCst)) {
                let (host, port) = get_host_port(&state);
                let body = format!(r#"{{"hud_x":{x},"hud_y":{y}}}"#);
                let _ = http_request_local(
                    &host,
                    port,
                    "PUT",
                    "/api/v1/ui/state",
                    &state.token,
                    Some(&body),
                    800,
                );
            }
            std::thread::sleep(Duration::from_millis(200));
        }
    });
}

fn start_backend_supervisor(app: AppHandle) {
    std::thread::spawn(move || {
        let backoffs = [1u64, 2, 4];
        let mut retry_count: u32 = 0;
        let mut first_ready_done = false;

        loop {
            let state = app.state::<AppState>();
            if state.shutting_down.load(Ordering::SeqCst) {
                break;
            }
            let runtime = get_runtime_paths(&state);
            let (host, port) = get_host_port(&state);

            if is_port_in_use(&host, port) {
                let msg = format!("本地端口 {} 已被其他进程占用", port);
                emit_backend_status(&app, "failed", retry_count, &msg);
                let _ = app
                    .notification()
                    .builder()
                    .title("业务监控台启动失败")
                    .body(&msg)
                    .show();
                break;
            }

            let spawn_res = spawn_backend_process(
                &app,
                &runtime,
                &host,
                port,
                &state.token,
            );
            match spawn_res {
                Ok(child) => {
                    let mut guard = state.backend_child.lock().unwrap_or_else(|p| p.into_inner());
                    *guard = Some(child);
                }
                Err(err) => {
                    if retry_count >= backoffs.len() as u32 {
                        emit_backend_status(&app, "failed", retry_count, &err);
                        break;
                    }
                    let wait_sec = backoffs[retry_count as usize];
                    retry_count += 1;
                    emit_backend_status(
                        &app,
                        "reconnecting",
                        retry_count,
                        &format!("后端启动重试 ({retry_count}/3)..."),
                    );
                    sleep_with_stop(&state.shutting_down, Duration::from_secs(wait_sec));
                    continue;
                }
            }

            if let Err(err) = wait_for_backend_ready(&app, Duration::from_secs(18)) {
                {
                    let mut guard = state.backend_child.lock().unwrap_or_else(|p| p.into_inner());
                    if let Some(mut c) = guard.take() {
                        c.kill_and_wait();
                    }
                }
                if state.shutting_down.load(Ordering::SeqCst) {
                    break;
                }
                if retry_count >= backoffs.len() as u32 {
                    emit_backend_status(&app, "failed", retry_count, &err);
                    break;
                }
                let wait_sec = backoffs[retry_count as usize];
                retry_count += 1;
                emit_backend_status(
                    &app,
                    "reconnecting",
                    retry_count,
                    &format!("后端健康检查失败，尝试第 {retry_count}/3 次恢复..."),
                );
                sleep_with_stop(&state.shutting_down, Duration::from_secs(wait_sec));
                continue;
            }

            let healthy_since = Instant::now();
            state.backend_ready.store(true, Ordering::SeqCst);
            emit_backend_status(&app, "ready", retry_count, "");
            if !first_ready_done {
                first_ready_done = true;
                restore_hud_position(&app);
            }

            loop {
                if state.shutting_down.load(Ordering::SeqCst) {
                    return;
                }
                if healthy_since.elapsed() >= Duration::from_secs(60) {
                    retry_count = 0;
                }

                let exited = {
                    let mut guard = state.backend_child.lock().unwrap_or_else(|p| p.into_inner());
                    if let Some(child) = guard.as_mut() {
                        match child.try_wait() {
                            Ok(Some(_status)) => {
                                guard.take();
                                true
                            }
                            Ok(None) => false,
                            Err(_) => {
                                guard.take();
                                true
                            }
                        }
                    } else {
                        true
                    }
                };

                if exited {
                    state.backend_ready.store(false, Ordering::SeqCst);
                    if state.shutting_down.load(Ordering::SeqCst) {
                        return;
                    }
                    if retry_count >= backoffs.len() as u32 {
                        emit_backend_status(
                            &app,
                            "failed",
                            retry_count,
                            "后端连续异常退出，已达最大自愈次数",
                        );
                        return;
                    }
                    let wait_sec = backoffs[retry_count as usize];
                    retry_count += 1;
                    emit_backend_status(
                        &app,
                        "reconnecting",
                        retry_count,
                        &format!("后端意外退出，{wait_sec}s 后第 {retry_count}/3 次重启..."),
                    );
                    sleep_with_stop(&state.shutting_down, Duration::from_secs(wait_sec));
                    break;
                }

                std::thread::sleep(Duration::from_millis(500));
            }
        }
    });
}

fn sleep_with_stop(stop: &AtomicBool, dur: Duration) {
    let deadline = Instant::now() + dur;
    while Instant::now() < deadline {
        if stop.load(Ordering::SeqCst) {
            break;
        }
        std::thread::sleep(Duration::from_millis(200));
    }
}

fn shutdown_backend(app: &AppHandle) {
    let state = app.state::<AppState>();
    state.shutting_down.store(true, Ordering::SeqCst);

    if state.backend_ready.swap(false, Ordering::SeqCst) {
        let (host, port) = get_host_port(&state);
        let _ = http_request_local(
            &host,
            port,
            "POST",
            "/api/v1/system/shutdown",
            &state.token,
            Some("{}"),
            500,
        );
    }

    {
        let mut guard = state.backend_child.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(mut child) = guard.take() {
            let deadline = Instant::now() + Duration::from_secs(3);
            let mut exited = false;
            while Instant::now() < deadline {
                if let Ok(Some(_)) = child.try_wait() {
                    exited = true;
                    break;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            if !exited {
                child.kill_and_wait();
            }
        }
    }

    #[cfg(target_os = "windows")]
    {
        if let Ok(mut job_guard) = state.job_handle.lock() {
            job_guard.take();
        };
    }
}

fn set_hud_toggle_enabled(state: &AppState, enabled: bool) {
    let item = state
        .toggle_hud_item
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .clone();
    if let Some(item) = item {
        let _ = item.set_enabled(enabled);
    }
}

fn show_dashboard_inner(app: &AppHandle, module_id: Option<String>) -> tauri::Result<()> {
    let win = app
        .get_webview_window("dashboard")
        .ok_or(tauri::Error::WindowNotFound)?;
    if !win.is_visible()? {
        let hud = app.get_webview_window("hud");
        let hud_was_visible = hud
            .as_ref()
            .map(|hud| hud.is_visible())
            .transpose()?
            .unwrap_or(false);
        if let Some(hud) = hud.as_ref().filter(|_| hud_was_visible) {
            hud.hide()?;
        }
        if let Err(error) = win.show() {
            if let Some(hud) = hud.filter(|_| hud_was_visible) {
                let _ = hud.show();
            }
            return Err(error);
        }
        let state = app.state::<AppState>();
        *state
            .hud_before_dashboard
            .lock()
            .unwrap_or_else(|p| p.into_inner()) = Some(hud_was_visible);
        set_hud_toggle_enabled(&state, false);
    }
    let _ = win.unminimize();
    let _ = win.set_focus();
    app.emit_to(
        "dashboard",
        "dashboard:visibility",
        DashboardVisibilityPayload {
            visible: true,
            module_id,
        },
    )
}

fn hide_dashboard_inner(app: &AppHandle) -> tauri::Result<()> {
    let win = app
        .get_webview_window("dashboard")
        .ok_or(tauri::Error::WindowNotFound)?;
    win.hide()?;
    let emitted = app.emit_to(
        "dashboard",
        "dashboard:visibility",
        DashboardVisibilityPayload {
            visible: false,
            module_id: None,
        },
    );
    let state = app.state::<AppState>();
    let previous_visibility = *state
        .hud_before_dashboard
        .lock()
        .unwrap_or_else(|p| p.into_inner());
    set_hud_toggle_enabled(&state, true);
    if let (Some(was_visible), Some(hud)) = (previous_visibility, app.get_webview_window("hud")) {
        if was_visible {
            hud.show()?;
        } else {
            hud.hide()?;
        }
    }
    *state
        .hud_before_dashboard
        .lock()
        .unwrap_or_else(|p| p.into_inner()) = None;
    emitted
}

fn apply_window_visibility(app: &AppHandle, action: WindowVisibilityAction) -> tauri::Result<()> {
    match action {
        WindowVisibilityAction::ShowDashboard(module_id) => show_dashboard_inner(app, module_id),
        WindowVisibilityAction::HideDashboard => hide_dashboard_inner(app),
        WindowVisibilityAction::ToggleDashboard => {
            let win = app
                .get_webview_window("dashboard")
                .ok_or(tauri::Error::WindowNotFound)?;
            if win.is_visible()? {
                hide_dashboard_inner(app)
            } else {
                show_dashboard_inner(app, None)
            }
        }
        WindowVisibilityAction::ToggleHud => {
            // Ignore HUD toggles while the dashboard temporarily owns its visibility.
            if let Some(dashboard) = app.get_webview_window("dashboard") {
                if dashboard.is_visible()? {
                    return Ok(());
                }
            }
            if let Some(hud) = app.get_webview_window("hud") {
                if hud.is_visible()? {
                    hud.hide()?;
                } else {
                    hud.show()?;
                }
            }
            Ok(())
        }
    }
}

fn dispatch_window_visibility(
    app: &AppHandle,
    action: WindowVisibilityAction,
    complete: impl FnOnce(Result<(), String>) + Send + 'static,
) -> tauri::Result<()> {
    let app_handle = app.clone();
    app.run_on_main_thread(move || {
        complete(apply_window_visibility(&app_handle, action).map_err(|err| err.to_string()));
    })
}

fn request_window_visibility(app: &AppHandle, action: WindowVisibilityAction) {
    let result = dispatch_window_visibility(app, action, |result| {
        if let Err(error) = result {
            eprintln!("Window visibility change failed: {error}");
        }
    });
    if let Err(error) = result {
        eprintln!("Could not schedule window visibility change: {error}");
    }
}

async fn wait_for_window_visibility(
    app: &AppHandle,
    action: WindowVisibilityAction,
) -> Result<(), String> {
    let (reply, mut outcome) = tauri::async_runtime::channel(1);
    dispatch_window_visibility(app, action, move |result| {
        let _ = reply.try_send(result);
    })
    .map_err(|err| err.to_string())?;
    outcome
        .recv()
        .await
        .ok_or_else(|| "窗口状态切换未完成".to_string())?
}

fn apply_hud_click_through(app: &AppHandle, enabled: bool) -> Result<(), String> {
    if let Some(win) = app.get_webview_window("hud") {
        win.set_ignore_cursor_events(enabled)
            .map_err(|e| e.to_string())?;
    }
    let state = app.state::<AppState>();
    if let Ok(mut guard) = state.click_through.lock() {
        *guard = enabled;
    }
    if let Ok(guard) = state.click_through_item.lock() {
        if let Some(item) = guard.as_ref() {
            let _ = item.set_checked(enabled);
        }
    }
    let _ = app.emit_to("hud", "hud:click-through-changed", enabled);
    Ok(())
}

fn toggle_tray_mute(app: AppHandle) {
    std::thread::spawn(move || {
        let state = app.state::<AppState>();
        let currently_checked = state
            .mute_item
            .lock()
            .ok()
            .and_then(|g| g.as_ref().and_then(|item| item.is_checked().ok()))
            .unwrap_or(false);
        // CheckMenuItem 点击时 Tauri 会先切换视觉勾选状态，按当前勾选状态映射静音或取消静音
        let duration_sec = if currently_checked { 3600 } else { 0 };
        let body = format!(r#"{{"duration_sec":{duration_sec}}}"#);
        let (host, port) = get_host_port(&state);
        let ok = state.backend_ready.load(Ordering::SeqCst) && matches!(
            http_request_local(
                &host,
                port,
                "POST",
                "/api/v1/system/mute",
                &state.token,
                Some(&body),
                1000,
            ),
            Some((200, _))
        );
        if !ok {
            if let Ok(guard) = state.mute_item.lock() {
                if let Some(item) = guard.as_ref() {
                    let _ = item.set_checked(!currently_checked);
                }
            }
        }
    });
}

fn toggle_tray_autostart(app: AppHandle) {
    let state = app.state::<AppState>();
    if !get_runtime_paths(&state).is_installed {
        return;
    }

    let manager = app.autolaunch();
    let previous = manager.is_enabled().unwrap_or(false);
    let action_res = if previous {
        manager.disable()
    } else {
        manager.enable()
    };

    match action_res {
        Ok(()) => {
            let actual = manager.is_enabled().unwrap_or(!previous);
            if let Ok(guard) = state.autostart_item.lock() {
                if let Some(item) = guard.as_ref() {
                    let _ = item.set_checked(actual);
                }
            }
        }
        Err(err) => {
            let actual = manager.is_enabled().unwrap_or(previous);
            if let Ok(guard) = state.autostart_item.lock() {
                if let Some(item) = guard.as_ref() {
                    let _ = item.set_checked(actual);
                }
            }
            let _ = app
                .notification()
                .builder()
                .title("开机自启设置失败")
                .body(format!("已保留原状态: {err}"))
                .show();
        }
    }
}

#[tauri::command]
fn restart_monitor(app: AppHandle) {
    app.request_restart();
}

#[tauri::command]
fn get_backend_config(state: State<'_, AppState>) -> Result<BackendConfigPayload, String> {
    if !state.backend_ready.load(Ordering::SeqCst) {
        return Err("等待本机监控后端就绪".to_string());
    }
    let (host, port) = get_host_port(&state);
    Ok(BackendConfigPayload {
        base_url: format!("http://{host}:{port}"),
        ws_url: format!("ws://{host}:{port}/ws"),
        token: state.token.clone(),
    })
}

#[tauri::command]
fn resize_hud(app: AppHandle, width: f64, height: f64) -> Result<(), String> {
    if let Some(win) = app.get_webview_window("hud") {
        let w = width.clamp(120.0, 640.0);
        let h = height.clamp(36.0, 520.0);
        win.set_size(Size::Logical(LogicalSize::new(w, h)))
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[tauri::command]
fn set_hud_click_through(app: AppHandle, enabled: bool) -> Result<(), String> {
    apply_hud_click_through(&app, enabled)
}

#[tauri::command]
async fn open_dashboard_module(app: AppHandle, module_id: Option<String>) -> Result<(), String> {
    wait_for_window_visibility(&app, WindowVisibilityAction::ShowDashboard(module_id)).await
}

#[tauri::command]
async fn hide_dashboard(app: AppHandle) -> Result<(), String> {
    wait_for_window_visibility(&app, WindowVisibilityAction::HideDashboard).await
}

#[tauri::command]
async fn toggle_hud_visible(app: AppHandle) -> Result<(), String> {
    wait_for_window_visibility(&app, WindowVisibilityAction::ToggleHud).await
}

pub fn run() {
    let initial_runtime = detect_runtime_paths(None);
    #[cfg(target_os = "windows")]
    let (mut instance_guard, activation) = match single_instance::claim(&initial_runtime.base_dir) {
        Ok(Some((guard, activation))) => (Some(guard), activation),
        Ok(None) => return,
        Err(error) => {
            eprintln!("Could not claim the desktop instance: {error}");
            return;
        }
    };

    #[cfg(target_os = "windows")]
    if initial_runtime.isolated_data && std::env::var_os("WEBVIEW2_USER_DATA_FOLDER").is_none() {
        std::env::set_var("WEBVIEW2_USER_DATA_FOLDER", initial_runtime.base_dir.join("data/webview2-desktop"));
    }
    let (host, port, _hotkey) = load_runtime_settings(&initial_runtime);
    let token = Uuid::new_v4().to_string().replace('-', "");

    #[cfg(target_os = "windows")]
    let job_handle = create_kill_on_close_job();

    let app_state = AppState {
        backend_ready: AtomicBool::new(false),
        backend_instance: Uuid::new_v4().to_string(),
        runtime: Mutex::new(initial_runtime),
        host: Mutex::new(host),
        port: Mutex::new(port),
        token,
        backend_child: Mutex::new(None),
        #[cfg(target_os = "windows")]
        job_handle: Mutex::new(job_handle),
        shutting_down: AtomicBool::new(false),
        hud_pos_restored: AtomicBool::new(false),
        pending_hud_pos: Mutex::new(None),
        hud_before_dashboard: Mutex::new(None),
        toggle_hud_item: Mutex::new(None),
        click_through: Mutex::new(false),
        click_through_item: Mutex::new(None),
        mute_item: Mutex::new(None),
        autostart_item: Mutex::new(None),
    };

    let app = tauri::Builder::default()
        .manage(app_state)
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_autostart::Builder::new().app_name("jkxt-public").build())
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _shortcut, event| {
                    if event.state() == ShortcutState::Pressed {
                        request_window_visibility(app, WindowVisibilityAction::ToggleDashboard);
                    }
                })
                .build(),
        )
        .invoke_handler(tauri::generate_handler![
            get_backend_config,
            restart_monitor,
            resize_hud,
            set_hud_click_through,
            open_dashboard_module,
            hide_dashboard,
            toggle_hud_visible,
        ])
        .on_window_event(|window, event| match (window.label(), event) {
            ("dashboard", WindowEvent::CloseRequested { api, .. }) => {
                api.prevent_close();
                request_window_visibility(
                    window.app_handle(),
                    WindowVisibilityAction::HideDashboard,
                );
            }
            ("hud", WindowEvent::Moved(pos)) => {
                let app = window.app_handle();
                let state = app.state::<AppState>();
                if state.hud_pos_restored.load(Ordering::SeqCst)
                    && !state.shutting_down.load(Ordering::SeqCst)
                {
                    if let Ok(mut guard) = state.pending_hud_pos.lock() {
                        *guard = Some((pos.x, pos.y, Instant::now()));
                    }
                }
            }
            _ => {}
        })
        .setup(move |app| {
            // 安装版启动时补齐 bundle.resources 中的示例模板路径并加载真实配置，再写回 AppState
            let resolved_res_dir = app.path().resource_dir().ok();
            let runtime = detect_runtime_paths(resolved_res_dir);
            let is_installed = runtime.is_installed;
            let (resolved_host, resolved_port, resolved_hotkey) = load_runtime_settings(&runtime);

            if is_installed {
                if let Some(ref ex_dir) = runtime.example_config_dir {
                    let _ = fs::create_dir_all(&runtime.config_dir);
                    for (target_name, src_name) in [
                        ("app.yaml", "app.example.yaml"),
                        ("modules.yaml", "modules.example.yaml"),
                    ] {
                        let dst = runtime.config_dir.join(target_name);
                        let src = ex_dir.join(src_name);
                        if !dst.exists() && src.exists() {
                            let _ = fs::copy(&src, &dst);
                        }
                    }
                }
            }

            {
                let state = app.state::<AppState>();
                if let Ok(mut guard) = state.runtime.lock() {
                    *guard = runtime;
                };
                if let Ok(mut guard) = state.host.lock() {
                    *guard = resolved_host;
                };
                if let Ok(mut guard) = state.port.lock() {
                    *guard = resolved_port;
                };
            }

            let _ = app.global_shortcut().register(resolved_hotkey.as_str());

            let _ = app.emit_to(
                "dashboard",
                "dashboard:visibility",
                DashboardVisibilityPayload {
                    visible: false,
                    module_id: None,
                },
            );

            start_backend_supervisor(app.handle().clone());
            start_hud_position_saver(app.handle().clone());

            let toggle_hud_item =
                MenuItem::with_id(app, "toggle_hud", "显示 / 隐藏悬浮窗", true, None::<&str>)?;
            let toggle_dash_item =
                MenuItem::with_id(app, "toggle_dash", "打开 / 隐藏监控大屏", true, None::<&str>)?;
            let click_through_item = CheckMenuItem::with_id(
                app,
                "toggle_click_through",
                "锁定悬浮窗（鼠标穿透）",
                true,
                false,
                None::<&str>,
            )?;
            let mute_item = CheckMenuItem::with_id(
                app,
                "toggle_mute",
                "全局静音 1 小时",
                true,
                false,
                None::<&str>,
            )?;
            let quit_item = MenuItem::with_id(app, "quit", "退出业务监控台", true, None::<&str>)?;

            {
                let state = app.state::<AppState>();
                if let Ok(mut guard) = state.toggle_hud_item.lock() {
                    *guard = Some(toggle_hud_item.clone());
                };
                if let Ok(mut guard) = state.click_through_item.lock() {
                    *guard = Some(click_through_item.clone());
                };
                if let Ok(mut guard) = state.mute_item.lock() {
                    *guard = Some(mute_item.clone());
                };
            }

            let autostart_item_opt = if is_installed {
                let checked = app.autolaunch().is_enabled().unwrap_or(false);
                let item = CheckMenuItem::with_id(
                    app,
                    "toggle_autostart",
                    "开机自启",
                    true,
                    checked,
                    None::<&str>,
                )?;
                let state = app.state::<AppState>();
                if let Ok(mut guard) = state.autostart_item.lock() {
                    *guard = Some(item.clone());
                }
                Some(item)
            } else {
                None
            };

            let menu = if let Some(ref autostart_item) = autostart_item_opt {
                Menu::with_items(
                    app,
                    &[
                        &toggle_hud_item,
                        &toggle_dash_item,
                        &click_through_item,
                        &mute_item,
                        autostart_item,
                        &quit_item,
                    ],
                )?
            } else {
                Menu::with_items(
                    app,
                    &[
                        &toggle_hud_item,
                        &toggle_dash_item,
                        &click_through_item,
                        &mute_item,
                        &quit_item,
                    ],
                )?
            };

            let mut tray_builder = TrayIconBuilder::new()
                .menu(&menu)
                .tooltip(app.config().product_name.as_deref().unwrap_or("业务监控台"))
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "toggle_hud" => {
                        request_window_visibility(app, WindowVisibilityAction::ToggleHud);
                    }
                    "toggle_dash" => {
                        request_window_visibility(app, WindowVisibilityAction::ToggleDashboard);
                    }
                    "toggle_click_through" => {
                        let next = {
                            let state = app.state::<AppState>();
                            let cur = state.click_through.lock().map(|g| *g).unwrap_or(false);
                            !cur
                        };
                        let _ = apply_hud_click_through(app, next);
                    }
                    "toggle_mute" => {
                        toggle_tray_mute(app.clone());
                    }
                    "toggle_autostart" => {
                        toggle_tray_autostart(app.clone());
                    }
                    "quit" => {
                        shutdown_backend(app);
                        app.exit(0);
                    }
                    _ => {}
                });

            if let Some(icon) = app.default_window_icon().cloned() {
                tray_builder = tray_builder.icon(icon);
            }

            tray_builder.build(app)?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building tauri application");

    #[cfg(target_os = "windows")]
    let mut activation_listener = None;
    app.run(move |app_handle, event| {
        #[cfg(target_os = "windows")]
        if matches!(event, RunEvent::Ready) {
            let activation = activation.clone();
            let app = app_handle.clone();
            activation_listener = Some(std::thread::spawn(move || {
                let state = app.state::<AppState>();
                while activation.wait() && !state.shutting_down.load(Ordering::SeqCst) {
                    request_window_visibility(&app, WindowVisibilityAction::ShowDashboard(None));
                }
            }));
        }

        if matches!(event, RunEvent::ExitRequested { .. } | RunEvent::Exit) {
            shutdown_backend(app_handle);
        }

        #[cfg(target_os = "windows")]
        if matches!(event, RunEvent::Exit) {
            let _ = activation.signal();
            if let Some(listener) = activation_listener.take() {
                let _ = listener.join();
            }
            // Tauri launches the replacement process after this callback on restart.
            instance_guard.take();
        }
    });
}
