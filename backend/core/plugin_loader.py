from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import pkgutil
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

from backend.core.plugin_base import PLUGIN_API_VERSION, BaseMonitorPlugin
from backend.core.schema import ModuleCategory
from backend.core.site_coverage import website_link_conflicts


@dataclass(frozen=True)
class PluginLoadFailure:
    stage: Literal["discovery", "registration", "configuration", "construction"]
    source: str
    reason: str
    module_id: str | None = None
    plugin_type: str | None = None
    name: str | None = None
    category: str | None = None
    poll_interval_sec: int | None = None
    coverage_excluded: bool = False


@dataclass(frozen=True)
class PluginLoadResult:
    plugins: list[BaseMonitorPlugin]
    failures: list[PluginLoadFailure]


# 内置插件的文件名默认等于 plugin_type，保留这两个历史文件名的映射。
_BUILTIN_TYPE_ALIASES = {"mock_plugin": "mock", "website_monitor": "website"}
_VALID_MODULE_CATEGORIES = frozenset(item.value for item in ModuleCategory)
_PluginCandidates = dict[str, set[type[BaseMonitorPlugin]]]


def _register_candidates(module: ModuleType, candidates: _PluginCandidates) -> None:
    for obj in vars(module).values():
        if not inspect.isclass(obj) or not issubclass(obj, BaseMonitorPlugin) or inspect.isabstract(obj):
            continue
        plugin_type = getattr(obj, "plugin_type", None)
        if isinstance(plugin_type, str) and plugin_type:
            candidates.setdefault(plugin_type, set()).add(obj)


def _compatible_plugin_api(plugin: type[BaseMonitorPlugin]) -> bool:
    version = getattr(plugin, "plugin_api_version", PLUGIN_API_VERSION)
    return type(version) is int and version == PLUGIN_API_VERSION


def _load_external_plugin_file(file_path: Path) -> ModuleType:
    module_name = f"monitor_ext_plugin_{file_path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ImportError("Invalid external plugin module")
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        exec(compile(file_path.read_bytes(), str(file_path), "exec"), module.__dict__)
    except BaseException:
        if previous is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous
        raise
    return module


def _discover_plugins(
    plugins_dir: Path | None,
) -> tuple[dict[str, type[BaseMonitorPlugin]], dict[str, str], list[PluginLoadFailure]]:
    builtin_candidates: _PluginCandidates = {}
    external_candidates: _PluginCandidates = {}
    blocked_types: dict[str, str] = {}
    failures: list[PluginLoadFailure] = []
    try:
        package = importlib.import_module("backend.plugins")
        builtin_names = sorted(
            entry.name for entry in pkgutil.iter_modules(package.__path__, prefix=f"{package.__name__}.")
            if not entry.name.rsplit(".", 1)[-1].startswith("_")
        )
    except (Exception, SystemExit):
        builtin_names = []
        failures.append(PluginLoadFailure("discovery", "builtin", "无法枚举内置监控插件"))
    for module_name in builtin_names:
        try:
            _register_candidates(importlib.import_module(module_name), builtin_candidates)
        except (Exception, SystemExit):
            stem = module_name.rsplit(".", 1)[-1]
            plugin_type = _BUILTIN_TYPE_ALIASES.get(stem, stem)
            blocked_types[plugin_type] = "内置监控插件加载失败"
            failures.append(PluginLoadFailure("discovery", module_name, blocked_types[plugin_type], plugin_type=plugin_type))

    if plugins_dir is None:
        external_setting = os.environ.get("MONITOR_PLUGINS_DIR", "").strip()
        plugins_dir = Path(external_setting) if external_setting else None
    if plugins_dir is not None:
        try:
            if not plugins_dir.is_dir():
                raise OSError("External plugin directory not found")
            external_files = sorted(plugins_dir.glob("*.py"))
        except OSError:
            external_files = []
            failures.append(PluginLoadFailure("discovery", "external", "无法读取外部监控插件目录"))
        for path in external_files:
            if path.name.startswith("_"):
                continue
            try:
                _register_candidates(_load_external_plugin_file(path), external_candidates)
            except (Exception, SystemExit):
                failures.append(PluginLoadFailure("discovery", "external", "外部监控插件导入失败"))

    registry: dict[str, type[BaseMonitorPlugin]] = {}

    def register_supported(plugin_type: str, plugin_cls: type[BaseMonitorPlugin], source: str) -> None:
        if _compatible_plugin_api(plugin_cls):
            plugin_cls.external_plugin = source == "external"
            registry[plugin_type] = plugin_cls
            return
        reason = "监控插件接口版本不受支持"
        blocked_types[plugin_type] = reason
        failures.append(PluginLoadFailure("registration", source, reason, plugin_type=plugin_type))

    for plugin_type, candidates in builtin_candidates.items():
        if len(candidates) > 1:
            blocked_types[plugin_type] = "内置监控插件类型重复"
            failures.append(PluginLoadFailure("registration", "builtin", blocked_types[plugin_type], plugin_type=plugin_type))
        elif plugin_type not in blocked_types:
            register_supported(plugin_type, next(iter(candidates)), "builtin")
    for plugin_type, candidates in external_candidates.items():
        if plugin_type in registry or plugin_type in blocked_types:
            if candidates != {registry.get(plugin_type)}:
                failures.append(PluginLoadFailure(
                    "registration", "external", "外部监控插件不能覆盖内置类型", plugin_type=plugin_type,
                ))
            continue
        if len(candidates) > 1:
            blocked_types[plugin_type] = "外部监控插件类型重复"
            failures.append(PluginLoadFailure("registration", "external", blocked_types[plugin_type], plugin_type=plugin_type))
        else:
            register_supported(plugin_type, next(iter(candidates)), "external")
    return registry, blocked_types, failures


def discover_plugin_classes(plugins_dir: Path | None = None) -> dict[str, type[BaseMonitorPlugin]]:
    """返回发现的插件类型，沿用调用者原有的注册表接口。"""
    registry, _, _ = _discover_plugins(plugins_dir)
    return registry


def _create_plugin(
    plugin_cls: type[BaseMonitorPlugin], item: dict[str, Any], secret_store: Any,
) -> BaseMonitorPlugin:
    module_id = str(item["module_id"])
    return plugin_cls(
        module_id=module_id,
        name=str(item.get("name", module_id)),
        config=dict(item),
        secret_store=secret_store,
    )


def instantiate_plugins(
    module_configs: list[dict[str, Any]],
    registry: dict[str, type[BaseMonitorPlugin]],
    secret_store: Any = None,
) -> list[BaseMonitorPlugin]:
    """严格实例化已启用的插件，保留调用者原有的异常行为。"""
    instances: list[BaseMonitorPlugin] = []
    for item in module_configs:
        if not item.get("enabled", True):
            continue
        plugin_type = str(item.get("type", "")).strip()
        plugin_cls = registry.get(plugin_type)
        if plugin_cls is None:
            raise ValueError(f"Unknown plugin type: {plugin_type!r} for module {item.get('module_id')!r}")
        instances.append(_create_plugin(plugin_cls, item, secret_store))
    return instances


def _config_metadata(module_id: str, item: dict[str, Any]) -> dict[str, Any]:
    raw_plugin_type = item.get("type")
    plugin_type = raw_plugin_type.strip() if isinstance(raw_plugin_type, str) else ""
    interval = item.get("poll_interval_sec")
    try:
        interval = int(interval) if interval is not None and not isinstance(interval, bool) else None
    except (TypeError, ValueError, OverflowError):
        interval = None
    return {
        "module_id": module_id,
        "plugin_type": plugin_type or None,
        "name": item["name"] if isinstance(item.get("name"), str) else module_id,
        "category": item["category"] if isinstance(item.get("category"), str) else None,
        "poll_interval_sec": interval if interval is not None and interval > 0 else None,
    }


def load_enabled_plugins(
    module_configs: list[dict[str, Any]],
    *,
    secret_store: Any = None,
    plugins_dir: Path | None = None,
) -> PluginLoadResult:
    """隔离发现、注册和实例化失败，返回可运行模块和脱敏诊断。"""
    registry, blocked_types, failures = _discover_plugins(plugins_dir)
    conflicts = website_link_conflicts(module_configs)
    by_id: dict[str, list[dict[str, Any]]] = {}
    for item in module_configs:
        if not isinstance(item, dict):
            failures.append(PluginLoadFailure("configuration", "modules.yaml", "监控模块配置格式错误"))
            continue
        if not item.get("enabled", True):
            continue
        module_id = item.get("module_id")
        if not isinstance(module_id, str) or not module_id.strip():
            failures.append(PluginLoadFailure("configuration", "modules.yaml", "监控模块缺少有效的 ID"))
            continue
        by_id.setdefault(module_id, []).append(item)

    plugins: list[BaseMonitorPlugin] = []
    for module_id, items in by_id.items():
        item = items[0]
        metadata = _config_metadata(module_id, item)
        if len(items) > 1:
            failures.append(PluginLoadFailure("configuration", "modules.yaml", "启用的监控模块 ID 重复", **metadata))
            continue
        if module_id in conflicts:
            failures.append(PluginLoadFailure(
                "configuration", "modules.yaml", "同一网站检查已配置，停止重复采集",
                coverage_excluded=True, **metadata,
            ))
            continue
        category = item.get("category")
        if category not in (None, "") and (not isinstance(category, str) or category not in _VALID_MODULE_CATEGORIES):
            failures.append(PluginLoadFailure("configuration", "modules.yaml", "监控模块分类无效", **metadata))
            continue
        plugin_type = metadata["plugin_type"]
        plugin_cls = registry.get(plugin_type) if plugin_type else None
        if plugin_cls is None:
            reason = blocked_types.get(plugin_type, "监控插件类型未注册") if plugin_type else "监控模块未声明插件类型"
            failures.append(PluginLoadFailure("configuration", "modules.yaml", reason, **metadata))
            continue
        try:
            plugins.append(_create_plugin(plugin_cls, item, secret_store))
        except (Exception, SystemExit):
            failures.append(PluginLoadFailure("construction", "modules.yaml", "监控插件初始化失败", **metadata))
    return PluginLoadResult(plugins, failures)
