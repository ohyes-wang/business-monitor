from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CredentialField:
    section: str
    legacy_key: str
    secret_key_field: str
    default_key: str
    label: str


PROBE_TOKEN = CredentialField("probe", "token", "token_secret_key", "probe_token", "探针 Token")
PROXY_PASSWORD = CredentialField("proxy_check", "password", "password_secret_key", "proxy_password", "代理密码")
CREDENTIAL_FIELDS = (PROBE_TOKEN, PROXY_PASSWORD)


def secret_key(section: dict[str, Any], field: CredentialField) -> tuple[str, bool]:
    if field.secret_key_field not in section:
        return field.default_key, False
    key = clean_secret(section[field.secret_key_field])
    if not key:
        raise ValueError("凭据引用不能为空")
    return key, True


def clean_secret(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("凭据必须是字符串")
    value = value.strip()
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError("凭据不能包含内部换行符或 NUL")
    return value
