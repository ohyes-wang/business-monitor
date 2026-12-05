use super::*;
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
            .args(["-B", "-c", r#"
import sqlite3, time
from fastapi.testclient import TestClient
from backend.main import app
with TestClient(app) as client:
    assert client.get('/health').json()['status'] == 'ok'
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
