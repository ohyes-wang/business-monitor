from __future__ import annotations

import math
from typing import Any

import httpx

from backend.plugins.agency_base import (
    AgencyAuthExpiredError,
    AgencyPollData,
    BaseAgencyPlugin,
)


def _parse_required_float(payload: dict[str, Any], key: str) -> float:
    if key not in payload or payload[key] is None or isinstance(payload[key], bool):
        raise ValueError(f"Missing or invalid required float field: {key}")
    val = float(payload[key])
    if not math.isfinite(val):
        raise ValueError(f"Non-finite float field: {key}")
    return val


def _parse_required_int(payload: dict[str, Any], key: str) -> int:
    if key not in payload or payload[key] is None or isinstance(payload[key], bool):
        raise ValueError(f"Missing or invalid required int field: {key}")
    raw = payload[key]
    if isinstance(raw, float) and not raw.is_integer():
        raise ValueError(f"Non-integer value for field: {key}")
    val = int(raw)
    if val < 0:
        raise ValueError(f"Negative integer for field: {key}")
    return val


class DemoAgencyPlugin(BaseAgencyPlugin):
    """Phase 4 标准参考代理商后台适配器插件。"""

    plugin_type = "agency_demo"

    async def fetch_agency_data(self, client: httpx.AsyncClient, cookie: str) -> AgencyPollData:
        endpoint = str(self.params.get("endpoint_url", "")).strip()
        if not endpoint:
            base_url = str(self.params.get("base_url", "")).strip().rstrip("/")
            if not base_url:
                raise ValueError("Missing params.endpoint_url or params.base_url")
            endpoint = f"{base_url}/api/overview"

        headers = self._build_request_headers(cookie)
        resp = await client.get(endpoint, headers=headers)

        json_data: Any = None
        if resp.status_code == 200:
            try:
                json_data = resp.json()
            except Exception:
                json_data = None

        auth_msg = self.detect_auth_expired(resp, json_data)
        if auth_msg:
            raise AgencyAuthExpiredError(auth_msg)

        if resp.status_code != 200:
            raise RuntimeError(f"Unexpected HTTP status: {resp.status_code}")

        if not isinstance(json_data, dict):
            raise ValueError("Agency overview response is not valid JSON object")

        # 严格校验业务成功标识（拒绝布尔 code 及非 True 的 ok/success）
        success_codes = set(self.params.get("success_codes") or [0, 200])
        if "code" in json_data:
            code_val = json_data["code"]
            if isinstance(code_val, bool) or code_val not in success_codes:
                raise RuntimeError(f"Agency business error code: {code_val}")
        if "ok" in json_data and json_data["ok"] is not True:
            raise RuntimeError("Agency business response ok is not true")
        if "success" in json_data and json_data["success"] is not True:
            raise RuntimeError("Agency business response success is not true")

        payload = json_data.get("data") if isinstance(json_data.get("data"), dict) else json_data
        balance = _parse_required_float(payload, "balance")
        orders_today = _parse_required_int(payload, "orders_today")
        pending_tickets = _parse_required_int(payload, "pending_tickets")

        return AgencyPollData(
            balance=balance,
            orders_today=orders_today,
            pending_tickets=pending_tickets,
        )
