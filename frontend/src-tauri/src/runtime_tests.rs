use super::*;
use std::io::{BufRead, BufReader};
use std::net::TcpListener;
use std::process::Command;

#[test]
fn separate_source_and_runtime_root() {
    // Run the native resolver in a child so test environment overrides cannot leak into other tests.
    if let Some(scratch) = std::env::var_os("JKXT_PATH_TEST_CHILD") {
        let scratch = PathBuf::from(scratch);
        let runtime = detect_runtime_paths(None);
        assert!(runtime.isolated_data);
        assert_eq!(runtime.base_dir, scratch);
        assert_eq!(runtime.config_dir, scratch.join("config"));
        assert_eq!(runtime.secrets_path, scratch.join("data/secrets.enc"));
        assert_eq!(runtime.dpapi_path, scratch.join("data/master.dpapi"));
        assert!(runtime.launch_dir.join("backend/main.py").is_file());
        let env = build_backend_env(&runtime, 0, "isolated-test");
        assert!(env.iter().any(|(key, val)| key == "MONITOR_KEYRING_SERVICE"
            && val == &OsString::from(format!("jkxt-public:{}", scratch.display()))));
        fs::write(runtime.config_dir.join("app.yaml"), "server:\n  host: host.example.invalid\n").unwrap();
        let message = load_runtime_settings(&runtime).unwrap_err();
        assert!(message.contains("server.host"));
        assert!(!message.contains("host.example.invalid"));
        fs::write(
            runtime.config_dir.join("app.yaml"),
            "storage:\n  sqlite_path: records/test.db\n",
        )
        .unwrap();
        fs::write(runtime.config_dir.join("modules.yaml"),
            "modules:\n  - module_id: path_test\n    type: mock\n    name: isolated\n    category: agency\n").unwrap();
        let (python, _) = resolve_backend_executable(&runtime).unwrap();
        let status = Command::new(python)
            .current_dir(&runtime.launch_dir)
            .envs(env)
            .env("JKXT_BACKEND_INSTANCE", "isolated-test-instance")
            .args(["-B", "-c", r#"
import sqlite3, time
from fastapi.testclient import TestClient
from backend.main import app
with TestClient(app) as client:
    assert client.get('/health').json() == {'status': 'ok'}
    assert client.get(
        'http://127.0.0.1:18776/health', headers={'X-JKXT-Health-Check': '1'}
    ).json() == {'status': 'ok', 'instance': 'isolated-test-instance'}
    path = app.state.config.base_dir / 'records/test.db'
    assert path.is_file()
    with sqlite3.connect(path) as db:
        for _ in range(100):
            if db.execute("SELECT 1 FROM metric_samples WHERE module_id='path_test' LIMIT 1").fetchone():
                break
            time.sleep(.05)
        else:
            raise AssertionError("no isolated history written")
"#])
            .status().unwrap();
        assert!(status.success());
        return;
    }
    let temp = Path::new(env!("CARGO_MANIFEST_DIR")).join("target");
    let scratch = temp.join(format!("jkxt-path-test-{}", Uuid::new_v4()));
    fs::create_dir(&scratch).unwrap();
    let mut child = Command::new(std::env::current_exe().unwrap());
    for name in [
        "MONITOR_CONFIG_DIR",
        "MONITOR_SECRETS_PATH",
        "MONITOR_DPAPI_PATH",
        "MONITOR_KEYRING_SERVICE",
        "MONITOR_PLUGINS_DIR",
        "MONITOR_EXAMPLE_CONFIG_DIR",
    ] {
        child.env_remove(name);
    }
    let status = child
        .env("MONITOR_BASE_DIR", &scratch)
        .env("JKXT_PATH_TEST_CHILD", &scratch)
        .args([
            "--exact",
            "runtime_tests::separate_source_and_runtime_root",
            "--nocapture",
        ])
        .status()
        .unwrap();
    assert_eq!(
        scratch.canonicalize().unwrap().parent(),
        Some(temp.canonicalize().unwrap().as_path())
    );
    fs::remove_dir_all(scratch).unwrap();
    assert!(status.success());
}

#[test]
fn desktop_backend_only_uses_numeric_loopback() {
    for host in [" localhost ", "LOCALHOST", "127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"] {
        assert!(is_loopback_host(host), "{host}");
    }
    for host in ["", "0.0.0.0", "::", "192.0.2.1", "host.example.invalid", "::1%adapter"] {
        assert!(!is_loopback_host(host), "{host}");
    }
    assert_eq!(backend_addr(12345).to_string(), "127.0.0.1:12345");
}

#[test]
fn backend_health_request_uses_its_own_header_at_a_dynamic_loopback_port() {
    let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
    let port = listener.local_addr().unwrap().port();
    let server = std::thread::spawn(move || {
        let (mut socket, _) = listener.accept().unwrap();
        socket.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
        let mut request = String::new();
        {
            let mut reader = BufReader::new(&mut socket);
            while !request.ends_with("\r\n\r\n") {
                if reader.read_line(&mut request).unwrap() == 0 {
                    break;
                }
            }
        }
        assert!(request.starts_with("GET /health HTTP/1.1\r\n"));
        assert!(request.contains(&format!("\r\nHost: 127.0.0.1:{port}\r\n")));
        assert!(request.contains("\r\nX-JKXT-Health-Check: 1\r\n"));
        assert!(!request.contains("X-Local-Token"));
        assert!(!request.contains("Origin:"));
        assert!(!request.contains("Sec-Fetch-"));
        socket
            .write_all(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n")
            .unwrap();
    });

    let response = http_request_local(
        port,
        "GET",
        "/health",
        LocalRequestAuth::HealthCheck,
        None,
        3000,
    );
    server.join().unwrap();
    assert_eq!(response, Some((200, String::new())));
}

#[test]
fn bundled_csp_limits_script_and_connect_sources() {
    let config: serde_json::Value =
        serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
    let csp = config["app"]["security"]["csp"].as_str().unwrap();
    let directives = csp
        .split(';')
        .filter_map(|directive| {
            let mut parts = directive.split_whitespace();
            Some((parts.next()?, parts.collect::<Vec<_>>()))
        })
        .collect::<BTreeMap<_, _>>();

    assert_eq!(directives["default-src"], ["'self'"]);
    assert_eq!(directives["script-src"], ["'self'"]);
    assert_eq!(directives["object-src"], ["'none'"]);
    assert_eq!(directives["frame-ancestors"], ["'none'"]);
    let allowed = std::collections::BTreeSet::from([
        "'self'",
        "ipc:",
        "http://ipc.localhost",
        "http://127.0.0.1:*",
        "http://localhost:*",
        "ws://127.0.0.1:*",
        "ws://localhost:*",
    ]);
    assert_eq!(
        directives["connect-src"]
            .iter()
            .copied()
            .collect::<std::collections::BTreeSet<_>>(),
        allowed
    );
}
