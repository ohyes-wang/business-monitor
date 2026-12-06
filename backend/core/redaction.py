from __future__ import annotations

import json
import re
from typing import Any


_CRED_URL_RE = re.compile(r"(?i)\b((?:https?|socks5h?)://)([^:@/\s]+):([^@/\s]+)@")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_COOKIE_HDR_RE = re.compile(r"(?i)\b(Cookie|Set-Cookie)\s*:\s*[^\r\n]+")
_CREDENTIAL_HEADER = re.compile(
    r"(?:^|[-_])(?:auth(?:orization|entication)?|cookies?|tokens?|secrets?|password|passwd|"
    r"credentials?|api[-_]?key|session(?:[-_]?id)?|signature)(?:$|[-_])", re.I,
)


def public_yaml_headers(headers: dict[str, Any]) -> dict[str, str]:
    return {
        str(name).strip(): str(value) for name, value in headers.items()
        if not _CREDENTIAL_HEADER.search(str(name).strip())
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
