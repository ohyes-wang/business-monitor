from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

import pytest

from backend.core.alert_router import AlertRouter
from backend.core.config import WebhookConfig, load_app_config
from backend.core.notifier import WebhookNotifier
from backend.core.schema import (
    AlertLevel,
    ModuleCategory,
    ModuleDetail,
    ModuleSnapshot,
    ModuleStatus,
    ModuleSummary,
)
from backend.core.storage import AsyncStorage


def _make_snapshot(
    module_id: str,
    status: ModuleStatus,
    fingerprint: Optional[str] = None,
    msg: Optional[str] = None,
) -> ModuleSnapshot:
    level = (
        AlertLevel.OK
        if status == ModuleStatus.OK
        else (AlertLevel.WARN if status == ModuleStatus.WARN else AlertLevel.ERROR)
    )
    return ModuleSnapshot(
        module_id=module_id,
        category=ModuleCategory.WEBSITE,
        name="测试网站",
        status=status,
        updated_at=int(time.time()),
        poll_interval_sec=30,
        summary=ModuleSummary(
            badge_label="HTTP",
            badge_value="200" if status == ModuleStatus.OK else "502",
            sub_text="10ms",
            alert_level=level,
            alert_msg=msg,
            alert_fingerprint=fingerprint,
        ),
        detail=ModuleDetail(),
        actions=[],
    )


def test_old_app_yaml_without_alerting_loads_safely(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    # 模拟 Phase 1 生成的旧版 app.yaml（不含 alerting 字段）
    (cfg_dir / "app.yaml").write_text(
        'server:\n  host: "127.0.0.1"\n  port: 19999\n',
        encoding="utf-8",
    )
    (cfg_dir / "modules.yaml").write_text("modules: []\n", encoding="utf-8")

    cfg = load_app_config(config_dir=cfg_dir, base_dir=tmp_path)
    assert cfg.port == 19999
    assert cfg.alerting.cooldown_sec == 900
    assert cfg.alerting.desktop_notify is True
    assert cfg.alerting.webhooks == []


@pytest.mark.asyncio
async def test_alert_cooldown_and_single_recovery_and_escalation(tmp_path: Path) -> None:
    storage = AsyncStorage(tmp_path / "alerts.db")
    await storage.init()

    sent_webhooks: list[tuple[str, str]] = []

    class _FakeNotifier(WebhookNotifier):
        def __init__(self) -> None:
            super().__init__([])

        async def send_alert(self, event, module_name: str) -> int:
            sent_webhooks.append((event.level.value, event.fingerprint))
            return 1

    router = AlertRouter(storage=storage, notifier=_FakeNotifier(), cooldown_sec=900, desktop_notify=True)
    try:
        base_ts = 1764140000

        # 1. 首次启动即为 ok，不得触发任何恢复通知
        ev0, dn0 = await router.evaluate(_make_snapshot("site_a", ModuleStatus.OK), now_ts=base_ts)
        assert ev0 is None and dn0 is None
        assert sent_webhooks == []

        # 2. 同一故障连续触发 5 次轮询（冷却期内），仅产生 1 次外部告警通知
        desktop_count = 0
        for i in range(5):
            ev, dn = await router.evaluate(
                _make_snapshot("site_a", ModuleStatus.ERROR, "http_timeout", f"超时 #{i}"),
                now_ts=base_ts + i * 30,
            )
            if dn is not None:
                desktop_count += 1
        assert desktop_count == 1
        assert sent_webhooks == [("error", "http_timeout")]

        # 3. 恢复为 ok，仅产生 1 次恢复通知；再次 ok 不再重复发
        ev_rec, dn_rec = await router.evaluate(
            _make_snapshot("site_a", ModuleStatus.OK), now_ts=base_ts + 200
        )
        assert ev_rec is not None and ev_rec.fingerprint == "recovered"
        assert dn_rec is not None and dn_rec.level == AlertLevel.OK
        ev_rec2, dn_rec2 = await router.evaluate(
            _make_snapshot("site_a", ModuleStatus.OK), now_ts=base_ts + 230
        )
        assert ev_rec2 is None and dn_rec2 is None
        assert sent_webhooks == [("error", "http_timeout"), ("ok", "recovered")]

        # 4. warn 升级为 error 时，必须立即突破 warn 冷却通知，不得被吞掉
        _, dn_warn = await router.evaluate(
            _make_snapshot("site_b", ModuleStatus.WARN, "ssl_warn", "证书剩 10 天"),
            now_ts=base_ts + 300,
        )
        _, dn_err = await router.evaluate(
            _make_snapshot("site_b", ModuleStatus.ERROR, "ssl_error", "证书剩 2 天"),
            now_ts=base_ts + 320,
        )
        assert dn_warn is not None and dn_warn.level == AlertLevel.WARN
        assert dn_err is not None and dn_err.level == AlertLevel.ERROR
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_mute_suppresses_alerts_and_recovery(tmp_path: Path) -> None:
    storage = AsyncStorage(tmp_path / "mute.db")
    await storage.init()

    pushed: list[str] = []

    class _FakeNotifier(WebhookNotifier):
        def __init__(self) -> None:
            super().__init__([])

        async def send_alert(self, event, module_name: str) -> int:
            pushed.append(event.fingerprint)
            return 1

    router = AlertRouter(storage=storage, notifier=_FakeNotifier(), cooldown_sec=900, desktop_notify=True)
    try:
        now = 1764140000
        # 单模块静音期内发生告警：不发外部通知，也不在恢复时发多余恢复通知
        ev, dn = await router.evaluate(
            _make_snapshot("site_m", ModuleStatus.ERROR, "status_mismatch", "502"),
            module_muted_until=now + 3600,
            now_ts=now,
        )
        assert ev is not None  # 流水仍入库
        assert dn is None
        assert pushed == []

        ev_ok, dn_ok = await router.evaluate(
            _make_snapshot("site_m", ModuleStatus.OK),
            module_muted_until=now + 3600,
            now_ts=now + 60,
        )
        assert ev_ok is None and dn_ok is None
        assert pushed == []
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_real_webhook_post_templates(tmp_path: Path) -> None:
    received: list[tuple[str, dict[str, Any]]] = []

    class _WebhookHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            received.append((self.path, json.loads(raw)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    server = ThreadingHTTPServer(("127.0.0.1", 0), _WebhookHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    storage = AsyncStorage(tmp_path / "wh.db")
    await storage.init()
    try:
        webhooks = [
            WebhookConfig(name="g", enabled=True, url=f"http://127.0.0.1:{port}/generic", template="generic"),
            WebhookConfig(name="w", enabled=True, url=f"http://127.0.0.1:{port}/wecom", template="wecom"),
            WebhookConfig(name="d", enabled=True, url=f"http://127.0.0.1:{port}/dingtalk", template="dingtalk"),
            WebhookConfig(name="f", enabled=True, url=f"http://127.0.0.1:{port}/feishu", template="feishu"),
        ]
        notifier = WebhookNotifier(webhooks)
        router = AlertRouter(storage=storage, notifier=notifier, cooldown_sec=900, desktop_notify=True)
        await router.evaluate(_make_snapshot("site_wh", ModuleStatus.ERROR, "status_mismatch", "HTTP 502"))

        assert len(received) == 4
        by_path = {p: body for p, body in received}
        assert by_path["/generic"]["fingerprint"] == "status_mismatch"
        assert by_path["/wecom"]["msgtype"] == "markdown"
        assert by_path["/dingtalk"]["msgtype"] == "markdown"
        assert by_path["/feishu"]["msg_type"] == "text"
    finally:
        await storage.close()
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_webhook_notifier_disables_env_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from backend.core.schema import AlertEvent

    seen_trust_env: list[bool | None] = []

    class _DummyResp:
        def raise_for_status(self) -> None:
            return None

    class _DummyClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen_trust_env.append(kwargs.get("trust_env"))

        async def __aenter__(self) -> "_DummyClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, json: Any = None) -> _DummyResp:
            return _DummyResp()

    monkeypatch.setattr(httpx, "AsyncClient", _DummyClient)
    notifier = WebhookNotifier([
        WebhookConfig(name="test", enabled=True, url="https://hooks.example.invalid/notify", template="generic"),
    ])
    event = AlertEvent(
        module_id="site_a",
        category=ModuleCategory.WEBSITE,
        level=AlertLevel.ERROR,
        fingerprint="http_timeout",
        message="timeout",
        created_at=int(time.time()),
    )
    sent = await notifier.send_alert(event, "测试网站")
    assert sent == 1
    assert seen_trust_env == [False]

