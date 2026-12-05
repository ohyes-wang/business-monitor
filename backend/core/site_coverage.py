import re
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from backend.core.schema import ModuleSnapshot, ModuleStatus


_RESULT_KEY = re.compile(r"site_[a-z0-9_-]+_result")


def website_link_conflicts(module_configs: Iterable[dict[str, Any]]) -> set[str]:
    """Find independent probes that claim the same explicitly identified legacy check."""
    legacy: set[tuple[str, str]] = set()
    candidates: dict[tuple[str, str], list[str]] = defaultdict(list)
    for config in module_configs:
        if not isinstance(config, dict) or not config.get("enabled", True):
            continue
        module_id = config.get("module_id")
        params = config.get("params")
        if not isinstance(module_id, str) or not isinstance(params, dict):
            continue
        plugin_type = str(config.get("type", "")).strip()
        if plugin_type == "server_node":
            checks = params.get("site_checks")
            if isinstance(checks, list):
                legacy.update((module_id, str(site.get("id") or "").strip().lower())
                              for site in checks if isinstance(site, dict))
        elif plugin_type == "https_probe":
            parent = config.get("parent_server_id")
            site_id = params.get("legacy_site_id")
            if isinstance(parent, str) and isinstance(site_id, str) and parent.strip() and site_id.strip():
                candidates[(parent.strip(), site_id.strip().lower())].append(module_id)
    return {module_id for key, ids in candidates.items() if key in legacy or len(ids) > 1 for module_id in ids}


def server_site_coverage(snapshot: ModuleSnapshot | None, configured_ids: Iterable[str] | None) -> tuple[int, int]:
    """HTTPS checks run independently of SSH and count from configuration before the first poll."""
    results = {m.key: m.status for m in snapshot.detail.metrics if _RESULT_KEY.fullmatch(m.key)} if snapshot else {}
    keys = results.keys() if configured_ids is None else {f"site_{site}_result" for site in configured_ids}
    current = (snapshot and snapshot.status not in (ModuleStatus.STALE, ModuleStatus.AUTH_EXPIRED)
               and not (snapshot.summary.alert_fingerprint or "").startswith("poll_"))
    return (sum(results.get(key) == ModuleStatus.OK for key in keys) if current else 0, len(keys))
