from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from backend.core.config import load_app_config
from backend.core.plugin_loader import discover_plugin_classes, instantiate_plugins
from backend.core.schema import (
    ActionInputType,
    AlertLevel,
    ModuleCategory,
    ModuleDetail,
    ModuleSnapshot,
    ModuleStatus,
    ModuleSummary,
)


def test_schema_contract_and_summary_stripping() -> None:
    snap = ModuleSnapshot(
        module_id="m1",
        category=ModuleCategory.AGENCY,
        name="Test Agency",
        status=ModuleStatus.OK,
        updated_at=1764138000,
        poll_interval_sec=180,
        summary=ModuleSummary(
            badge_label="余额",
            badge_value="¥100.0",
            sub_text="正常",
            alert_level=AlertLevel.OK,
        ),
        detail=ModuleDetail(metrics=[], chart_series_keys=[], raw_error=None),
        actions=[],
    )
    summary_dict = snap.to_summary().model_dump(mode="json")
    assert "detail" not in summary_dict
    assert "actions" not in summary_dict
    assert summary_dict["module_id"] == "m1"
    assert summary_dict["status"] == "ok"


def test_schema_rejects_invalid_enums() -> None:
    with pytest.raises(ValidationError):
        ModuleSnapshot(
            module_id="bad1",
            category="unknown_category",  # type: ignore[arg-type]
            name="Bad",
            status=ModuleStatus.OK,
            updated_at=1764138000,
            poll_interval_sec=60,
            summary=ModuleSummary(badge_label="x", badge_value="y"),
        )

    with pytest.raises(ValidationError):
        ModuleSnapshot(
            module_id="bad2",
            category=ModuleCategory.SERVER,
            name="Bad",
            status="unknown_status",  # type: ignore[arg-type]
            updated_at=1764138000,
            poll_interval_sec=60,
            summary=ModuleSummary(badge_label="x", badge_value="y"),
        )


def test_action_input_type_enum() -> None:
    assert {e.value for e in ActionInputType} == {"none", "text", "text_secret", "confirm", "credentials"}


def test_plugin_loader_discovers_and_instantiates_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MONITOR_EXAMPLE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("MONITOR_PORT", raising=False)
    registry = discover_plugin_classes(tmp_path / "plugins")
    assert "mock" in registry

    cfg = load_app_config(config_dir=tmp_path / "config", base_dir=tmp_path)
    plugins = instantiate_plugins(cfg.modules, registry)
    assert len(plugins) == 3
    ids = {p.module_id for p in plugins}
    assert ids == {"mock_server_01", "mock_website_01", "mock_agency_01"}


def test_config_auto_copies_from_example(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    repo_cfg = Path(__file__).resolve().parents[2] / "config"
    shutil.copy2(repo_cfg / "app.example.yaml", cfg_dir / "app.example.yaml")
    shutil.copy2(repo_cfg / "modules.example.yaml", cfg_dir / "modules.example.yaml")

    assert not (cfg_dir / "app.yaml").exists()
    assert not (cfg_dir / "modules.yaml").exists()

    loaded = load_app_config(config_dir=cfg_dir, base_dir=tmp_path)
    assert (cfg_dir / "app.yaml").exists()
    assert (cfg_dir / "modules.yaml").exists()
    expected_modules = yaml.safe_load(
        (cfg_dir / "modules.example.yaml").read_text(encoding="utf-8")
    )["modules"]
    assert loaded.port == 18776
    assert loaded.dashboard_hotkey == "Ctrl+Alt+M"
    assert loaded.modules == expected_modules


@pytest.mark.parametrize("host", [" localhost ", "LOCALHOST", "127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"])
def test_desktop_binds_numeric_loopback_for_local_addresses(tmp_path: Path, host: str) -> None:
    (tmp_path / "app.yaml").write_text(yaml.safe_dump({"server": {"host": host}}), encoding="utf-8")
    assert load_app_config(tmp_path, tmp_path).host == "127.0.0.1"


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.1", "host.example.invalid", "::1%adapter", "", None, 1])
def test_desktop_rejects_other_bind_addresses_without_echoing_them(tmp_path: Path, host: object) -> None:
    (tmp_path / "app.yaml").write_text(yaml.safe_dump({"server": {"host": host}}), encoding="utf-8")
    with pytest.raises(ValueError) as error:
        load_app_config(tmp_path, tmp_path)
    assert str(error.value) == "app.yaml 的 server.host 必须是本机回环地址，请设置为 127.0.0.1。"


def test_sidecar_exits_cleanly_for_invalid_configuration(tmp_path: Path) -> None:
    private_host = "sidecar-private.example.invalid"
    (tmp_path / "app.yaml").write_text(yaml.safe_dump({"server": {"host": private_host}}), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "backend.sidecar_entry"],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "MONITOR_BASE_DIR": str(tmp_path), "MONITOR_CONFIG_DIR": str(tmp_path),
             "PYTHONIOENCODING": "utf-8"},
        capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == 2
    assert "server.host" in result.stderr
    assert "Traceback" not in result.stderr
    assert private_host not in result.stderr + result.stdout
