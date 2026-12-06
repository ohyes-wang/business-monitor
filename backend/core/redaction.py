from __future__ import annotations

import json
import re
from base64 import b64decode
from typing import Any
from urllib.parse import parse_qsl, urlsplit


_CRED_URL_RE = re.compile(r"(?i)\b((?:https?|socks5h?)://)([^:@/\s]+):([^@/\s]+)@")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_COOKIE_HDR_RE = re.compile(r"(?i)\b(Cookie|Set-Cookie)\s*:\s*[^\r\n]+")
_CREDENTIAL_HEADER = re.compile(
    r"(?:^|_)(?:auth(?:orization|entication)?|cookies?|(?:access|refresh|auth|id)?_?tokens?|"
    r"secrets?|password|passwd|passphrase|pw|pwd|credentials?|(?:api|access|private|secret)?_?keys?|"
    r"session(?:_?id)?|csrf|xsrf|sig(?:nature)?)(?:$|_)"
)
_AUTH_HEADER_VALUE = re.compile(r"(?i)\b(?:bearer\s+\S+|(?:cookie|set-cookie|authorization)\s*:)")
_BASIC_HEADER = re.compile(r"(?i)\bbasic\s+\S+")
_BASIC_CREDENTIAL = re.compile(r"(?i)\bbasic\s+([A-Za-z0-9+/]+={0,2})(?![A-Za-z0-9+/=])")


def normalize_key(key: str) -> str:
    key = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)
    key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    return re.sub(r"[^a-z0-9]+", "_", key.casefold()).strip("_")


def _credential_name(name: str) -> bool:
    # HTTP 名称不区分大小写；同时识别 AuthToken 等驼峰写法和任意大小写的标准头名。
    return bool(_CREDENTIAL_HEADER.search(normalize_key(name)) or _CREDENTIAL_HEADER.search(normalize_key(name.casefold())))


def contains_private_url(value: str) -> bool:
    if "://" not in value:
        return False
    if _CRED_URL_RE.search(value):
        return True
    try:
        parsed = urlsplit(value)
        if parsed.username is not None or parsed.password is not None:
            return True
        fragment = parsed.fragment.rsplit("?", 1)[-1]
        for field in (parsed.query, fragment):
            for key, _ in parse_qsl(field, keep_blank_values=True):
                if _credential_name(key) or "policy" in normalize_key(key).split("_"):
                    return True
    except ValueError:
        return True
    return False


def contains_inline_credentials(value: str, *, header: bool = False) -> bool:
    if _AUTH_HEADER_VALUE.search(value) or contains_private_url(value):
        return True
    if header:
        return bool(_BASIC_HEADER.search(value))
    for match in _BASIC_CREDENTIAL.finditer(value):
        encoded = match[1]
        try:
            decoded = b64decode(encoded + "=" * (-len(encoded) % 4), validate=True)
        except ValueError:
            continue
        if b":" in decoded:
            return True
    return False


def nonsecret_header_fields(headers: dict, secret_headers: Any = ()) -> dict:
    declared = set()
    if isinstance(secret_headers, (list, tuple)):
        declared = {str(name).strip().casefold() for name in secret_headers}
    public = {}
    for name, value in headers.items():
        if not isinstance(name, str) or name.strip().casefold() in declared or _credential_name(name):
            continue
        if isinstance(value, str) and contains_inline_credentials(value, header=True):
            continue
        public[name] = value
    return public


def public_yaml_headers(headers: Any, secret_headers: Any = ()) -> dict[str, str]:
    if not isinstance(headers, dict):
        return {}
    return {
        name: str(value) for name, value in nonsecret_header_fields(headers, secret_headers).items()
        if re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
        and isinstance(value, (str, int, float, bool)) and "\r" not in str(value) and "\n" not in str(value)
    }


def redact_legacy_website_alert(text: str | None) -> str | None:
    if text:
        if text.startswith("响应体缺失关键词「"):
            return "响应体缺少配置的关键词"
        for label in ("SSL 证书检查超时", "SSL 证书校验失败", "TLS 握手异常", "SSL 证书读取失败"):
            if text.startswith(label + "（") or "；" + label + "（" in text:
                return label
    return text


def _expand_secret_tokens(secrets: list[str] | None) -> list[str]:
    """展开复合 Cookie 和JSON 凭据中可能单独出现的值。"""
    expanded: list[str] = []
    seen: set[str] = set()
    for sec in secrets or []:
        if not sec:
            continue
        if len(sec) >= 2 and sec not in seen:
            seen.add(sec)
            expanded.append(sec)
        if sec.lstrip().startswith("{"):
            try:
                session = json.loads(sec)
            except (ValueError, RecursionError):
                session = None
            if isinstance(session, dict) and session.keys() == {"authorization", "device_id"}:
                authorization, device_id = session["authorization"], session["device_id"]
                if (
                    isinstance(authorization, str)
                    and _BEARER_RE.fullmatch(authorization)
                    and isinstance(device_id, str)
                ):
                    for part in (authorization.split(maxsplit=1)[1], device_id):
                        if part and part not in seen:
                            seen.add(part)
                            expanded.append(part)
                    continue
        if ";" in sec or "=" in sec:
            for part in sec.split(";"):
                piece = part.strip()
                if len(piece) >= 4 and piece not in seen:
                    seen.add(piece)
                    expanded.append(piece)
                if "=" in piece:
                    _, val = piece.split("=", 1)
                    val_s = val.strip()
                    if len(val_s) >= 4 and val_s not in seen:
                        seen.add(val_s)
                        expanded.append(val_s)
    expanded.sort(key=len, reverse=True)
    return expanded


def sanitize_agency_text(text: str, secrets: list[str] | None = None) -> str:
    """清洗文本中的 Cookie、复合会话子值、Bearer Token、代理账密及已存凭据值。"""
    cleaned = text
    # 先遮盖完整 JSON，避免 Bearer 正则改变原文后，整份凭据无法匹配。
    for sec in secrets or []:
        if sec and sec.lstrip().startswith("{"):
            cleaned = cleaned.replace(sec, "***")
    cleaned = _CRED_URL_RE.sub(r"\1***:***@", cleaned)
    cleaned = _BEARER_RE.sub("Bearer ***", cleaned)
    cleaned = _COOKIE_HDR_RE.sub(r"\1: ***", cleaned)
    for sec in _expand_secret_tokens(secrets):
        cleaned = cleaned.replace(sec, "***")
    return cleaned
