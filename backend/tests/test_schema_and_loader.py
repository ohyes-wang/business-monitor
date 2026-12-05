from __future__ import annotations

import shutil
from pathlib import Path

import pytest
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
    import yaml

    expected_modules = yaml.safe_load(
        (cfg_dir / "modules.example.yaml").read_text(encoding="utf-8")
    )["modules"]
    assert loaded.port == 18776
    assert loaded.dashboard_hotkey == "Ctrl+Alt+M"
    assert loaded.modules == expected_modules
