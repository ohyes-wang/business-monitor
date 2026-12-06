from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
import yaml

from backend.core.config import AppConfig
from backend.core.redaction import contains_private_url, nonsecret_header_fields, normalize_key, public_yaml_headers
from backend.plugins.demo_business import DemoFinancePlugin, DemoPricingPlugin
from backend.plugins.mock_plugin import MockMonitorPlugin
from backend.core.schema import ModuleCategory

BUILTINS = {
    "website": ("网站监控", "website"),
    "https_probe": ("独立 HTTPS 探测", "website"),
    "server_node": ("服务器（SSH / HTTP 探针）", "server"),
    "mock": ("基础演示", None),
    "demo_pricing": ("套餐价格演示", "agency"),
    "demo_finance": ("经营数据演示", "custom"),
    "agency_demo": ("通用经营接口示例", "agency"),
}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
FILE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,79}\.py")
SECRET = re.compile(
    r"(?:^|_)(?:tokens?|password|passwd|pw|pwd|cookies?|secrets?|authorization|credentials?|api_?key)(?:$|_)"
)
SECRET_TEXT = re.compile(r"(?i)\b(?:bearer\s+\S+|(?:cookie|set-cookie|authorization)\s*:)")
MODULE_FIELDS = {
    "module_id", "type", "name", "category", "enabled", "poll_interval_sec", "timeout_sec",
    "parent_server_id", "export_metric_keys", "params",
}
_HIDDEN = object()
_MISSING = object()
MAX_SOURCE = 256 * 1024


class ModuleInput(BaseModel):
    revision: str
    module_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    type: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    name: str = Field(min_length=1, max_length=120)
    category: ModuleCategory
    enabled: bool = True
    poll_interval_sec: int = Field(ge=1, le=86400)
    timeout_sec: int = Field(ge=1, le=600)
    parent_server_id: str | None = Field(default=None, max_length=80)
    export_metric_keys: list[str] = Field(default_factory=list, max_length=100)
    params: dict[str, Any] = Field(default_factory=dict)


class PluginInput(BaseModel):
    filename: str = Field(max_length=83)
    source: str = Field(min_length=1, max_length=MAX_SOURCE)
    trusted: bool


def _ast_types(text: str) -> list[str]:
    tree = ast.parse(text)
    return sorted({
        value.value
        for cls in tree.body if isinstance(cls, ast.ClassDef)
        for node in cls.body
        for value, names in [(
            (node.value, node.targets) if isinstance(node, ast.Assign) else
            (node.value, [node.target]) if isinstance(node, ast.AnnAssign) else (None, [])
        )]
        if any(isinstance(name, ast.Name) and name.id == "plugin_type" for name in names)
        and isinstance(value, ast.Constant) and isinstance(value.value, str) and IDENTIFIER.fullmatch(value.value)
    })


def _secret_key(key: str) -> bool:
    key = normalize_key(key)
    return not key.endswith(("_secret_key", "_env", "_ref")) and (
        key in {"private_key", "session", "session_id"} or bool(SECRET.search(key))
    )


def _safe_http_params(plugin_type: str, params: dict) -> dict:
    if plugin_type not in ("website", "agency_demo") or "headers" not in params:
        return params
    headers = params["headers"]
    if not isinstance(headers, dict):
        return {key: value for key, value in params.items() if key != "headers"}
    allowed = public_yaml_headers(headers, params.get("secret_headers"))
    return {**params, "headers": {name: value for name, value in headers.items() if name in allowed}}


def _without_private_headers(params: dict, secret_headers: Any) -> dict:
    headers = params.get("headers")
    if not isinstance(headers, dict):
        return params
    return {**params, "headers": nonsecret_header_fields(headers, secret_headers)}


def _visible(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, child in _without_private_headers(value, value.get("secret_headers")).items():
            if not isinstance(key, str) or _secret_key(key):
                continue
            visible = _visible(child)
            if visible is not _HIDDEN:
                result[key] = visible
        return result
    if isinstance(value, list):
        # Array elements cannot be matched reliably after editing, so omit a mixed array as a whole.
        return _HIDDEN if any(_visible(child) != child for child in value) else value
    if isinstance(value, str) and (SECRET_TEXT.search(value) or contains_private_url(value)):
        return _HIDDEN
    return value


def _merge_hidden(original: dict, update: dict) -> dict:
    declared = original.get("secret_headers")
    if _without_private_headers(update, declared) != update:
        raise HTTPException(422, "请通过凭据入口修改敏感请求头。")
    original = _without_private_headers(original, declared)
    result = dict(update)
    for key, old in original.items():
        if not isinstance(key, str) or _secret_key(key):
            result[key] = old
            continue
        new = update.get(key, _MISSING)
        if isinstance(old, dict) and (new is _MISSING or isinstance(new, dict)):
            merged = _merge_hidden(old, {} if new is _MISSING else new)
            if merged or new is not _MISSING:
                result[key] = merged
        elif _visible(old) != old:
            if new is not _MISSING and new is not None and new != "":
                raise HTTPException(422, "该参数包含已有凭据，请通过凭据入口修改。")
            result[key] = old
    return result


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
        except OSError:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _validate_url(value: Any, label: str, schemes=("http", "https")) -> None:
    try:
        parsed = urlsplit(value) if isinstance(value, str) else None
        if parsed and parsed.scheme in schemes and parsed.hostname:
            _ = parsed.port
            return
    except ValueError:
        pass
    raise HTTPException(422, f"{label}必须是有效地址，凭据请单独录入。")


def _validate_param_payload(plugin_type: str, params: dict) -> None:
    if _safe_http_params(plugin_type, params) != params:
        raise HTTPException(422, "请填写有效的公开请求头，敏感值请通过凭据入口录入。")
    try:
        raw = json.dumps(params, allow_nan=False)
        if len(raw.encode()) > 65536 or _visible(params) != params:
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(422, "参数过大、包含无效值或明文凭据。") from None


def _validate_params(req: ModuleInput, params: dict) -> None:
    if not req.enabled:
        return
    if req.type in {"website", "https_probe"}:
        _validate_url(params.get("url"), "监控 URL", ("https",) if req.type == "https_probe" else ("http", "https"))
    if req.type == "agency_demo":
        _validate_url(params.get("endpoint_url") or params.get("base_url"), "经营接口 URL")
    for selection in (params, params.get("proxy_check")):
        if not isinstance(selection, dict) or "expected_status" not in selection:
            continue
        value = selection["expected_status"]
        codes = [value] if type(value) is int else value
        if not isinstance(codes, list) or not codes or any(type(code) is not int or not 100 <= code <= 599 for code in codes):
            raise HTTPException(422, "预期状态码必须为 100 至 599 的整数。")
    if req.type == "server_node":
        probe = params.get("probe")
        if not isinstance(probe, dict):
            raise HTTPException(422, "请选择服务器采集方式。")
        if probe.get("source") == "ssh":
            if not isinstance(probe.get("ssh_alias"), str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", probe["ssh_alias"]):
                raise HTTPException(422, "请填写有效的 OpenSSH 别名或主机名。")
        else:
            _validate_url(probe.get("url"), "探针 URL")
        for key in ("tcp_check", "proxy_check"):
            check = params.get(key, {})
            if not isinstance(check, dict):
                raise HTTPException(422, "拨测配置必须为对象。")
            if check.get("enabled"):
                host, port = check.get("host"), check.get("port")
                if not isinstance(host, str) or not host.strip() or type(port) is not int or not 1 <= port <= 65535:
                    raise HTTPException(422, "拨测需要有效的主机和端口。")
                if key == "proxy_check":
                    if check.get("protocol", "http") not in {"http", "socks5", "socks5h"}:
                        raise HTTPException(422, "代理协议无效。")
                    _validate_url(check.get("test_url"), "代理测试地址")
    nested = [params] if req.type == "https_probe" else [
        params[key] for key in ("probe", "tcp_check", "proxy_check")
        if req.type == "server_node" and isinstance(params.get(key), dict) and params[key].get("enabled", True)
    ]
    for part in nested:
        limit = part.get("timeout_sec")
        if limit is not None and (type(limit) not in (int, float) or not 0 < limit < req.timeout_sec):
            raise HTTPException(422, "采集或拨测超时必须大于 0 且小于模块总超时。")


def external_plugin_dir(config: AppConfig) -> Path:
    return Path(os.environ.get("MONITOR_PLUGINS_DIR", "").strip() or config.base_dir / "plugins")


def create_setup_router(config: AppConfig, verify_token) -> APIRouter:
    router = APIRouter(prefix="/api/v1/setup", dependencies=[Depends(verify_token)])
    config_dir = config.config_dir or Path(os.environ.get("MONITOR_CONFIG_DIR", str(config.base_dir / "config")))
    modules_path = config_dir / "modules.yaml"
    plugins_dir = external_plugin_dir(config)
    lock = Lock()

    def read_modules() -> tuple[str, dict]:
        try:
            data = modules_path.read_bytes() if modules_path.exists() else b""
            document = yaml.safe_load(data) if data else {"modules": config.modules}
            if not isinstance(document, dict) or not isinstance(document.get("modules"), list):
                raise ValueError
            return hashlib.sha256(data).hexdigest(), document
        except (OSError, ValueError, yaml.YAMLError):
            raise HTTPException(409, "模块配置无法解析，请先修复 modules.yaml。") from None

    def list_files():
        for path in sorted(plugins_dir.glob("*.py")):
            if not FILE_NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                continue
            try:
                types = _ast_types(path.read_text(encoding="utf-8-sig")) if path.stat().st_size <= MAX_SOURCE else []
            except (OSError, SyntaxError, ValueError, RecursionError):
                types = []
            yield {"filename": path.name, "types": types}

    def path_for(filename: str) -> Path:
        if not FILE_NAME.fullmatch(filename) or filename.split(".", 1)[0].casefold() in {
            "con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10)),
        }:
            raise HTTPException(422, "文件名必须以字母开头，仅含字母、数字、下划线及 .py。")
        path = plugins_dir / filename
        if path.is_symlink():
            raise HTTPException(409, "不能通过管理界面修改链接文件。")
        return path

    def check_revision(expected: str, actual: str):
        if expected != actual:
            raise HTTPException(409, "配置已被修改，请刷新列表后重试。")

    def save(document: dict):
        try:
            _write_atomic(modules_path, yaml.safe_dump(document, allow_unicode=True, sort_keys=False).encode("utf-8"))
        except (OSError, yaml.YAMLError):
            raise HTTPException(500, "无法保存模块配置。") from None

    @router.get("")
    def read():
        with lock:
            revision, document = read_modules()
            try:
                modules = []
                for item in document["modules"]:
                    if isinstance(item, dict):
                        fields = {key: item[key] for key in MODULE_FIELDS if key in item}
                        if isinstance(fields.get("params"), dict):
                            fields["params"] = _safe_http_params(item.get("type"), fields["params"])
                        modules.append(_visible(fields))
            except RecursionError:
                raise HTTPException(409, "模块配置包含递归引用，请检查 modules.yaml。") from None
            return {
                "revision": revision,
                "modules": modules,
                "plugins": list(list_files()),
                "builtins": [
                    {"type": kind, "label": label, "category": category} for kind, (label, category) in BUILTINS.items()
                ],
            }

    @router.get("/demo/{plugin_type}")
    async def demo(plugin_type: str, category: ModuleCategory = ModuleCategory.CUSTOM):
        definition = BUILTINS.get(plugin_type)
        if definition is None:
            with lock:
                _, document = read_modules()
                configured = any(
                    isinstance(module, dict) and module.get("type") == plugin_type
                    for module in document["modules"]
                )
                if not configured and not any(plugin_type in file["types"] for file in list_files()):
                    raise HTTPException(404, "插件类型不存在。")
        elif definition[1]:
            category = ModuleCategory(definition[1])
        demo_class = {"demo_pricing": DemoPricingPlugin, "demo_finance": DemoFinancePlugin}.get(
            plugin_type, MockMonitorPlugin,
        )
        demo_kind = "custom" if category == ModuleCategory.CUSTOM and demo_class is MockMonitorPlugin else plugin_type
        demo_config = {"category": category.value, "params": {"demo_for": demo_kind}}
        demo_plugin = demo_class("plugin-demo", "演示数据", demo_config, None)
        return await demo_plugin.poll()

    @router.post("/plugins", status_code=201)
    def add_plugin(request: PluginInput):
        if not request.trusted:
            raise HTTPException(422, "请先确认该 Python 文件的来源。")
        try:
            source = request.source.encode("utf-8")
            if len(source) > MAX_SOURCE:
                raise ValueError
            types = _ast_types(request.source)
        except (ValueError, SyntaxError, RecursionError):
            raise HTTPException(422, "文件超出 256 KiB，或不是有效的 Python 源码。") from None
        if not types:
            raise HTTPException(422, "请在插件类上声明文字形式的 plugin_type。")
        with lock:
            path = path_for(request.filename)
            others = list(list_files())
            if path.exists() or any(item["filename"].casefold() == path.name.casefold() for item in others):
                raise HTTPException(409, "已有同名插件。")
            registered = set(BUILTINS).union(*(set(item["types"]) for item in others))
            if registered.intersection(types):
                raise HTTPException(409, "插件类型已存在。")
            try:
                _write_atomic(path, source)
            except OSError:
                raise HTTPException(500, "无法保存插件文件。") from None
            return {"filename": path.name, "types": types}

    @router.delete("/plugins/{filename}")
    def delete_plugin(filename: str):
        with lock:
            path = path_for(filename)
            target = next((item for item in list_files() if item["filename"].casefold() == filename.casefold()), None)
            if not target:
                raise HTTPException(404, "插件文件不存在。")
            _, document = read_modules()
            if any(isinstance(m, dict) and m.get("type") in target["types"] for m in document["modules"]):
                raise HTTPException(409, "仍有实例使用该插件，请先删除对应实例。")
            try:
                path.unlink()
            except OSError:
                raise HTTPException(500, "无法删除插件文件。") from None
            return {"ok": True}

    def put(req: ModuleInput, replace: bool):
        _validate_param_payload(req.type, req.params)
        with lock:
            revision, document = read_modules()
            check_revision(req.revision, revision)
            modules = document["modules"]
            found = [(i, m) for i, m in enumerate(modules) if isinstance(m, dict) and m.get("module_id") == req.module_id]
            if len(found) > 1 or bool(found) != replace:
                raise HTTPException(409, "实例 ID 已存在或已从配置中移除。")
            if req.type not in BUILTINS and not any(req.type in p["types"] for p in list_files()):
                if not found or found[0][1].get("type") != req.type or req.enabled:
                    raise HTTPException(422, "请先添加该插件文件。")
            required_category = BUILTINS.get(req.type, ("", None))[1]
            if required_category is not None and req.category != required_category:
                raise HTTPException(422, "监控分类与插件类型不匹配。")
            if not req.name.strip() or any(not IDENTIFIER.fullmatch(key) for key in req.export_metric_keys):
                raise HTTPException(422, "名称不能为空，导出指标键只能使用字母、数字、下划线和连字符。")
            if req.parent_server_id and (req.category != "website" or not any(
                isinstance(m, dict) and m.get("module_id") == req.parent_server_id and m.get("category") == "server"
                for m in modules
            )):
                raise HTTPException(422, "请选择现有的父服务器。")
            result = req.model_dump(mode="json", exclude={"revision"})
            result["name"] = req.name.strip()
            if result["parent_server_id"] is None:
                del result["parent_server_id"]
            if found:
                index, old = found[0]
                if old.get("type") != req.type:
                    raise HTTPException(409, "请添加新实例以更换插件类型。")
                existing_params = old.get("params")
                if existing_params is not None and not isinstance(existing_params, dict):
                    raise HTTPException(409, "已有模块参数不是对象，请检查 modules.yaml。")
                try:
                    result["params"] = _merge_hidden(_safe_http_params(req.type, existing_params or {}), req.params)
                except RecursionError:
                    raise HTTPException(409, "模块配置包含递归引用，请检查 modules.yaml。") from None
                _validate_params(req, result["params"])
                merged = {**old, **result}
                if req.parent_server_id is None:
                    merged.pop("parent_server_id", None)
                modules[index] = merged
            else:
                _validate_params(req, req.params)
                modules.append(result)
            save(document)
            return {"ok": True, "revision": read_modules()[0]}

    @router.post("/modules", status_code=201)
    def add_module(request: ModuleInput):
        return put(request, replace=False)

    @router.put("/modules/{module_id}")
    def update_module(module_id: str, request: ModuleInput):
        if module_id != request.module_id:
            raise HTTPException(422, "实例 ID 无法修改。")
        return put(request, replace=True)

    @router.delete("/modules/{module_id}")
    def delete_module(module_id: str, revision: str):
        with lock:
            actual, document = read_modules()
            check_revision(revision, actual)
            modules = document["modules"]
            remaining = [m for m in modules if not isinstance(m, dict) or m.get("module_id") != module_id]
            if len(modules) - len(remaining) != 1:
                raise HTTPException(409, "实例不存在或 ID 重复。")
            for module in remaining:
                if isinstance(module, dict) and module.get("parent_server_id") == module_id:
                    module.pop("parent_server_id")
            document["modules"] = remaining
            save(document)
            return {"ok": True, "revision": read_modules()[0]}

    return router
