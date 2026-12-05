#!/usr/bin/env python3
"""Move only selected nested HTTPS checks into independently scheduled modules."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode


class MigrationError(ValueError):
    pass


@dataclass(frozen=True)
class SiteMove:
    parent: str
    site: str
    child: str

    @property
    def fingerprint(self) -> str:
        return f"site_{self.site}_failed"

    @property
    def marker(self) -> str:
        return f"site-check-migration:{self.child}"

    def keys(self) -> dict[str, str]:
        return {f"site_{self.site}_{old}": new for old, new in (
            ("result", "result"), ("http_status", "http_status"), ("latency_ms", "response_ms"),
        )}


def _sha(data: bytes) -> str:
    return sha256(data).hexdigest()


def _safe_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]+", value) is not None


def _plan(document: dict, parents: list[str]) -> tuple[list[SiteMove], dict]:
    modules = document.get("modules")
    if not isinstance(modules, list) or any(not isinstance(item, dict) for item in modules):
        raise MigrationError("modules.yaml 的模块列表无效")
    counts = Counter(item.get("module_id") for item in modules if isinstance(item.get("module_id"), str))
    by_id = {item["module_id"]: item for item in modules if isinstance(item.get("module_id"), str)}
    moves: list[SiteMove] = []
    children: list[dict] = []
    replacements: dict[str, dict] = {}
    for parent in dict.fromkeys(parents):
        module = by_id.get(parent)
        if not _safe_id(parent) or counts[parent] != 1 or module is None or module.get("type") != "server_node" or not module.get("enabled", True):
            raise MigrationError("指定父模块须为唯一、已启用的 server_node")
        params = module.get("params") or {}
        if not isinstance(params, dict):
            raise MigrationError("父模块的 params 格式无效")
        checks = params.get("site_checks")
        if not checks:
            continue
        if not isinstance(checks, list):
            raise MigrationError("父模块的 site_checks 必须为列表")
        for site in checks:
            site_id = str(site.get("id", "")).strip().lower() if isinstance(site, dict) else ""
            if not re.fullmatch(r"[a-z0-9_-]+", site_id):
                raise MigrationError("发现无效的旧网站 ID")
            child = f"{parent}__https_{site_id}"
            if counts[child] or any(item.get("parent_server_id") == parent and isinstance(item.get("params"), dict)
                                   and str(item["params"].get("legacy_site_id", "")).strip().lower() == site_id
                                   for item in modules):
                raise MigrationError("新网站 ID 或旧网站归属已存在")
            counts[child] += 1
            url = str(site.get("url", "")).strip()
            try:
                parsed = urlsplit(url)
                if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                        or parsed.password is not None or parsed.port == 0):
                    raise ValueError
                timeout = float(site.get("timeout_sec", 5))
                interval = int(module.get("poll_interval_sec", 60))
                if not math.isfinite(timeout) or timeout <= 0 or interval < 1:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise MigrationError("旧网站的 HTTPS 地址、超时或采集周期无效") from None
            name = parsed.hostname if site_id == "main" else f"{site_id.upper()} · {parsed.hostname}"
            moves.append(SiteMove(parent, site_id, child))
            children.append({
                "module_id": child, "type": "https_probe", "category": "website", "name": name,
                "enabled": True, "parent_server_id": parent, "poll_interval_sec": interval,
                "timeout_sec": math.ceil(timeout) + 1,
                "params": {"url": url, "timeout_sec": timeout, "legacy_site_id": site_id},
            })
        replacements[parent] = {**module, "params": {key: value for key, value in params.items() if key != "site_checks"}}
    return moves, {**document, "modules": [replacements.get(item.get("module_id"), item) for item in modules] + children}


def _child(node: object, key: str):
    if isinstance(node, MappingNode):
        return next(((name, value) for name, value in node.value if isinstance(name, ScalarNode) and name.value == key), None)
    return None


def _render(original: bytes, document: dict, updated: dict, moves: list[SiteMove]) -> bytes:
    """Preserve unrelated comments in regular block-style modules.yaml."""
    text = original.decode("utf-8-sig")
    parents = {move.parent for move in moves}
    root_pair = _child(yaml.compose(text), "modules")
    modules = root_pair[1] if root_pair else None
    if isinstance(modules, SequenceNode) and not modules.flow_style:
        edits = []
        for item, node in zip(document["modules"], modules.value):
            if item.get("module_id") not in parents:
                continue
            params = _child(node, "params")
            site = _child(params[1], "site_checks") if params else None
            if not site:
                break
            key, value = site
            empty_params = len(item["params"]) == 1
            if empty_params:
                key = params[0]
            start = text.rfind("\n", 0, key.start_mark.index) + 1
            # Block nodes end at the next key. The last scalar identifies the end of the site section.
            last_entry = value.value[-1] if isinstance(value, SequenceNode) else None
            last_value = last_entry.value[-1][1] if isinstance(last_entry, MappingNode) and last_entry.value else None
            end = text.find("\n", last_value.end_mark.index) if isinstance(last_value, ScalarNode) else -1
            if text[start:key.start_mark.index].strip() or end < 0:
                break
            replacement = text[start:key.start_mark.index] + "params: {}\n" if empty_params else ""
            edits.append((start, end + 1, replacement))
        else:
            extension = yaml.safe_dump(updated["modules"][-len(moves):], allow_unicode=True, sort_keys=False)
            extension = "".join(" " * modules.start_mark.column + line for line in extension.splitlines(keepends=True))
            end = text.rfind("\n", 0, modules.end_mark.index) + 1
            if modules.end_mark.index == len(text):
                end = len(text)
            result = text[:end] + ("\n" if not text[:end].endswith("\n") else "") + extension + text[end:]
            for start, stop, replacement in sorted(edits, reverse=True):
                result = result[:start] + replacement + result[stop:]
            try:
                valid = yaml.safe_load(result) == updated
            except yaml.YAMLError:
                valid = False
            if valid:
                if b"\r\n" in original:
                    result = result.replace("\r\n", "\n").replace("\n", "\r\n")
                return (b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b"") + result.encode("utf-8")
    return yaml.safe_dump(updated, allow_unicode=True, sort_keys=False).encode("utf-8")


def _connect(path: Path, mode: str) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=1)


def _marker(move: SiteMove) -> str:
    return json.dumps(asdict(move), sort_keys=True)


def _marker_value(db: sqlite3.Connection, move: SiteMove) -> str | None:
    row = db.execute("SELECT value FROM app_kv WHERE key = ?", (move.marker,)).fetchone()
    return row[0] if row else None


def _move_rows(db: sqlite3.Connection, move: SiteMove, rollback: bool) -> None:
    source, destination = (move.child, move.parent) if rollback else (move.parent, move.child)
    keys = move.keys()
    if rollback:
        keys = {new: old for old, new in keys.items()}
    for original, replacement in keys.items():
        if db.execute("SELECT 1 FROM metric_samples WHERE module_id = ? AND metric_key = ? LIMIT 1", (destination, replacement)).fetchone():
            raise MigrationError("目标指标已有记录，迁移已取消")
        db.execute("UPDATE metric_samples SET module_id = ?, metric_key = ? WHERE module_id = ? AND metric_key = ?",
                   (destination, replacement, source, original))
    if db.execute("SELECT 1 FROM incidents WHERE module_id = ? AND fingerprint = ? LIMIT 1", (destination, move.fingerprint)).fetchone():
        raise MigrationError("目标网站已有同类事件，迁移已取消")
    incident_ids = db.execute(
        "UPDATE incidents SET module_id = ?, category = ? WHERE module_id = ? AND fingerprint = ? RETURNING id",
        (destination, "server" if rollback else "website", source, move.fingerprint),
    ).fetchall()
    for (incident_id,) in incident_ids:
        scopes = db.execute("SELECT started_at, metric_keys FROM incident_metric_scopes WHERE incident_id = ?", (incident_id,)).fetchall()
        for started_at, raw_keys in scopes:
            mapped = sorted({keys.get(key, key) for key in json.loads(raw_keys)})
            db.execute("UPDATE incident_metric_scopes SET metric_keys = ? WHERE incident_id = ? AND started_at = ?",
                       (json.dumps(mapped), incident_id, started_at))
    if rollback:
        db.execute("DELETE FROM app_kv WHERE key = ?", (move.marker,))
        return
    db.execute("INSERT INTO app_kv (key, value, updated_at) VALUES (?, ?, ?)", (move.marker, _marker(move), int(time.time())))
    dismissed = db.execute("SELECT level FROM incidents WHERE module_id = ? AND fingerprint = ? AND resolved_at IS NULL AND dismissed_at IS NOT NULL",
                           (move.child, move.fingerprint)).fetchone()
    if dismissed:
        identity = json.dumps([dismissed[0], move.fingerprint]).encode()
        db.execute("INSERT OR REPLACE INTO app_kv (key, value, updated_at) VALUES (?, ?, ?)",
                   (f"alert-dismissed:{move.child}", _sha(identity), int(time.time())))


def _replace_config(path: Path, expected: bytes, replacement: bytes) -> None:
    if path.read_bytes() != expected:
        raise MigrationError("配置在操作期间发生变化，迁移已取消")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as raw:
        temp = Path(raw.name)
        try:
            raw.write(replacement)
            raw.flush()
            os.fsync(raw.fileno())
        except BaseException:
            raw.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _switch(db: sqlite3.Connection, config: Path, previous: bytes, updated: bytes, moves: list[SiteMove], rollback: bool) -> None:
    replaced = False
    db.execute("BEGIN EXCLUSIVE")
    try:
        for move in moves:
            marker = _marker_value(db, move)
            if marker != (_marker(move) if rollback else None):
                raise MigrationError("数据库中的迁移状态不匹配")
            _move_rows(db, move, rollback)
        _replace_config(config, previous, updated)
        replaced = True
        db.commit()
    except BaseException:
        db.rollback()
        if replaced:
            _replace_config(config, updated, previous)
        raise


def _backup(db: sqlite3.Connection, config: Path, db_path: Path, previous: bytes, updated: bytes, moves: list[SiteMove]) -> Path:
    location = Path(tempfile.mkdtemp(prefix="site-check-before-", dir=config.parent))
    (location / "modules.yaml").write_bytes(previous)
    backup = sqlite3.connect(location / "monitor.db")
    try:
        db.backup(backup)
    finally:
        backup.close()
    manifest = {"config": str(config), "db": str(db_path), "original": _sha(previous), "applied": _sha(updated),
                "moves": [asdict(move) for move in moves]}
    (location / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return location


def _rollback(db: sqlite3.Connection, config: Path, db_path: Path, original: bytes, location: Path) -> None:
    manifest = json.loads((location / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("config") != str(config) or manifest.get("db") != str(db_path):
        raise MigrationError("备份与此次指定的配置或数据库不匹配")
    moves = [SiteMove(**item) for item in manifest["moves"]]
    restored = (location / "modules.yaml").read_bytes()
    if _sha(restored) != manifest["original"]:
        raise MigrationError("备份配置校验失败")
    markers = [_marker_value(db, move) for move in moves]
    if not any(markers):
        if _sha(original) == manifest["applied"]:
            # Recover a process interruption between replacing the file and committing the database.
            _replace_config(config, original, restored)
        elif _sha(original) != manifest["original"]:
            raise MigrationError("当前配置已另行修改，无法自动回退")
        print("已恢复原配置，确认历史仍在原模块")
        return
    if _sha(original) != manifest["applied"]:
        raise MigrationError("当前配置已另行修改，无法自动回退")
    _switch(db, config, original, restored, moves, rollback=True)
    print(f"已回退 {len(moves)} 条网站检查，迁移后新增样本已合回原模块")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离线拆分 server_node 下的 HTTPS 站点")
    parser.add_argument("--config", type=Path, required=True, help="modules.yaml 完整路径")
    parser.add_argument("--db", type=Path, required=True, help="SQLite 数据库完整路径")
    parser.add_argument("--parent", action="append", default=[], help="父服务器 ID，可重复指定")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只预览，默认模式")
    mode.add_argument("--apply", action="store_true", help="备份并执行迁移")
    mode.add_argument("--rollback", type=Path, help="用指定备份目录回退，保留迁移后新增历史")
    args = parser.parse_args(argv)
    if bool(args.parent) == bool(args.rollback):
        parser.error("预览或应用时请指定至少一个 --parent，回退时只指定 --rollback")
    try:
        config = args.config.resolve(strict=True)
        db_path = args.db.resolve(strict=True)
        original = config.read_bytes()
        db = _connect(db_path, "rw" if args.apply or args.rollback else "ro")
        try:
            if args.apply or args.rollback:
                # Rekeying history can need temporary tables even when the database directory is writable.
                db.execute("PRAGMA temp_store=MEMORY")
                # A running WAL connection prevents this exclusive lock. It stays held until close.
                db.execute("PRAGMA locking_mode=EXCLUSIVE")
                db.execute("BEGIN EXCLUSIVE")
                db.commit()
            if args.rollback:
                _rollback(db, config, db_path, original, args.rollback)
                return 0
            document = yaml.safe_load(original.decode("utf-8-sig"))
            if not isinstance(document, dict):
                raise MigrationError("modules.yaml 无效")
            moves, updated_document = _plan(document, args.parent)
            for move in moves:
                print(f"{move.parent}/{move.site} → {move.child}")
            if not moves:
                print("指定服务器没有待迁移的内嵌检查")
            elif args.apply:
                updated = _render(original, document, updated_document, moves)
                backup = _backup(db, config, db_path, original, updated, moves)
                print(f"备份目录 {backup}", flush=True)
                _switch(db, config, original, updated, moves, rollback=False)
                print(f"完成 {len(moves)} 条网站检查迁移")
            else:
                print(f"共 {len(moves)} 条网站检查待迁移，当前仅预览")
        finally:
            db.close()
    except MigrationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, yaml.YAMLError):
        print("迁移失败，请检查配置、备份和数据库。应用或回退前须退出对应大屏。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
