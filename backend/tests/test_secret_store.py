from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from backend.core.secret_store import (
    InMemoryMasterKeyProvider,
    MasterKeyUnavailableError,
    SecretStore,
    SecretStoreCorruptedError,
    SystemMasterKeyProvider,
    dpapi_protect,
    dpapi_unprotect,
)


class _FakeKeyringBackend:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}
        self.fail_get = False

    def get_password(self, service: str, account: str) -> str | None:
        if self.fail_get:
            raise RuntimeError("Simulated keyring outage")
        return self.data.get((service, account))

    def set_password(self, service: str, account: str, password: str) -> None:
        self.data[(service, account)] = password


def test_fernet_roundtrip_and_zero_plaintext_on_disk(tmp_path: Path) -> None:
    store_path = tmp_path / "secrets.enc"
    provider = InMemoryMasterKeyProvider()
    store = SecretStore(store_path=store_path, key_provider=provider)

    runtime_cookie = f"session_id={uuid.uuid4().hex}; token=secret_{uuid.uuid4().hex}"
    store.set_secret("agency_demo_01", "cookie", runtime_cookie)

    assert store.get_secret("agency_demo_01", "cookie") == runtime_cookie
    assert store.has_secret("agency_demo_01", "cookie") is True

    raw_bytes = store_path.read_bytes()
    assert runtime_cookie.encode("utf-8") not in raw_bytes
    assert b"agency_demo_01" not in raw_bytes


def test_cross_restart_unlock_and_keyring_to_dpapi_fallback(tmp_path: Path) -> None:
    store_path = tmp_path / "secrets.enc"
    dpapi_path = tmp_path / "master.dpapi"
    fake_kr = _FakeKeyringBackend()

    provider_1 = SystemMasterKeyProvider(
        service_name="test-svc",
        dpapi_path=dpapi_path,
        keyring_backend=fake_kr,
    )
    store_1 = SecretStore(store_path=store_path, key_provider=provider_1)
    secret_val = f"cookie_{uuid.uuid4().hex}"
    store_1.set_secret("agency_a", "cookie", secret_val)

    assert dpapi_path.exists()
    assert ("test-svc", "fernet_master_key") in fake_kr.data

    # 模拟重启 + Windows 凭据管理器故障：应通过 DPAPI 保护的同一把主密钥无缝解锁旧库
    fake_kr.fail_get = True
    provider_2 = SystemMasterKeyProvider(
        service_name="test-svc",
        dpapi_path=dpapi_path,
        keyring_backend=fake_kr,
    )
    store_2 = SecretStore(store_path=store_path, key_provider=provider_2)
    assert store_2.get_secret("agency_a", "cookie") == secret_val


def test_wrong_keyring_key_falls_back_to_valid_dpapi_and_repairs_keyring(tmp_path: Path) -> None:
    store_path = tmp_path / "secrets.enc"
    dpapi_path = tmp_path / "master.dpapi"
    fake_kr = _FakeKeyringBackend()

    provider_1 = SystemMasterKeyProvider(
        service_name="test-svc-2",
        dpapi_path=dpapi_path,
        keyring_backend=fake_kr,
    )
    store_1 = SecretStore(store_path=store_path, key_provider=provider_1)
    secret_val = f"cookie_{uuid.uuid4().hex}"
    store_1.set_secret("agency_a", "cookie", secret_val)
    good_key_str = fake_kr.data[("test-svc-2", "fernet_master_key")]

    # 将凭据管理器篡改为一把格式合法但错误的 Fernet 密钥，DPAPI 仍保有正确主密钥
    wrong_key_str = Fernet.generate_key().decode("ascii")
    assert wrong_key_str != good_key_str
    fake_kr.data[("test-svc-2", "fernet_master_key")] = wrong_key_str

    provider_2 = SystemMasterKeyProvider(
        service_name="test-svc-2",
        dpapi_path=dpapi_path,
        keyring_backend=fake_kr,
    )
    store_2 = SecretStore(store_path=store_path, key_provider=provider_2)
    assert store_2.get_secret("agency_a", "cookie") == secret_val
    # 解锁验证成功后自动修复凭据管理器中的错误密钥
    assert fake_kr.data[("test-svc-2", "fernet_master_key")] == good_key_str


def test_list_secret_values_never_raises_on_os_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_path = tmp_path / "secrets.enc"
    store = SecretStore(store_path=store_path, key_provider=InMemoryMasterKeyProvider())
    store.set_secret("m1", "cookie", "abc")

    def _boom(*args, **kwargs):
        raise PermissionError("Access denied")

    monkeypatch.setattr(Path, "read_bytes", _boom)
    assert store.list_secret_values("m1") == []


def test_existing_vault_preserved_on_missing_wrong_key_and_corruption(tmp_path: Path) -> None:
    store_path = tmp_path / "secrets.enc"
    key_1 = Fernet.generate_key()
    store_1 = SecretStore(store_path=store_path, key_provider=InMemoryMasterKeyProvider(key_1))
    store_1.set_secret("mod1", "cookie", "important-cookie-value")
    orig_bytes = store_path.read_bytes()

    # 1. 主密钥缺失：必须报错且保留原库字节不变
    store_missing = SecretStore(store_path=store_path, key_provider=InMemoryMasterKeyProvider(None))
    with pytest.raises(MasterKeyUnavailableError):
        store_missing.get_secret("mod1", "cookie")
    with pytest.raises(MasterKeyUnavailableError):
        store_missing.set_secret("mod1", "cookie", "overwrite-attempt")
    assert store_path.read_bytes() == orig_bytes

    # 2. 错误主密钥：必须报错且保留原库字节不变
    wrong_key = Fernet.generate_key()
    store_wrong = SecretStore(store_path=store_path, key_provider=InMemoryMasterKeyProvider(wrong_key))
    with pytest.raises(SecretStoreCorruptedError):
        store_wrong.get_secret("mod1", "cookie")
    with pytest.raises(SecretStoreCorruptedError):
        store_wrong.set_secret("mod1", "cookie", "overwrite-attempt")
    assert store_path.read_bytes() == orig_bytes

    # 3. 密文篡改损坏：必须报错且不覆盖原文件
    tampered = orig_bytes[:-4] + b"AAAA"
    store_path.write_bytes(tampered)
    with pytest.raises(SecretStoreCorruptedError):
        store_1.get_secret("mod1", "cookie")
    assert store_path.read_bytes() == tampered


def test_atomic_write_failure_preserves_original_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_path = tmp_path / "secrets.enc"
    provider = InMemoryMasterKeyProvider()
    store = SecretStore(store_path=store_path, key_provider=provider)
    store.set_secret("mod1", "cookie", "original-value")
    orig_bytes = store_path.read_bytes()

    def _boom_replace(src, dst) -> None:
        raise OSError("Simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom_replace)
    with pytest.raises(OSError):
        store.set_secret("mod1", "cookie", "new-value")

    assert store_path.read_bytes() == orig_bytes
    leftover_tmps = list(tmp_path.glob("*.tmp"))
    assert leftover_tmps == []


@pytest.mark.skipif(
    os.environ.get("RUN_REAL_WINCRED_TEST") != "1",
    reason="真实 Windows 凭据管理器测试需设置 RUN_REAL_WINCRED_TEST=1 单独启用",
)
def test_real_windows_credential_manager_and_dpapi_isolated(tmp_path: Path) -> None:
    from keyring.backends.Windows import WinVaultKeyring

    kr = WinVaultKeyring()

    # 测试 DPAPI 加解密往返
    plain = f"dpapi-secret-{uuid.uuid4().hex}".encode("utf-8")
    protected = dpapi_protect(plain)
    assert plain not in protected
    assert dpapi_unprotect(protected) == plain

    # 使用唯一测试服务名与临时 DPAPI 文件测试真实 WinVaultKeyring 读写、DPAPI 回退及清理
    isolated_service = f"proxy-ops-monitor-selftest-{uuid.uuid4().hex}"
    dpapi_path = tmp_path / "master.dpapi"
    store_path = tmp_path / "secrets.enc"

    provider = SystemMasterKeyProvider(
        service_name=isolated_service,
        dpapi_path=dpapi_path,
    )
    store = SecretStore(store_path=store_path, key_provider=provider)
    test_val = f"wincred-cookie-{uuid.uuid4().hex}"
    try:
        store.set_secret("agency_win", "cookie", test_val)
        stored_key = kr.get_password(isolated_service, "fernet_master_key")
        assert stored_key is not None
        assert dpapi_path.exists()

        reopened = SecretStore(store_path=store_path, key_provider=provider)
        assert reopened.get_secret("agency_win", "cookie") == test_val

        # 验证删除 WinVault 条目后仍可通过 DPAPI 回退解锁，并可同步恢复
        kr.delete_password(isolated_service, "fernet_master_key")
        assert kr.get_password(isolated_service, "fernet_master_key") is None
        fallback_reopened = SecretStore(store_path=store_path, key_provider=provider)
        assert fallback_reopened.get_secret("agency_win", "cookie") == test_val
    finally:
        cleanup_err: Exception | None = None
        try:
            if kr.get_password(isolated_service, "fernet_master_key") is not None:
                kr.delete_password(isolated_service, "fernet_master_key")
        except Exception as exc:
            cleanup_err = exc
        assert cleanup_err is None, f"清理 Windows 凭据测试条目失败: {cleanup_err}"
        assert (
            kr.get_password(isolated_service, "fernet_master_key") is None
        ), "Windows 凭据测试条目清理后仍残留"

def test_verified_legacy_dpapi_key_is_copied_to_the_shared_data_path(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("MONITOR_BASE_DIR", raising=False)
    monkeypatch.delenv("MONITOR_DPAPI_PATH", raising=False)
    root = tmp_path / "jkxt-public"
    legacy = root / "master.dpapi"
    active = root / "data" / "master.dpapi"
    vault = root / "data" / "secrets.enc"
    monkeypatch.setattr("backend.core.secret_store.dpapi_protect", lambda key: b"protected-fixture:" + key)
    monkeypatch.setattr(
        "backend.core.secret_store.dpapi_unprotect", lambda key: key.removeprefix(b"protected-fixture:"),
    )
    fake_kr = _FakeKeyringBackend()
    fake_kr.fail_get = True
    old_provider = SystemMasterKeyProvider(dpapi_path=legacy, keyring_backend=fake_kr, enable_dpapi=True)
    SecretStore(vault, old_provider).set_secret("fixture", "cookie", "credential-fixture")
    previous_ciphertext = vault.read_bytes()

    standalone = SystemMasterKeyProvider(keyring_backend=fake_kr, enable_dpapi=True)
    assert standalone.dpapi_path == active

    monkeypatch.setenv("MONITOR_BASE_DIR", str(root))
    monkeypatch.setenv("MONITOR_DPAPI_PATH", str(active))
    desktop = SystemMasterKeyProvider(keyring_backend=fake_kr, enable_dpapi=True)
    assert SecretStore(vault, desktop).get_secret("fixture", "cookie") == "credential-fixture"
    assert active.read_bytes() == legacy.read_bytes()
    assert vault.read_bytes() == previous_ciphertext

    monkeypatch.setenv("MONITOR_DPAPI_PATH", str(tmp_path / "other" / "master.dpapi"))
    isolated = SystemMasterKeyProvider(keyring_backend=fake_kr, enable_dpapi=True)
    assert isolated.iter_candidate_keys() == []
