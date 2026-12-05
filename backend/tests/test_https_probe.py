from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from backend.core.config import AppConfig
from backend.core.schema import AlertLevel, IncidentObservation, MetricItem, ModuleCategory, ModuleSnapshot
from backend.core.secret_store import InMemoryMasterKeyProvider, SecretStore
from backend.core.site_coverage import website_link_conflicts
from backend.core.storage import AsyncStorage
from backend.main import create_app
from backend.plugins import https_probe, server_node
from backend.plugins.server_ssh_probe import SshProbeError
from backend.plugins.server_site_check import SiteCheckResult
from scripts.migrate_site_checks import main


@pytest.mark.asyncio
async def test_independent_https_reports_real_zero_and_missing_latency(monkeypatch):
    called = []

    async def check(site, url, timeout):
        called.append((site, url, timeout))
        if len(called) == 1:
            return SiteCheckResult(site, url, 204, 0.0)
        return SiteCheckResult(site, url, failure="HTTP 请求超时")

    monkeypatch.setattr(https_probe, "check_site", check)
    url = "https://www.local.invalid/health?secret=fixture"
    probe = https_probe.HttpsProbePlugin("new", "Demo", {
        "timeout_sec": 6, "params": {"url": url, "timeout_sec": 5, "legacy_site_id": "alpha"},
    }, None)
    first = ModuleSnapshot.model_validate(await probe.poll())
    assert first.status == "ok"
    assert first.detail.site_check.url == "https://www.local.invalid/health"
    assert first.detail.site_check.latency_key == "response_ms"
    assert first.detail.metrics[-1].numeric_value == 0.0
    second = ModuleSnapshot.model_validate(await probe.poll())
    assert second.status == "warn"
    assert second.summary.alert_fingerprint == "site_alpha_failed"
    assert second.detail.metrics[-1].numeric_value is None
    assert called == [("alpha", url, 5), ("alpha", url, 5)]


def test_migrating_probe_link_conflict_uses_legacy_identity():
    old = {"module_id": "node", "type": "server_node", "params": {"site_checks": [{"id": "ALPHA"}]}}
    new = {"module_id": "check", "type": "https_probe", "parent_server_id": "node", "params": {"legacy_site_id": "alpha"}}
    independent = {"module_id": "free", "type": "https_probe", "parent_server_id": "node", "params": {"url": "https://site.local.invalid"}}
    assert website_link_conflicts([old, new, independent]) == {"check"}
    assert website_link_conflicts([old | {"enabled": False}, new, independent]) == set()
    assert website_link_conflicts([new, new | {"module_id": "duplicate"}]) == {"check", "duplicate"}


@pytest.mark.asyncio
async def test_targeted_migration_and_rollback_preserve_history_and_incident_state(tmp_path, capsys):
    config = tmp_path / "modules.yaml"
    database = tmp_path / "monitor.db"
    original = """# Keep this comment.
modules:
  - module_id: demo_node
    type: server_node
    poll_interval_sec: 60
    params:
      site_checks:
        - id: alpha
          url: https://local.invalid/health?fixture=dontprint
        - id: beta
          url: https://other.invalid/health
  # Leave the other module in place.
  - module_id: other
    type: server_node
    params:
      site_checks:
        - id: main
          url: https://unrelated.invalid/
""".encode()
    config.write_bytes(original)
    storage = AsyncStorage(database)
    await storage.init()
    child = "demo_node__https_alpha"
    legacy_incident = IncidentObservation(fingerprint="site_alpha_failed", level=AlertLevel.WARN,
                                          message="CS 检查失败", metric_keys=["site_alpha_latency_ms"])
    try:
        await storage.record_metrics("demo_node", [MetricItem(key="site_alpha_latency_ms", label="ALPHA", value="0", numeric_value=0),
            MetricItem(key="cpu", label="CPU", value="8", numeric_value=8)], 100)
        await storage.sync_incidents("demo_node", ModuleCategory.SERVER, [legacy_incident], 101)
        (incident,) = await storage.sync_incidents("demo_node", ModuleCategory.SERVER, [legacy_incident], 102)
        await storage.dismiss_incidents("demo_node", {legacy_incident.fingerprint}, 103)
        await storage.insert_alert("demo_node", ModuleCategory.SERVER, AlertLevel.WARN, legacy_incident.fingerprint,
                                   "CS 检查失败", 101)
    finally:
        await storage.close()

    args = ["--config", str(config), "--db", str(database)]
    targeted = [*args, "--parent", "demo_node"]
    db_before = database.read_bytes()
    assert main(targeted) == 0
    assert config.read_bytes() == original and database.read_bytes() == db_before
    assert "dontprint" not in capsys.readouterr().out
    assert not list(tmp_path.glob("site-check-before-*"))
    with closing(sqlite3.connect(database)) as running:
        running.execute("SELECT * FROM app_kv").fetchall()
        assert main([*targeted, "--apply"]) == 1
    assert config.read_bytes() == original
    assert main([*targeted, "--apply"]) == 0
    (backup,) = tmp_path.glob("site-check-before-*")
    assert (backup / "modules.yaml").read_bytes() == original
    assert (backup / "monitor.db").exists()
    migrated = config.read_bytes()
    assert b"# Keep this comment." in migrated and b"# Leave the other module in place." in migrated
    modules = yaml.safe_load(migrated)["modules"]
    assert "site_checks" not in modules[0]["params"] and modules[1]["params"]["site_checks"][0]["id"] == "main"
    assert [item["module_id"] for item in modules[2:]] == [child, "demo_node__https_beta"]
    assert main([*targeted, "--apply"]) == 0
    assert list(tmp_path.glob("site-check-before-*")) == [backup]
    with closing(sqlite3.connect(database)) as db, db:
        assert db.execute("SELECT module_id, metric_key, numeric_value FROM metric_samples ORDER BY id").fetchall() == [
            (child, "response_ms", 0), ("demo_node", "cpu", 8),
        ]
        assert db.execute("SELECT id, module_id, occurrences, dismissed_at, resolved_at FROM incidents").fetchone() == (
            incident.id, child, 2, 103, None,
        )
        assert json.loads(db.execute("SELECT metric_keys FROM incident_metric_scopes").fetchone()[0]) == ["response_ms"]
        assert db.execute("SELECT module_id FROM alert_events").fetchone()[0] == "demo_node"
        db.execute("INSERT INTO metric_samples (module_id, metric_key, numeric_value, status, recorded_at) VALUES (?, 'response_ms', 12, 'ok', 110)", (child,))
        db.execute("UPDATE incidents SET occurrences = 3, resolved_at = 110 WHERE id = ?", (incident.id,))
    assert main([*args, "--rollback", str(backup)]) == 0
    assert main([*args, "--rollback", str(backup)]) == 0
    assert config.read_bytes() == original
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT numeric_value FROM metric_samples WHERE module_id = 'demo_node' AND metric_key = 'site_alpha_latency_ms' ORDER BY id").fetchall() == [(0,), (12,)]
        assert db.execute("SELECT id, module_id, occurrences, dismissed_at, resolved_at FROM incidents").fetchone() == (
            incident.id, "demo_node", 3, 103, 110,
        )


@pytest.mark.asyncio
async def test_mixed_layout_keeps_independent_collection_and_migrated_history(tmp_path, monkeypatch):
    parent = "demo_node"
    cs, jy = (f"{parent}__https_{site}" for site in ("alpha", "beta"))
    config = tmp_path / "modules.yaml"
    database = tmp_path / "monitor.db"
    modules = [
        {
            "module_id": key, "type": "server_node", "category": "server", "poll_interval_sec": 1,
            "params": {"probe": {"source": "ssh", "ssh_alias": key}, "site_checks": [
                {"id": site, "url": f"https://{site}.{key}.invalid/"} for site in sites
            ]},
        }
        for key, sites in [(parent, ("alpha", "beta")), ("web-a", ("main",)), ("web-b", ("main",)), ("web-c", ("main",))]
    ]
    config.write_text(yaml.safe_dump({"modules": modules}), encoding="utf-8")
    storage = AsyncStorage(database)
    await storage.init()
    before = int(time.time()) - 100
    try:
        await storage.record_metrics(parent, [
            MetricItem(key="site_alpha_latency_ms", label="历史延迟", value="1 ms", numeric_value=1),
        ], before)
        observation = IncidentObservation(fingerprint="site_beta_failed", level=AlertLevel.WARN,
                                          message="JY 超时", metric_keys=["site_beta_latency_ms"])
        (incident,) = await storage.sync_incidents(parent, ModuleCategory.SERVER, [observation], before)
        await storage.dismiss_incidents(parent, {observation.fingerprint}, before)
    finally:
        await storage.close()

    assert main(["--config", str(config), "--db", str(database), "--parent", parent, "--apply"]) == 0
    modules = yaml.safe_load(config.read_text(encoding="utf-8"))["modules"]
    next(item for item in modules if item["module_id"] == cs)["export_metric_keys"] = ["response_ms"]
    calls = []

    async def check(site, url, _timeout):
        calls.append((site, url))
        if site == "beta":
            return SiteCheckResult(site, url, failure="HTTP 请求超时")
        return SiteCheckResult(site, url, 204, 0)

    async def ssh(alias, _timeout):
        if alias == parent:
            raise SshProbeError("ssh_timeout", "SSH 连接超时")
        return {"cpu_percent": 8, "mem_percent": 17, "disk_percent": 22}

    monkeypatch.setattr(https_probe, "check_site", check)
    monkeypatch.setattr(server_node, "check_site", check)
    monkeypatch.setattr(server_node, "collect_ssh_resources", ssh)
    monkeypatch.setenv("MONITOR_READ_TOKEN", "fixture-read-token")
    store = SecretStore(tmp_path / "isolated-secrets.enc", InMemoryMasterKeyProvider())
    app = create_app(AppConfig(base_dir=tmp_path, sqlite_path=database.name, modules=modules),
                     local_token="fixture-control-token", secret_store=store)
    control = {"X-Local-Token": "fixture-control-token"}
    read = {"Authorization": "Bearer fixture-read-token"}
    with TestClient(app, client=("127.0.0.1", 40000)) as client:
        for _ in range(100):
            data = client.get("/api/v1/snapshot", headers=control).json()
            states = {item["module_id"]: item for item in data["modules"]}
            series = client.get(f"/api/v1/history/{cs}", params={"metric_key": "response_ms"}, headers=control).json()
            if {parent, cs, jy}.issubset(states) and len(series["points"]) >= 3:
                break
            time.sleep(0.03)
        assert len(series["points"]) >= 3
        assert states[parent]["status"] == "error"
        assert states[cs]["status"] == "ok" and states[cs]["parent_server_id"] == parent
        assert states[jy]["status"] == "warn" and states[jy]["summary"]["alert_dismissed"]
        stats = data["global_stats"]
        assert (stats["server_online"], stats["server_total"]) == (3, 4)
        assert (stats["website_ok"], stats["website_total"], stats["server_sites_ok"], stats["server_sites_total"]) == (1, 2, 3, 3)
        report = client.post("/api/v1/system/daily-report/preview", headers=control).json()["report"]
        assert (report["website_ok"], report["website_total"]) == (4, 5)
        old = client.get(f"/api/v1/history/{parent}", params={"metric_key": "site_alpha_latency_ms"}, headers=control).json()
        assert old["points"] == series["points"]
        assert series["points"][0]["numeric_value"] == 1 and series["points"][-1]["numeric_value"] == 0
        (exported,) = client.get("/api/v1/integrations/snapshot", headers=read).json()["modules"]
        assert (exported["module_id"], exported["parent_server_id"]) == (cs, parent)
        incidents = client.get("/api/v1/incidents", headers=control).json()["incidents"]
        (current,) = [item for item in incidents if item["fingerprint"] == "site_beta_failed"]
        assert (current["id"], current["module_id"], current["dismissed_at"]) == (incident.id, jy, before)
        assert current["occurrences"] >= 2 and current["resolved_at"] is None
        assert set(calls) == {(site["id"], site["url"]) for item in modules[:4] for site in item["params"].get("site_checks", [])} | {
            ("alpha", f"https://alpha.{parent}.invalid/"), ("beta", f"https://beta.{parent}.invalid/"),
        }
