from __future__ import annotations

import copy
import importlib
import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx
import pytest
import yaml

from backend.core.scheduler import MonitorScheduler
from backend.core.schema import ActionInputType, ModuleSnapshot, ModuleStatus
from backend.core.secret_store import InMemoryMasterKeyProvider, SecretStore, SecretStoreCorruptedError
from backend.core.storage import AsyncStorage
from backend.core.ws_hub import WebSocketHub
from backend.plugins.server_node import ServerNodePlugin


MODULE_ID = "server_secrets_test"
OLD_TOKEN = "test-legacy-probe-token-41"
OLD_PASSWORD = "test-legacy-proxy-pw-@24!"
STORED_TOKEN = "test-encrypted-probe-token-75"
STORED_PASSWORD = "test-encrypted-proxy-pw-@98!"


def _config(*, legacy: bool = True, strict: bool = False) -> dict[str, Any]:
    probe = {"url": "https://probe.example.invalid/metrics"}
    proxy = {
        "enabled": True,
        "host": "proxy.example.invalid",
        "port": 1080,
        "username": "probe-agent",
        "test_url": "https://echo.example.invalid/",
    }
    if legacy:
        probe["token"] = OLD_TOKEN
        proxy["password"] = OLD_PASSWORD
    return {
        "module_id": MODULE_ID,
        "type": "server_node",
        "category": "server",
        "enabled": True,
        "params": {"strict_secrets": strict, "probe": probe, "proxy_check": proxy},
    }


def _plugin(config: dict[str, Any], store: SecretStore) -> ServerNodePlugin:
    return ServerNodePlugin(MODULE_ID, "服务器凭据测试", config, store)


@pytest.fixture
def store(tmp_path: Path) -> SecretStore:
    return SecretStore(tmp_path / "isolated.enc", InMemoryMasterKeyProvider())


class _Network:
    def __init__(self) -> None:
        self.calls: dict[str, list[str | None]] = {"probe": [], "proxy": []}
        self.probe_response: dict[str, Any] = {"cpu_percent": 12.0}
        self.proxy_error: str | None = None


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> _Network:
    mocked = _Network()
    real_client = httpx.AsyncClient

    def make_client(**kwargs: Any) -> httpx.AsyncClient:
        proxy_url = kwargs.pop("proxy", None)

        def handle(request: httpx.Request) -> httpx.Response:
            if proxy_url is None:
                mocked.calls["probe"].append(request.headers.get("Authorization"))
                return httpx.Response(200, json=mocked.probe_response)
            password = urlsplit(str(proxy_url)).password
            mocked.calls["proxy"].append(unquote(password) if password is not None else None)
            if mocked.proxy_error:
                raise httpx.ProxyError(mocked.proxy_error)
            return httpx.Response(204)

        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    return mocked


def _assert_redacted(text: str, *secrets: str) -> None:
    for secret in secrets:
        assert secret not in text
        assert quote(secret, safe="") not in text


@pytest.mark.asyncio
async def test_encrypted_values_win_and_plaintext_residue_is_visible(
    store: SecretStore, network: _Network, caplog: pytest.LogCaptureFixture,
) -> None:
    store.set_secrets(MODULE_ID, {"probe_token": STORED_TOKEN, "proxy_password": STORED_PASSWORD})
    encrypted = store.store_path.read_bytes()
    with caplog.at_level(logging.WARNING):
        snapshot = ModuleSnapshot.model_validate(await _plugin(_config(strict=True), store).poll())

    assert snapshot.status == ModuleStatus.OK
    assert network.calls == {"probe": [f"Bearer {STORED_TOKEN}"], "proxy": [STORED_PASSWORD]}
    assert any(record.levelno == logging.WARNING and "明文" in record.message for record in caplog.records)
    assert "明文" in snapshot.model_dump_json()
    assert store.store_path.read_bytes() == encrypted
    _assert_redacted(snapshot.model_dump_json() + caplog.text, OLD_TOKEN, OLD_PASSWORD, STORED_TOKEN, STORED_PASSWORD)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_vault", [False, True])
async def test_transition_reads_plaintext_on_miss_without_writing(
    store: SecretStore, network: _Network, caplog: pytest.LogCaptureFixture, existing_vault: bool,
) -> None:
    if existing_vault:
        store.set_secret("unrelated_module", "cookie", "do-not-change")
    before = store.store_path.read_bytes() if existing_vault else None
    config = _config()
    original = copy.deepcopy(config)
    with caplog.at_level(logging.WARNING):
        snapshot = ModuleSnapshot.model_validate(await _plugin(config, store).poll())

    assert snapshot.status == ModuleStatus.OK
    assert network.calls == {"probe": [f"Bearer {OLD_TOKEN}"], "proxy": [OLD_PASSWORD]}
    assert any(record.levelno == logging.WARNING and "明文" in record.message for record in caplog.records)
    assert config == original
    if existing_vault:
        assert store.store_path.read_bytes() == before
    else:
        assert not store.store_path.exists()
    _assert_redacted(snapshot.model_dump_json() + caplog.text, OLD_TOKEN, OLD_PASSWORD)


@pytest.mark.asyncio
async def test_strict_mode_does_not_send_legacy_credentials(store: SecretStore, network: _Network) -> None:
    snapshot = ModuleSnapshot.model_validate(await _plugin(_config(strict=True), store).poll())

    assert snapshot.status == ModuleStatus.ERROR
    assert "迁移" in snapshot.model_dump_json()
    assert network.calls == {"probe": [], "proxy": []}
    assert not store.store_path.exists()
    _assert_redacted(snapshot.model_dump_json(), OLD_TOKEN, OLD_PASSWORD)


@pytest.mark.asyncio
async def test_explicit_references_lock_to_the_chosen_keys(store: SecretStore, network: _Network) -> None:
    store.set_secrets(MODULE_ID, {"probe_token": STORED_TOKEN, "proxy_password": STORED_PASSWORD})
    config = _config()
    config["params"]["probe"]["token_secret_key"] = "custom_probe"
    config["params"]["proxy_check"]["password_secret_key"] = "custom_proxy"
    plugin = _plugin(config, store)
    snapshot = ModuleSnapshot.model_validate(await plugin.poll())

    assert snapshot.status == ModuleStatus.ERROR
    assert network.calls == {"probe": [], "proxy": []}

    store.set_secrets(MODULE_ID, {"custom_probe": "override-token-100", "custom_proxy": "override-password-100"})
    recovered = ModuleSnapshot.model_validate(await plugin.poll())
    assert recovered.status == ModuleStatus.OK
    assert network.calls == {"probe": ["Bearer override-token-100"], "proxy": ["override-password-100"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_type", [PermissionError, SecretStoreCorruptedError])
async def test_read_failure_fails_closed_and_never_attempts_network(
    store: SecretStore, network: _Network, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch, exc_type: type[Exception],
) -> None:
    store.set_secrets(MODULE_ID, {"probe_token": STORED_TOKEN, "proxy_password": STORED_PASSWORD})
    encrypted = store.store_path.read_bytes()

    def failing_read(module_id: str, key: str) -> str:
        assert module_id == MODULE_ID
        assert key in {"probe_token", "proxy_password"}
        raise exc_type(f"test exception echoes {OLD_TOKEN} {OLD_PASSWORD} {STORED_TOKEN} {STORED_PASSWORD}")

    monkeypatch.setattr(store, "get_secret", failing_read)
    with caplog.at_level(logging.WARNING):
        snapshot = ModuleSnapshot.model_validate(await _plugin(_config(), store).poll())

    assert snapshot.status == ModuleStatus.ERROR
    assert network.calls == {"probe": [], "proxy": []}
    assert store.store_path.read_bytes() == encrypted
    _assert_redacted(snapshot.model_dump_json() + caplog.text, OLD_TOKEN, OLD_PASSWORD, STORED_TOKEN, STORED_PASSWORD)


@pytest.mark.asyncio
async def test_unreadable_vault_is_not_treated_as_absent(
    store: SecretStore, network: _Network, monkeypatch: pytest.MonkeyPatch,
) -> None:
    exists, read_bytes = Path.exists, Path.read_bytes

    def inaccessible_exists(path: Path) -> bool:
        return False if path == store.store_path else exists(path)

    def inaccessible_read(path: Path) -> bytes:
        if path == store.store_path:
            raise PermissionError("simulated inaccessible vault")
        return read_bytes(path)

    monkeypatch.setattr(Path, "exists", inaccessible_exists)
    monkeypatch.setattr(Path, "read_bytes", inaccessible_read)
    snapshot = ModuleSnapshot.model_validate(await _plugin(_config(), store).poll())

    assert snapshot.status == ModuleStatus.ERROR
    assert snapshot.summary.alert_fingerprint == "server_secret_store_unavailable"
    assert network.calls == {"probe": [], "proxy": []}


@pytest.mark.asyncio
async def test_blank_encrypted_value_is_not_a_missing_key(store: SecretStore, network: _Network) -> None:
    store.set_secrets(MODULE_ID, {"probe_token": "   ", "proxy_password": STORED_PASSWORD})
    snapshot = ModuleSnapshot.model_validate(await _plugin(_config(), store).poll())

    assert snapshot.status == ModuleStatus.ERROR
    assert network.calls["probe"] == []


@pytest.mark.asyncio
async def test_read_failure_blocks_fallback_of_other_channel(
    store: SecretStore, network: _Network, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def mixed_read(module_id: str, key: str) -> str | None:
        assert module_id == MODULE_ID
        if key == "proxy_password":
            raise SecretStoreCorruptedError("simulated per-key failure")
        return None

    monkeypatch.setattr(store, "get_secret", mixed_read)
    snapshot = ModuleSnapshot.model_validate(await _plugin(_config(), store).poll())

    assert snapshot.status == ModuleStatus.ERROR
    assert network.calls == {"probe": [], "proxy": []}


@pytest.mark.asyncio
async def test_no_credentials_keeps_unauthenticated_checks_working(store: SecretStore, network: _Network) -> None:
    config = _config(legacy=False, strict=True)
    del config["params"]["proxy_check"]["username"]
    snapshot = ModuleSnapshot.model_validate(await _plugin(config, store).poll())

    assert snapshot.status == ModuleStatus.OK
    assert network.calls == {"probe": [None], "proxy": [None]}


@pytest.mark.asyncio
async def test_actions_use_masked_inputs_and_refresh_single_module(
    store: SecretStore, network: _Network, tmp_path: Path,
) -> None:
    store.set_secrets(MODULE_ID, {"probe_token": STORED_TOKEN, "reference_password": STORED_PASSWORD})
    config = _config(legacy=False)
    config["params"]["proxy_check"]["password_secret_key"] = "reference_password"
    plugin = _plugin(config, store)
    snapshot = ModuleSnapshot.model_validate(await plugin.poll())
    actions = {action.id: action.input_type for action in snapshot.actions}
    assert actions["update_probe_token"] == ActionInputType.TEXT_SECRET
    assert actions["update_proxy_password"] == ActionInputType.TEXT_SECRET

    storage = AsyncStorage(tmp_path / "action.db")
    await storage.init()
    try:
        scheduler = MonitorScheduler([plugin], storage, WebSocketHub(), secret_store=store)
        response = await scheduler.execute_action(MODULE_ID, "update_server_credentials", {
            "probe_token": " \r\n replacement-token-543 \n ", "proxy_password": " \n ",
        })
        assert response["ok"] is True
        assert store.get_secret(MODULE_ID, "probe_token") == "replacement-token-543"
        assert store.get_secret(MODULE_ID, "reference_password") == STORED_PASSWORD
        assert network.calls["probe"] == [f"Bearer {STORED_TOKEN}", "Bearer replacement-token-543"]
        assert network.calls["proxy"] == [STORED_PASSWORD, STORED_PASSWORD]

        response = await scheduler.execute_action(MODULE_ID, "update_proxy_password", {"value": " replacement-pw-321  \n"})
        assert response["ok"] is True
        assert store.get_secret(MODULE_ID, "reference_password") == "replacement-pw-321"
        assert store.get_secret(MODULE_ID, "probe_token") == "replacement-token-543"
        assert network.calls["proxy"][-1] == "replacement-pw-321"
        assert store.get_secret(MODULE_ID, "proxy_password") is None

        invalid = await scheduler.execute_action(MODULE_ID, "update_server_credentials", {
            "probe_token": "invalid-token\ninjected-line", "proxy_password": "should-not-write",
        })
        assert invalid["ok"] is False
        assert store.get_secret(MODULE_ID, "probe_token") == "replacement-token-543"
        assert store.get_secret(MODULE_ID, "reference_password") == "replacement-pw-321"
        _assert_redacted(str(response) + str(invalid), "replacement-pw-321", "should-not-write", "invalid-token")
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_snapshots_logs_and_persisted_metrics_redact_probe_echoes(
    store: SecretStore, network: _Network, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    store.set_secrets(MODULE_ID, {"probe_token": STORED_TOKEN, "proxy_password": STORED_PASSWORD})
    network.probe_response["services"] = {"example-worker": True, f"echo-{STORED_TOKEN}": False}
    network.proxy_error = f"Proxy authentication failure {OLD_TOKEN} {STORED_PASSWORD} {quote(STORED_PASSWORD, safe='')}"
    storage_path = tmp_path / "test-history.db"
    storage = AsyncStorage(storage_path)
    await storage.init()
    try:
        plugin = _plugin(_config(), store)
        scheduler = MonitorScheduler([plugin], storage, WebSocketHub(), secret_store=store)
        snapshot = await scheduler.trigger_poll(MODULE_ID)
        assert snapshot is not None and snapshot.status == ModuleStatus.ERROR
        assert await storage.query_history(MODULE_ID, "svc_example-worker")
    finally:
        await storage.close()

    _assert_redacted(snapshot.model_dump_json() + caplog.text, OLD_TOKEN, OLD_PASSWORD, STORED_TOKEN, STORED_PASSWORD)
    _assert_redacted(storage_path.read_bytes().decode("utf-8", errors="ignore"), OLD_TOKEN, OLD_PASSWORD, STORED_TOKEN, STORED_PASSWORD)


@pytest.fixture
def migration(
    tmp_path: Path, store: SecretStore, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Path, list[str], dict[str, Any]]:
    script = importlib.import_module("scripts.migrate_server_secrets")
    monkeypatch.setattr(script, "SystemMasterKeyProvider", lambda: store.key_provider)
    config_path = tmp_path / "modules.yaml"
    original = {
        "modules": [_config(), {"module_id": "other", "type": "mock_server", "params": {"interval": 3}}],
        "extra": {"kept": "value"},
    }
    original["modules"][0]["params"]["proxy_check"]["password_secret_key"] = "chosen_password"
    config_path.write_text(yaml.safe_dump(original, sort_keys=False), encoding="utf-8")
    args = ["--config", str(config_path), "--secrets-path", str(store.store_path)]
    return script, config_path, args, original


@pytest.mark.parametrize("flags", [[], ["--dry-run"]], ids=["default", "explicit"])
def test_migration_dry_run_only_prints_masked_plan(
    migration: tuple[Any, Path, list[str], dict[str, Any]], store: SecretStore, capsys: pytest.CaptureFixture[str], flags: list[str],
) -> None:
    script, config_path, args, _ = migration
    original = config_path.read_bytes()

    assert script.main([*args, *flags]) == 0

    log = capsys.readouterr()
    assert "probe_token" in log.out
    assert "chosen_password" in log.out
    assert MODULE_ID in log.out
    assert "***" in log.out
    _assert_redacted(log.out + log.err, OLD_TOKEN, OLD_PASSWORD)
    assert not store.store_path.exists()
    assert config_path.read_bytes() == original
    assert not list(config_path.parent.glob("modules.yaml.bak.*"))


def test_migration_apply_backs_up_cleans_and_can_repeat(
    migration: tuple[Any, Path, list[str], dict[str, Any]], store: SecretStore, capsys: pytest.CaptureFixture[str],
) -> None:
    script, config_path, args, original = migration
    before = config_path.read_bytes()

    assert script.main([*args, "--apply"]) == 0
    backups = list(config_path.parent.glob("modules.yaml.bak.*"))
    assert len(backups) == 1 and backups[0].read_bytes() == before
    assert store.get_secret(MODULE_ID, "probe_token") == OLD_TOKEN
    assert store.get_secret(MODULE_ID, "chosen_password") == OLD_PASSWORD
    _assert_redacted(config_path.read_text(encoding="utf-8"), OLD_TOKEN, OLD_PASSWORD)
    expected = copy.deepcopy(original)
    del expected["modules"][0]["params"]["probe"]["token"]
    expected["modules"][0]["params"]["probe"]["token_secret_key"] = "probe_token"
    del expected["modules"][0]["params"]["proxy_check"]["password"]
    assert yaml.safe_load(config_path.read_text(encoding="utf-8")) == expected

    config_bytes = config_path.read_bytes()
    cipher_bytes = store.store_path.read_bytes()
    assert script.main([*args, "--apply"]) == 0
    assert config_path.read_bytes() == config_bytes
    assert store.store_path.read_bytes() == cipher_bytes
    assert list(config_path.parent.glob("modules.yaml.bak.*")) == backups
    output = capsys.readouterr()
    _assert_redacted(output.out + output.err, OLD_TOKEN, OLD_PASSWORD)


def test_migration_uses_runtime_path_overrides(
    migration: tuple[Any, Path, list[str], dict[str, Any]], store: SecretStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, config_path, _, _ = migration
    monkeypatch.setenv("MONITOR_BASE_DIR", str(config_path.parent / "runtime"))
    monkeypatch.setenv("MONITOR_CONFIG_DIR", str(config_path.parent))
    monkeypatch.setenv("MONITOR_SECRETS_PATH", str(store.store_path))

    assert script.main(["--apply"]) == 0
    assert store.get_secret(MODULE_ID, "probe_token") == OLD_TOKEN
    assert not (config_path.parent / "runtime").exists()


def test_migration_reports_conflict_until_overwrite_is_explicit(
    migration: tuple[Any, Path, list[str], dict[str, Any]], store: SecretStore, capsys: pytest.CaptureFixture[str],
) -> None:
    script, config_path, args, _ = migration
    store.set_secret(MODULE_ID, "probe_token", STORED_TOKEN)

    assert script.main([*args, "--apply"]) != 0
    assert store.get_secret(MODULE_ID, "probe_token") == STORED_TOKEN
    assert store.get_secret(MODULE_ID, "chosen_password") == OLD_PASSWORD
    assert yaml.safe_load(config_path.read_text(encoding="utf-8"))["modules"][0]["params"]["probe"]["token"] == OLD_TOKEN

    assert script.main([*args, "--apply", "--overwrite"]) == 0
    assert store.get_secret(MODULE_ID, "probe_token") == OLD_TOKEN
    _assert_redacted(config_path.read_text(encoding="utf-8"), OLD_TOKEN, OLD_PASSWORD)
    output = capsys.readouterr()
    assert "--overwrite" in output.out + output.err
    _assert_redacted(output.out + output.err, OLD_TOKEN, OLD_PASSWORD, STORED_TOKEN)


def test_migration_never_cleans_config_after_failed_readback(
    migration: tuple[Any, Path, list[str], dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, config_path, args, _ = migration
    read_secret = SecretStore.get_secret
    original = config_path.read_bytes()

    def mismatched_readback(self: SecretStore, module_id: str, key: str) -> str | None:
        value = read_secret(self, module_id, key)
        return "mismatched-test-value" if value is not None else None

    monkeypatch.setattr(SecretStore, "get_secret", mismatched_readback)

    assert script.main([*args, "--apply"]) != 0
    assert config_path.read_bytes() == original
