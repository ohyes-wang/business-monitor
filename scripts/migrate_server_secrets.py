#!/usr/bin/env python3
"""Migrate server_node credentials from modules.yaml into the local SecretStore."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.core.config import get_project_root
from backend.core.secret_store import SecretStore, SystemMasterKeyProvider
from backend.plugins.server_node_secrets import CREDENTIAL_FIELDS, CredentialField, clean_secret, secret_key


@dataclass(frozen=True)
class Migration:
    index: int
    module_id: str
    spec: CredentialField
    key: str
    explicit: bool
    value: str = field(repr=False)


def _plan(modules: list[Any]) -> tuple[list[Migration], int, list[str]]:
    planned: list[Migration] = []
    values: set[str] = set()
    invalid = 0
    module_ids = Counter(str(module.get("module_id", "")) for module in modules if isinstance(module, dict))
    for index, module in enumerate(modules):
        if not isinstance(module, dict) or str(module.get("type", "")).strip() != "server_node":
            continue
        module_id = str(module.get("module_id", ""))
        params = module.get("params")
        if not isinstance(params, dict):
            continue
        for spec in CREDENTIAL_FIELDS:
            section = params.get(spec.section)
            if not isinstance(section, dict) or spec.legacy_key not in section:
                continue
            raw = section[spec.legacy_key]
            if isinstance(raw, str) and raw.strip():
                values.update((raw, raw.strip()))
            try:
                value = clean_secret(raw)
                if not value:
                    continue
                if not module_id.strip() or module_ids[module_id] != 1:
                    raise ValueError
                key, explicit = secret_key(section, spec)
            except ValueError:
                invalid += 1
                print(f"错误：modules 第 {index + 1} 项的 {spec.section}.{spec.legacy_key}、模块 ID 或目标键配置无效，保留原配置。", file=sys.stderr)
                continue
            planned.append(Migration(index, module_id, spec, key, explicit, value))
    return planned, invalid, sorted(values, key=len, reverse=True)


def _safe_display(target: str, secrets: list[str]) -> str:
    for value in secrets:
        target = target.replace(value, "******")
    return "".join(char if char.isprintable() else "?" for char in target)


def _output_target(item: Migration, secrets: list[str]) -> str:
    return _safe_display(f"{item.module_id} / {item.key}", secrets)


def _mapping_child(node: Any, key: str) -> tuple[ScalarNode, Any] | None:
    if isinstance(node, MappingNode):
        for candidate, child in reversed(node.value):
            if isinstance(candidate, ScalarNode) and candidate.value == key:
                return candidate, child
    return None


def _clean_config(config: dict[str, Any], migrated: list[Migration]) -> dict[str, Any]:
    modules = list(config["modules"])
    for item in migrated:
        module = modules[item.index].copy()
        params = module["params"].copy()
        section = params[item.spec.section].copy()
        section.pop(item.spec.legacy_key)
        section[item.spec.secret_key_field] = item.key
        params[item.spec.section] = section
        module["params"] = params
        modules[item.index] = module
    return {**config, "modules": modules}


def _render_config(original: str, cleaned: dict[str, Any], migrated: list[Migration]) -> str:
    """Keep formatting and comments on unaffected lines of regular block YAML."""
    modules = _mapping_child(yaml.compose(original), "modules")
    if isinstance(modules[1] if modules else None, SequenceNode):
        edits: list[tuple[int, int, str]] = []
        for item in migrated:
            params = _mapping_child(modules[1].value[item.index], "params")
            section = _mapping_child(params[1], item.spec.section) if params else None
            cfg = section[1] if section else None
            pair = _mapping_child(cfg, item.spec.legacy_key)
            if not pair or not isinstance(cfg, MappingNode) or cfg.flow_style:
                break
            key, value = pair
            start, end = key.start_mark.index, value.end_mark.index
            line_start = original.rfind("\n", 0, start) + 1
            line_end = original.find("\n", end)
            if original[line_start:start].strip() or key.start_mark.line != value.end_mark.line or end < start:
                break
            if item.explicit:
                edits.append((line_start, len(original) if line_end < 0 else line_end + 1, ""))
            else:
                reference = json.dumps(item.key, ensure_ascii=False)
                edits.append((start, end, f"{item.spec.secret_key_field}: {reference}"))
        else:
            result = original
            for start, end, replacement in sorted(edits, reverse=True):
                result = result[:start] + replacement + result[end:]
            try:
                if yaml.safe_load(result) == cleaned:
                    return result
            except yaml.YAMLError:
                pass
    # Flow mappings, anchors and multiline values still preserve the loaded configuration.
    return yaml.safe_dump(cleaned, allow_unicode=True, sort_keys=False)


def _backup_and_replace(path: Path, original: bytes, updated: bytes) -> Path:
    if path.read_bytes() != original:
        raise OSError("配置在迁移过程中被其他程序修改")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%fZ")
    backup = path.with_name(f"{path.name}.bak.{timestamp}")
    with os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(original)
        handle.flush()
        os.fsync(handle.fileno())

    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copymode(path, temporary)
        if path.read_bytes() != original:
            raise OSError("配置在迁移过程中被其他程序修改")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return backup


def _migrate(
    config_path: Path,
    original: bytes,
    config: dict[str, Any],
    planned: list[Migration],
    store_path: Path,
    overwrite: bool,
    values: list[str],
) -> int:
    store = SecretStore(store_path, SystemMasterKeyProvider())
    accepted: list[Migration] = []
    pending: dict[str, dict[str, str]] = defaultdict(dict)
    conflicts = 0
    by_target: dict[tuple[str, str], set[str]] = defaultdict(set)
    for item in planned:
        by_target[item.module_id, item.key].add(item.value)
    for item in planned:
        target = _output_target(item, values)
        if len(by_target[item.module_id, item.key]) > 1:
            print(f"冲突：{target} 同时对应不同的配置值，保留原配置，请先为两个字段设置不同的目标键。", file=sys.stderr)
            conflicts += 1
            continue
        existing = store.get_secret(item.module_id, item.key)
        if existing is not None and existing != item.value and not overwrite:
            print(f"冲突：{target} 已存在不同的加密凭据，保留原配置。确认后可用 --apply --overwrite。", file=sys.stderr)
            conflicts += 1
            continue
        if existing != item.value:
            pending[item.module_id][item.key] = item.value
        accepted.append(item)

    if not accepted:
        return int(bool(conflicts))
    cleaned = _clean_config(config, accepted)
    updated = _render_config(original.decode("utf-8"), cleaned, accepted).encode("utf-8")
    if config_path.read_bytes() != original:
        raise OSError("配置在迁移过程中被其他程序修改")
    for module_id, entries in pending.items():
        store.set_secrets(module_id, entries)
        for key, value in entries.items():
            if store.get_secret(module_id, key) != value:
                raise ValueError("加密凭据回读校验失败")
    for item in accepted:
        if store.get_secret(item.module_id, item.key) != item.value:
            raise ValueError("加密凭据回读校验失败")
    backup = _backup_and_replace(config_path, original, updated)
    for item in accepted:
        print(f"已迁移：{_output_target(item, values)}，已清理 {item.spec.section}.{item.spec.legacy_key}。")
    print(f"已备份原配置：{_safe_display(backup.name, values)}。备份仍含旧凭据，请妥善保管。")
    return int(bool(conflicts))


def main(argv: list[str] | None = None) -> int:
    root = get_project_root()
    config_dir = Path(os.environ.get("MONITOR_CONFIG_DIR", str(root / "config")))
    secrets_env = os.environ.get("MONITOR_SECRETS_PATH", "").strip()

    parser = argparse.ArgumentParser(description="安全迁移 server_node 的探针 Token 与代理密码。")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只预览（默认）")
    mode.add_argument("--apply", action="store_true", help="实际写入凭据库并清理配置")
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖已存在且值不同的目标键")
    parser.add_argument("--config", type=Path, default=config_dir / "modules.yaml", help="运行时 modules.yaml 的路径")
    parser.add_argument("--secrets-path", type=Path, default=Path(secrets_env) if secrets_env else root / "data" / "secrets.enc", help="运行时加密凭据库路径")
    args = parser.parse_args(argv)
    if args.overwrite and not args.apply:
        parser.error("--overwrite 必须与 --apply 一起使用")

    try:
        config_path, store_path = args.config.resolve(), args.secrets_path.resolve()
        if config_path == store_path or (store_path.exists() and os.path.samefile(config_path, store_path)):
            print("错误：配置文件与加密凭据库必须使用不同路径。", file=sys.stderr)
            return 1
        original = config_path.read_bytes()
        config = yaml.safe_load(original.decode("utf-8"))
        if not isinstance(config, dict) or not isinstance(config.get("modules"), list):
            print("错误：配置必须包含 modules 列表。", file=sys.stderr)
            return 1
        planned, invalid, values = _plan(config["modules"])
    except (OSError, ValueError, yaml.YAMLError):
        print("错误：配置文件无法读取或解析，请检查路径、权限与 YAML 格式。", file=sys.stderr)
        return 1

    if not planned:
        print("没有可迁移的服务器明文凭据。")
        return int(bool(invalid))
    if not args.apply:
        for item in planned:
            print(f"预览：{_output_target(item, values)}，{item.spec.section}.{item.spec.legacy_key}=******"
                  f" → {item.spec.secret_key_field} 引用，移除原明文字段。")
        print("只预览。实际迁移时检查目标键冲突，写入并回读校验后备份和清理配置。")
        return int(bool(invalid))

    try:
        return int(bool(_migrate(config_path, original, config, planned, store_path, args.overwrite, values) or invalid))
    except Exception:
        # 底层错误可能包含 YAML 片段、网络或密钥路径。只输出固定说明。
        print("错误：迁移未完成，请检查密钥、文件和目录权限后重试。配置仅在回读校验和备份成功后替换。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
