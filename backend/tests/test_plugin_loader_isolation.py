from __future__ import annotations

import sys
from pathlib import Path
from pkgutil import ModuleInfo
from types import ModuleType

import pytest

from backend.core import plugin_loader
from backend.core.plugin_base import BaseMonitorPlugin
from backend.core.plugin_loader import load_enabled_plugins


class _BuiltinPlugin(BaseMonitorPlugin):
    plugin_type = "reserved"

    async def poll(self):
        return {}


class _ConflictingBuiltinPlugin(_BuiltinPlugin):
    pass


def _write_plugin(path: Path, plugin_type: str, extra: str = "") -> None:
    path.write_text(
        "from backend.core.plugin_base import BaseMonitorPlugin\n"
        "class TestPlugin(BaseMonitorPlugin):\n"
        f"    plugin_type = {plugin_type!r}\n"
        "    async def poll(self):\n"
        "        return {}\n"
        + extra,
        encoding="utf-8",
    )


def test_bad_external_files_and_configurations_leave_healthy_instances(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "loader_bad_syntax.py").write_text("invalid declaration sdk_token_fixture\n", encoding="utf-8")
    (tmp_path / "loader_bad_import.py").write_text("raise RuntimeError('sdk_token_fixture')\n", encoding="utf-8")
    _write_plugin(tmp_path / "loader_healthy.py", "test_healthy")
    _write_plugin(
        tmp_path / "loader_bad_init.py",
        "test_bad_init",
        "    def __init__(self, **kwargs):\n"
        "        raise RuntimeError('sdk_token_fixture')\n",
    )
    monkeypatch.setenv("MONITOR_PLUGINS_DIR", str(tmp_path))

    result = load_enabled_plugins([
        {"module_id": "good", "type": "test_healthy"},
        {"module_id": "good", "type": "unknown", "enabled": False},
        {"module_id": "same", "type": "test_healthy", "name": "First", "category": "agency", "poll_interval_sec": 180},
        {"module_id": "same", "type": "test_healthy", "name": "Second", "category": "server"},
        {"module_id": "no_type", "type": "unknown"},
        {"module_id": "bad_category", "type": "test_healthy", "category": "unsupported"},
        {"module_id": "bad_init", "type": "test_bad_init", "params": {"key": "sdk_token_fixture"}},
    ])

    assert [p.module_id for p in result.plugins] == ["good"]
    import_failures = [f for f in result.failures if f.stage == "discovery"]
    assert len(import_failures) == 2
    assert all(f.module_id is None for f in import_failures)
    by_id = {f.module_id: f for f in result.failures if f.module_id is not None}
    assert len(result.failures) == 6
    assert by_id["same"].reason == "启用的监控模块 ID 重复"
    assert (by_id["same"].name, by_id["same"].category, by_id["same"].poll_interval_sec) == ("First", "agency", 180)
    assert by_id["no_type"].reason == "监控插件类型未注册"
    assert by_id["bad_category"].reason == "监控模块分类无效"
    assert by_id["bad_init"].stage == "construction"
    assert "sdk_token_fixture" not in repr(result.failures)
    assert "monitor_ext_plugin_loader_bad_import" not in sys.modules


def test_external_plugin_types_cannot_use_conflicting_or_broken_builtin_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    for name, plugin_type in (
        ("duplicate_one", "duplicate"), ("duplicate_two", "duplicate"),
        ("external_override", "reserved"), ("external_fallback", "website"),
        ("own_healthy", "independent"),
    ):
        _write_plugin(tmp_path / f"{name}.py", plugin_type)

    module_names = ["backend.plugins.builtin_first", "backend.plugins.builtin_alias", "backend.plugins.website_monitor"]
    first = ModuleType(module_names[0])
    first.TestPlugin = _BuiltinPlugin
    alias = ModuleType(module_names[1])
    alias.TestPlugin = _BuiltinPlugin
    real_import = plugin_loader.importlib.import_module

    def mock_import(name: str):
        if name == module_names[0]:
            return first
        if name == module_names[1]:
            return alias
        if name == module_names[2]:
            raise ImportError("sdk_token_fixture")
        return real_import(name)

    monkeypatch.setattr(plugin_loader.pkgutil, "iter_modules", lambda *args, **kwargs: (
        ModuleInfo(None, name, False) for name in module_names
    ))
    monkeypatch.setattr(plugin_loader.importlib, "import_module", mock_import)
    configs = [
        {"module_id": plugin_type, "type": plugin_type}
        for plugin_type in ("website", "reserved", "duplicate", "independent")
    ]

    result = load_enabled_plugins(configs, plugins_dir=tmp_path)
    assert isinstance(result.plugins[0], _BuiltinPlugin)
    assert [p.module_id for p in result.plugins] == ["reserved", "independent"]
    assert {f.plugin_type for f in result.failures if f.stage == "registration"} == {"website", "reserved", "duplicate"}
    assert {f.module_id for f in result.failures if f.module_id is not None} == {"website", "duplicate"}
    assert "sdk_token_fixture" not in repr(result.failures)

    alias.TestPlugin = _ConflictingBuiltinPlugin
    result = load_enabled_plugins(configs, plugins_dir=tmp_path)
    assert [p.module_id for p in result.plugins] == ["independent"]
    assert next(f for f in result.failures if f.module_id == "reserved").reason == "内置监控插件类型重复"


def test_public_plugin_api_accepts_v1_and_isolates_unsupported_versions(tmp_path: Path):
    from backend.plugin_api import PLUGIN_API_VERSION

    for name, version in [("version_current", "PLUGIN_API_VERSION"), ("version_future", "2"), ("version_invalid", "True")]:
        (tmp_path / f"{name}.py").write_text(
            "from backend.plugin_api import PLUGIN_API_VERSION, BaseMonitorPlugin\n"
            "class GuestPlugin(BaseMonitorPlugin):\n"
            f"    plugin_type = {name!r}\n"
            f"    plugin_api_version = {version}\n"
            "    async def poll(self):\n"
            "        return {}\n",
            encoding="utf-8",
        )
    _write_plugin(tmp_path / "version_legacy.py", "version_legacy")
    result = load_enabled_plugins([
        {"module_id": key, "type": plugin_type}
        for key, plugin_type in (
            ("a", "version_current"), ("b", "version_current"), ("legacy", "version_legacy"),
            ("future", "version_future"), ("invalid", "version_invalid"),
        )
    ], plugins_dir=tmp_path)
    assert PLUGIN_API_VERSION == 1
    assert [plugin.module_id for plugin in result.plugins] == ["a", "b", "legacy"]
    assert all(plugin.external_plugin for plugin in result.plugins)
    assert {
        failure.module_id: failure.reason for failure in result.failures if failure.module_id is not None
    } == {"future": "监控插件接口版本不受支持", "invalid": "监控插件接口版本不受支持"}
