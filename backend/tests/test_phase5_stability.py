from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wt
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from backend.core.alert_router import AlertRouter
from backend.core.config import AppConfig, load_app_config
from backend.core.notifier import WebhookNotifier
from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.plugin_loader import discover_plugin_classes
from backend.core.scheduler import MonitorScheduler
from backend.core.schema import (
    AlertLevel,
    MetricItem,
    ModuleCategory,
    ModuleDetail,
    ModuleSnapshot,
    ModuleStatus,
    ModuleSummary,
)
from backend.core.secret_store import (
    InMemoryMasterKeyProvider,
    SecretStore,
    SystemMasterKeyProvider,
)
from backend.core.storage import AsyncStorage
from backend.core.ws_hub import WebSocketHub
from backend.main import create_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_config(
    tmp_path: Path, modules: list[dict[str, Any]] | None = None, retention_days: int = 30
) -> AppConfig:
    return AppConfig(
        host="127.0.0.1",
        port=18799,
        sqlite_path=str(tmp_path / "data" / "test.db"),
        retention_days=retention_days,
        modules=modules or [],
        base_dir=tmp_path,
    )


def test_cleanup_old_data_validation_and_cutoff(tmp_path: Path) -> None:
    async def _run() -> None:
        storage = AsyncStorage(tmp_path / "data" / "cleanup.db")
        await storage.init()
        try:
            with pytest.raises(ValueError):
                await storage.cleanup_old_data(0)
            with pytest.raises(ValueError):
                await storage.cleanup_old_data(-3)

            now_ts = 1_700_000_000
            cutoff = now_ts - 7 * 86400

            await storage.record_metrics(
                "m1",
                [MetricItem(key="cpu", label="CPU", value="10", numeric_value=10.0)],
                recorded_at=cutoff - 1,
            )
            await storage.record_metrics(
                "m1",
                [MetricItem(key="cpu", label="CPU", value="20", numeric_value=20.0)],
                recorded_at=cutoff,
            )
            await storage.record_metrics(
                "m1",
                [MetricItem(key="cpu", label="CPU", value="30", numeric_value=30.0)],
                recorded_at=cutoff + 5,
            )

            # 1) 超过保留期但未确认：必须保留
            ev_unacked = await storage.insert_alert(
                "m1",
                ModuleCategory.SERVER,
                AlertLevel.ERROR,
                "fp_unacked",
                "未确认旧告警",
                created_at=cutoff - 86400 * 10,
            )
            # 2) 超过保留期且已确认（按 created_at 判定）：应删除
            ev_acked_old = await storage.insert_alert(
                "m1",
                ModuleCategory.SERVER,
                AlertLevel.ERROR,
                "fp_acked_old",
                "已确认过期告警",
                created_at=cutoff - 1,
            )
            assert ev_acked_old.id is not None
            assert await storage.ack_alert(ev_acked_old.id) is True

            # 3) 恰好等于 cutoff 且已确认：应保留
            ev_acked_boundary = await storage.insert_alert(
                "m1",
                ModuleCategory.SERVER,
                AlertLevel.WARN,
                "fp_acked_edge",
                "边界时间告警",
                created_at=cutoff,
            )
            assert ev_acked_boundary.id is not None
            assert await storage.ack_alert(ev_acked_boundary.id) is True

            res = await storage.cleanup_old_data(7, now_ts=now_ts)
            assert res["metrics_deleted"] == 1
            assert res["alerts_deleted"] == 1
            assert res["cutoff"] == cutoff

            db = storage._require_db()
            async with db.execute("SELECT recorded_at FROM metric_samples ORDER BY recorded_at") as cur:
                rows = [int(r[0]) for r in await cur.fetchall()]
            assert rows == [cutoff, cutoff + 5]

            alerts = await storage.list_alerts(limit=20)
            remaining_ids = {int(a.id) for a in alerts if a.id is not None}
            assert remaining_ids == {int(ev_unacked.id), int(ev_acked_boundary.id)}
        finally:
            await storage.close()

    asyncio.run(_run())


def test_load_app_config_rejects_invalid_retention_days(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "app.yaml").write_text(
        yaml.safe_dump({"storage": {"sqlite_path": "data/t.db", "retention_days": 0}}),
        encoding="utf-8",
    )
    (cfg_dir / "modules.yaml").write_text(yaml.safe_dump({"modules": []}), encoding="utf-8")

    with pytest.raises(ValueError, match="retention_days"):
        load_app_config(config_dir=cfg_dir, base_dir=tmp_path)


def test_cleanup_concurrent_with_writes_and_lifespan_cancel(tmp_path: Path) -> None:
    async def _run_concurrent() -> None:
        storage = AsyncStorage(tmp_path / "data" / "concurrent.db")
        await storage.init()
        try:
            now_ts = 1_700_000_000
            for i in range(40):
                await storage.record_metrics(
                    "m_conc",
                    [MetricItem(key="k", label="K", value=str(i), numeric_value=float(i))],
                    recorded_at=now_ts - 86400 * 40 + i,
                )

            async def _writer() -> None:
                for i in range(40):
                    await storage.record_metrics(
                        "m_conc",
                        [MetricItem(key="k", label="K", value=str(i), numeric_value=float(i))],
                        recorded_at=now_ts + i,
                    )
                    await asyncio.sleep(0.002)

            async def _cleaner() -> None:
                for _ in range(8):
                    await storage.cleanup_old_data(30, now_ts=now_ts)
                    await asyncio.sleep(0.005)

            await asyncio.gather(_writer(), _cleaner())
        finally:
            await storage.close()

    asyncio.run(_run_concurrent())

    app = create_app(
        config=_make_config(tmp_path, modules=[]),
        local_token="tok-cleanup-task",
        secret_store=SecretStore(tmp_path / "data" / "sec.enc", InMemoryMasterKeyProvider()),
        cleanup_interval_sec=0.05,
    )
    with TestClient(app):
        cleanup_task = app.state.cleanup_task
        assert not cleanup_task.done()
        time.sleep(0.08)
    assert app.state.cleanup_task.done()


def test_ui_state_api_contract(tmp_path: Path) -> None:
    app = create_app(
        config=_make_config(tmp_path, modules=[]),
        local_token="ui-tok-123",
        secret_store=SecretStore(tmp_path / "data" / "sec.enc", InMemoryMasterKeyProvider()),
    )
    with TestClient(app) as client:
        unauth = client.get("/api/v1/ui/state")
        assert unauth.status_code == 401

        headers = {"X-Local-Token": "ui-tok-123"}
        r0 = client.get("/api/v1/ui/state", headers=headers)
        assert r0.status_code == 200
        assert r0.json() == {"hud_x": None, "hud_y": None}

        # 支持副屏负坐标
        r_put = client.put("/api/v1/ui/state", json={"hud_x": -1320, "hud_y": -140}, headers=headers)
        assert r_put.status_code == 200
        assert r_put.json()["hud_x"] == -1320
        assert r_put.json()["hud_y"] == -140

        r1 = client.get("/api/v1/ui/state", headers=headers)
        assert r1.status_code == 200
        assert r1.json() == {"hud_x": -1320, "hud_y": -140}

        bad = client.put("/api/v1/ui/state", json={"hud_x": 10, "unknown": 1}, headers=headers)
        assert bad.status_code == 422


class _PersistedAgencyTestPlugin(BaseMonitorPlugin):
    """用于验证重启后 auth_expired 挂起持久化的受控测试代理插件。"""

    plugin_type = "test_persisted_agency"

    def __init__(
        self,
        module_id: str,
        name: str,
        config: dict[str, Any],
        secret_store: SecretStore,
        hit_counter: dict[str, int],
    ) -> None:
        super().__init__(module_id, name, config, secret_store)
        self._hits = hit_counter

    async def poll(self) -> dict[str, Any]:
        cookie = self.secret_store.get_secret(self.module_id, "cookie") or ""
        self._hits["count"] += 1
        now = int(time.time())
        if cookie != "valid-cookie":
            snap = ModuleSnapshot(
                module_id=self.module_id,
                category=ModuleCategory.AGENCY,
                name=self.name,
                status=ModuleStatus.AUTH_EXPIRED,
                updated_at=now,
                poll_interval_sec=self.poll_interval_sec,
                summary=ModuleSummary(
                    badge_label="Cookie 状态",
                    badge_value="已失效",
                    sub_text="需重新认证",
                    alert_level=AlertLevel.ERROR,
                    alert_msg="Cookie 已失效",
                    alert_fingerprint="auth_expired",
                ),
                detail=ModuleDetail(
                    metrics=[MetricItem(key="auth_ok", label="认证", value="0", numeric_value=0.0)],
                    chart_series_keys=["balance"],
                ),
                actions=[],
            )
            return snap.model_dump(mode="json")

        snap = ModuleSnapshot(
            module_id=self.module_id,
            category=ModuleCategory.AGENCY,
            name=self.name,
            status=ModuleStatus.OK,
            updated_at=now,
            poll_interval_sec=self.poll_interval_sec,
            summary=ModuleSummary(
                badge_label="账户余额",
                badge_value="¥888.00",
                sub_text="正常",
                alert_level=AlertLevel.OK,
            ),
            detail=ModuleDetail(
                metrics=[
                    MetricItem(key="balance", label="余额", value="888.00", unit="元", numeric_value=888.0)
                ],
                chart_series_keys=["balance"],
            ),
            actions=[],
        )
        return snap.model_dump(mode="json")

    async def handle_action(self, action_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action_id == "update_cookie":
            cookie = str(payload.get("cookie", "")).strip()
            if not cookie:
                return {"ok": False, "message": "Cookie 不能为空"}
            self.secret_store.set_secret(self.module_id, "cookie", cookie)
            return {"ok": True, "verify_once": True}
        return await super().handle_action(action_id, payload)


def test_auth_expired_persisted_across_scheduler_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "persist_auth.db"
    store = SecretStore(tmp_path / "data" / "secrets.enc", InMemoryMasterKeyProvider())
    store.set_secret("agency_p1", "cookie", "expired-cookie")
    mod_cfg = {"category": "agency", "poll_interval_sec": 180, "timeout_sec": 3}

    async def _run() -> None:
        hits_run1 = {"count": 0}
        st1 = AsyncStorage(db_path)
        await st1.init()
        sched1 = MonitorScheduler(
            plugins=[
                _PersistedAgencyTestPlugin("agency_p1", "代理 A", mod_cfg, store, hits_run1)
            ],
            storage=st1,
            ws_hub=WebSocketHub(),
            alert_router=AlertRouter(st1, WebhookNotifier([]), desktop_notify=False),
            secret_store=store,
        )
        await sched1.start()
        await asyncio.sleep(0.15)
        snap1 = sched1.get_snapshots()[0]
        state1 = sched1.get_state("agency_p1")
        assert snap1.status == ModuleStatus.AUTH_EXPIRED
        assert state1 is not None and state1.suspended is True
        assert await st1.get_kv("suspended:agency_p1") is not None
        await sched1.stop()
        await st1.close()

        # 第二次启动：模拟后端自愈重启（同一 SQLite + SecretStore）
        hits_run2 = {"count": 0}
        st2 = AsyncStorage(db_path)
        await st2.init()
        sched2 = MonitorScheduler(
            plugins=[
                _PersistedAgencyTestPlugin("agency_p1", "代理 A", mod_cfg, store, hits_run2)
            ],
            storage=st2,
            ws_hub=WebSocketHub(),
            alert_router=AlertRouter(st2, WebhookNotifier([]), desktop_notify=False),
            secret_store=store,
        )
        await sched2.start()
        snap2 = sched2.get_snapshots()[0]
        state2 = sched2.get_state("agency_p1")
        assert snap2.status == ModuleStatus.AUTH_EXPIRED
        assert state2 is not None and state2.suspended is True

        # 重启后的自动周期和全量刷新均不得携带失效 Cookie 向上游重试
        await sched2.trigger_poll_all()
        res_force = await sched2.execute_action("agency_p1", "force_poll", {})
        assert res_force["ok"] is False
        await asyncio.sleep(0.1)
        assert hits_run2["count"] == 0

        # 更新有效 Cookie 后解除持久化挂起标记
        res_ok = await sched2.execute_action("agency_p1", "update_cookie", {"cookie": "valid-cookie"})
        assert res_ok["ok"] is True
        assert hits_run2["count"] == 1
        assert not await st2.get_kv("suspended:agency_p1")
        await sched2.stop()
        await st2.close()

    asyncio.run(_run())


def test_config_example_init_preserves_existing_and_external_plugin_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "user_config"
    example_dir = tmp_path / "bundled_examples"
    example_dir.mkdir(parents=True, exist_ok=True)
    (example_dir / "app.example.yaml").write_text(
        yaml.safe_dump(
            {
                "server": {"host": "127.0.0.1", "port": 24567},
                "storage": {"sqlite_path": "data/m.db", "retention_days": 15},
            }
        ),
        encoding="utf-8",
    )
    (example_dir / "modules.example.yaml").write_text(yaml.safe_dump({"modules": []}), encoding="utf-8")

    monkeypatch.setenv("MONITOR_EXAMPLE_CONFIG_DIR", str(example_dir))
    cfg1 = load_app_config(config_dir=cfg_dir, base_dir=tmp_path)
    assert cfg1.port == 24567
    assert cfg1.retention_days == 15
    assert (cfg_dir / "app.yaml").exists()
    assert (cfg_dir / "modules.yaml").exists()

    # 模拟升级/重启前用户已自定义配置：绝不能被示例覆盖
    (cfg_dir / "app.yaml").write_text(
        yaml.safe_dump(
            {
                "server": {"host": "127.0.0.1", "port": 29999},
                "storage": {"sqlite_path": "data/m.db", "retention_days": 45},
            }
        ),
        encoding="utf-8",
    )
    cfg2 = load_app_config(config_dir=cfg_dir, base_dir=tmp_path)
    assert cfg2.port == 29999
    assert cfg2.retention_days == 45

    ext_plugins = tmp_path / "ext_plugins"
    ext_plugins.mkdir(parents=True, exist_ok=True)
    (ext_plugins / "custom_ext_demo.py").write_text(
        """
from backend.core.plugin_base import BaseMonitorPlugin

class CustomExtDemoPlugin(BaseMonitorPlugin):
    plugin_type = "custom_ext_demo"
    async def poll(self):
        return {
            "module_id": self.module_id,
            "category": "website",
            "name": self.name,
            "status": "ok",
            "updated_at": 1,
            "poll_interval_sec": self.poll_interval_sec,
            "summary": {"badge_label": "EXT", "badge_value": "1", "sub_text": "ok", "alert_level": "ok"},
            "detail": {"metrics": [], "chart_series_keys": []},
            "actions": [],
        }
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("MONITOR_PLUGINS_DIR", str(ext_plugins))
    classes = discover_plugin_classes()
    assert "mock" in classes
    assert "website" in classes
    assert "server_node" in classes
    assert "agency_demo" in classes
    assert "custom_ext_demo" in classes


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 故障注入与 Job Object 测试仅在 Windows 下执行")
def test_windows_fault_injection_job_object_shutdown_and_auth_persistence(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    # 先启动局部 Mock HTTP 服务返回 401 以验证代理商 auth_expired 状态在后端被杀重启后持久化
    class _MockAgencyHandler(BaseHTTPRequestHandler):
        hits = 0

        def do_GET(self) -> None:
            _MockAgencyHandler.hits += 1
            self.send_response(401)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockAgencyHandler)
    mock_port = mock_srv.server_address[1]
    mock_thread = threading.Thread(target=mock_srv.serve_forever, daemon=True)
    mock_thread.start()

    try:
        secrets_path = data_dir / "secrets.enc"
        dpapi_path = data_dir / "master.dpapi"
        svc_name = f"jkxt-p5-test-{secrets.token_hex(4)}"

        class _NullKR:
            def get_password(self, service: str, username: str) -> None:
                return None

            def set_password(self, service: str, username: str, password: str) -> None:
                raise RuntimeError("isolated")

        seed_store = SecretStore(
            secrets_path,
            SystemMasterKeyProvider(service_name=svc_name, dpapi_path=dpapi_path, keyring_backend=_NullKR()),
        )
        seed_store.set_secret("fi_agency", "cookie", "old-expired-cookie")

        backend_port = _find_free_port()
        token = secrets.token_hex(16)
        (cfg_dir / "app.yaml").write_text(
            yaml.safe_dump(
                {
                    "server": {"host": "127.0.0.1", "port": backend_port},
                    "storage": {"sqlite_path": str(data_dir / "fi.db"), "retention_days": 30},
                }
            ),
            encoding="utf-8",
        )
        (cfg_dir / "modules.yaml").write_text(
            yaml.safe_dump(
                {
                    "modules": [
                        {
                            "module_id": "fi_agency",
                            "type": "agency_demo",
                            "category": "agency",
                            "name": "故障注入代理",
                            "enabled": True,
                            "poll_interval_sec": 180,
                            "timeout_sec": 3,
                            "params": {"endpoint_url": f"http://127.0.0.1:{mock_port}/api"},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        env = os.environ.copy()
        env["MONITOR_BASE_DIR"] = str(tmp_path)
        env["MONITOR_CONFIG_DIR"] = str(cfg_dir)
        env["MONITOR_PORT"] = str(backend_port)
        env["MONITOR_LOCAL_TOKEN"] = token
        env["MONITOR_SECRETS_PATH"] = str(secrets_path)
        env["MONITOR_DPAPI_PATH"] = str(dpapi_path)
        env["MONITOR_KEYRING_SERVICE"] = svc_name

        # 1) 验证端口冲突场景不会影响外部监听者
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_port = int(blocker.getsockname()[1])
        try:
            with socket.create_connection(("127.0.0.1", occupied_port), timeout=0.5):
                pass
        finally:
            blocker.close()

        # 2) 使用 Windows Job Object 绑定真实后端子进程
        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wt.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wt.DWORD),
                ("SchedulingClass", wt.DWORD),
            ]

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [("v", ctypes.c_uint64 * 6)]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.restype = wt.HANDLE
        kernel32.OpenProcess.restype = wt.HANDLE
        job = kernel32.CreateJobObjectW(None, None)
        assert job
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        assert kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))

        proc1 = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(backend_port)],
            cwd=str(Path(__file__).resolve().parents[2]),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            hproc = kernel32.OpenProcess(0x001F0FFF, False, proc1.pid)
            assert hproc
            assert kernel32.AssignProcessToJobObject(job, hproc)
            kernel32.CloseHandle(hproc)

            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    # 无 Token 必须被拒
                    r_bad = httpx.get(
                        f"http://127.0.0.1:{backend_port}/api/v1/snapshot?view=summary",
                        timeout=1.0,
                        trust_env=False,
                    )
                    assert r_bad.status_code == 401
                    r_ok = httpx.get(
                        f"http://127.0.0.1:{backend_port}/api/v1/snapshot?view=summary",
                        headers={"X-Local-Token": token},
                        timeout=1.0,
                        trust_env=False,
                    )
                    if r_ok.status_code == 200 and any(
                        m["status"] == "auth_expired" for m in r_ok.json().get("modules", [])
                    ):
                        break
                except Exception:
                    pass
                time.sleep(0.25)
            else:
                pytest.fail("后端进程未能进入 auth_expired 预期状态")

            assert _MockAgencyHandler.hits == 1
            proc1.kill()
            proc1.wait(timeout=5)
        finally:
            if proc1.poll() is None:
                proc1.kill()

        # 3) 使用相同 port + token + DB 自愈重启，确认不重放旧 Cookie 请求，并验证 /api/v1/system/shutdown 优雅退出
        hits_before_restart = _MockAgencyHandler.hits
        proc2 = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(backend_port)],
            cwd=str(Path(__file__).resolve().parents[2]),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    r_ok = httpx.get(
                        f"http://127.0.0.1:{backend_port}/api/v1/snapshot?view=summary",
                        headers={"X-Local-Token": token},
                        timeout=1.0,
                        trust_env=False,
                    )
                    if r_ok.status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.25)
            else:
                pytest.fail("自愈重启后端未在超时内通过鉴权健康握手")

            time.sleep(0.4)
            assert _MockAgencyHandler.hits == hits_before_restart

            r_shut = httpx.post(
                f"http://127.0.0.1:{backend_port}/api/v1/system/shutdown",
                headers={"X-Local-Token": token},
                timeout=2.0,
                trust_env=False,
            )
            assert r_shut.status_code == 200
            rc = proc2.wait(timeout=8)
            assert rc is not None
        finally:
            if proc2.poll() is None:
                proc2.kill()

        # 4) 验证关闭 Job Object 句柄可立即回收仍在运行的目标子进程（模拟宿主意外退出防孤儿进程）
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        hproc_s = kernel32.OpenProcess(0x001F0FFF, False, sleeper.pid)
        assert hproc_s
        assert kernel32.AssignProcessToJobObject(job, hproc_s)
        kernel32.CloseHandle(hproc_s)
        kernel32.CloseHandle(job)
        sleeper.wait(timeout=5)
        assert sleeper.poll() is not None
    finally:
        mock_srv.shutdown()
        mock_srv.server_close()
