from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import platform
import tempfile
import threading
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken


class SecretStoreError(Exception):
    """加密凭证库基础异常。"""


class MasterKeyUnavailableError(SecretStoreError):
    """主密钥缺失或无法解密读取。"""


class SecretStoreCorruptedError(SecretStoreError):
    """密文库损坏或与当前主密钥不匹配。"""


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wt.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def dpapi_protect(data: bytes) -> bytes:
    """使用当前用户范围的 Windows DPAPI 加密数据。"""
    if platform.system().lower() != "windows":
        raise MasterKeyUnavailableError("DPAPI 仅支持 Windows 系统")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(data, len(data))
    in_blob = _DataBlob(len(data), in_buf)
    out_blob = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x01,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise MasterKeyUnavailableError("Windows DPAPI CryptProtectData 调用失败")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(data: bytes) -> bytes:
    """使用当前用户范围的 Windows DPAPI 解密数据。"""
    if platform.system().lower() != "windows":
        raise MasterKeyUnavailableError("DPAPI 仅支持 Windows 系统")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(data, len(data))
    in_blob = _DataBlob(len(data), in_buf)
    out_blob = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x01,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise MasterKeyUnavailableError("Windows DPAPI CryptUnprotectData 解密失败")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _validate_fernet_key(key_bytes: bytes) -> bytes:
    Fernet(key_bytes)
    return key_bytes


def _atomic_write_bytes(target_path: Path, payload: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target_path.parent),
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


class MasterKeyProvider(ABC):
    """Fernet 主密钥提供器抽象接口。"""

    @abstractmethod
    def iter_candidate_keys(self) -> list[tuple[str, bytes]]:
        """返回按优先级排列的候选主密钥列表 (source, key_bytes)。"""
        raise NotImplementedError

    @abstractmethod
    def create_key(self) -> bytes:
        """在首次创建密文库时生成并持久化主密钥。"""
        raise NotImplementedError

    def sync_verified_key(self, key_bytes: bytes, matched_source: str) -> None:
        """密文验证通过后同步备份主密钥（可选实现）。"""
        return None


class InMemoryMasterKeyProvider(MasterKeyProvider):
    """内存主密钥提供器（供自动化测试隔离使用，不触碰真实系统凭据）。"""

    def __init__(self, initial_key: Optional[bytes] = None) -> None:
        self._key: Optional[bytes] = _validate_fernet_key(initial_key) if initial_key else None
        self._lock = threading.Lock()

    def iter_candidate_keys(self) -> list[tuple[str, bytes]]:
        with self._lock:
            return [("memory", self._key)] if self._key is not None else []

    def create_key(self) -> bytes:
        with self._lock:
            if self._key is None:
                self._key = Fernet.generate_key()
            return self._key


def _dpapi_key_paths(explicit: Path | None) -> tuple[Path, tuple[Path, ...]]:
    root_value = os.environ.get("MONITOR_BASE_DIR", "").strip()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    default_root = Path(local_app) / "jkxt-public" if local_app else Path.home() / ".jkxt-public"
    root = Path(root_value) if root_value else default_root
    current = root / "data" / "master.dpapi"
    legacy = root / "master.dpapi"
    override = os.environ.get("MONITOR_DPAPI_PATH", "").strip()
    selected = explicit or (Path(override) if override else current)
    if selected != current:
        return selected, ()
    # Older standalone runs used the global legacy location even under a different data root.
    legacy_global = default_root / "master.dpapi"
    if not explicit and not override and legacy_global != legacy:
        return selected, (legacy, legacy_global)
    # The desktop automatically sets the current path and can still read its old sibling.
    return selected, (legacy,)


class SystemMasterKeyProvider(MasterKeyProvider):
    """系统级主密钥提供器：优先 Windows 凭据管理器，回退当前用户 DPAPI（保护同一把主密钥）。"""

    def __init__(
        self,
        service_name: Optional[str] = None,
        account_name: str = "fernet_master_key",
        dpapi_path: Optional[Path] = None,
        keyring_backend: Any = None,
        enable_dpapi: Optional[bool] = None,
    ) -> None:
        env_svc = os.environ.get("MONITOR_KEYRING_SERVICE", "").strip()
        self.service_name = service_name or env_svc or "jkxt-public"
        self.account_name = account_name
        self.dpapi_path, self._legacy_dpapi_paths = _dpapi_key_paths(dpapi_path)
        self._keyring_backend = keyring_backend
        self._enable_dpapi = (
            (platform.system().lower() == "windows") if enable_dpapi is None else enable_dpapi
        )
        self._lock = threading.Lock()

    def _get_keyring(self) -> Any:
        if self._keyring_backend is not None:
            return self._keyring_backend
        if platform.system().lower() == "windows":
            from keyring.backends.Windows import WinVaultKeyring

            return WinVaultKeyring()
        import keyring

        return keyring

    def _read_keyring_key(self) -> tuple[Optional[bytes], Optional[Exception]]:
        try:
            kr = self._get_keyring()
            raw = kr.get_password(self.service_name, self.account_name)
            if not raw:
                return None, None
            return _validate_fernet_key(raw.encode("ascii")), None
        except Exception as exc:
            return None, exc

    def _write_keyring_key(self, key_bytes: bytes) -> bool:
        try:
            kr = self._get_keyring()
            kr.set_password(self.service_name, self.account_name, key_bytes.decode("ascii"))
            return True
        except Exception:
            return False

    def _read_dpapi_key(self, path: Path) -> Optional[bytes]:
        if not self._enable_dpapi:
            return None
        try:
            protected = path.read_bytes()
            plain = dpapi_unprotect(protected)
            return _validate_fernet_key(plain)
        except Exception:
            return None

    def _write_dpapi_key(self, key_bytes: bytes) -> bool:
        if not self._enable_dpapi:
            return False
        try:
            protected = dpapi_protect(key_bytes)
            _atomic_write_bytes(self.dpapi_path, protected)
            return True
        except Exception:
            return False

    def iter_candidate_keys(self) -> list[tuple[str, bytes]]:
        with self._lock:
            candidates: list[tuple[str, bytes]] = []
            kr_key, _ = self._read_keyring_key()
            if kr_key is not None:
                candidates.append(("keyring", kr_key))

            current = self._read_dpapi_key(self.dpapi_path)
            if current is not None and current != kr_key:
                candidates.append(("dpapi", current))

            for path in self._legacy_dpapi_paths:
                old_key = self._read_dpapi_key(path)
                if old_key is not None and all(old_key != key for _, key in candidates):
                    candidates.append(("dpapi_legacy", old_key))
            return candidates

    def sync_verified_key(self, key_bytes: bytes, matched_source: str) -> None:
        with self._lock:
            if matched_source in {"keyring", "dpapi_legacy"} and self._enable_dpapi:
                existing_dpapi = self._read_dpapi_key(self.dpapi_path)
                if existing_dpapi != key_bytes:
                    self._write_dpapi_key(key_bytes)
            if matched_source in {"dpapi", "dpapi_legacy"}:
                kr_key, kr_err = self._read_keyring_key()
                if kr_err is None and kr_key != key_bytes:
                    self._write_keyring_key(key_bytes)

    def create_key(self) -> bytes:
        with self._lock:
            existing = self._read_keyring_key()[0] or self._read_dpapi_key(self.dpapi_path)
            if existing is not None:
                return existing
            new_key = Fernet.generate_key()
            kr_ok = self._write_keyring_key(new_key)
            dpapi_ok = self._write_dpapi_key(new_key)
            if not kr_ok and not dpapi_ok:
                raise MasterKeyUnavailableError("无法将新建主密钥写入系统凭据管理器或 DPAPI 存储")
            return new_key


class SecretStore:
    """本地加密凭证库（Fernet 对称加密 + 原子写入 + 防损坏覆盖保护）。"""

    def __init__(
        self,
        store_path: Path,
        key_provider: Optional[MasterKeyProvider] = None,
    ) -> None:
        self.store_path = store_path
        self.key_provider = key_provider or SystemMasterKeyProvider()
        self._lock = threading.RLock()

    def _load_all_locked(self) -> tuple[dict[str, dict[str, str]], Optional[bytes]]:
        try:
            raw = self.store_path.read_bytes()
        except FileNotFoundError:
            return {}, None
        if not raw.strip():
            raise SecretStoreCorruptedError("加密凭证库文件为空或已损坏")

        candidates = self.key_provider.iter_candidate_keys()
        if not candidates:
            raise MasterKeyUnavailableError("主密钥缺失或不可用")

        decrypted: Optional[bytes] = None
        matched_key: Optional[bytes] = None
        matched_source: Optional[str] = None
        for source, key in candidates:
            try:
                decrypted = Fernet(key).decrypt(raw)
                matched_key = key
                matched_source = source
                break
            except (InvalidToken, Exception):
                continue

        if decrypted is None or matched_key is None or matched_source is None:
            raise SecretStoreCorruptedError("加密凭证库校验失败：主密钥不匹配或密文已篡改")

        try:
            self.key_provider.sync_verified_key(matched_key, matched_source)
        except Exception:
            pass

        try:
            data = json.loads(decrypted.decode("utf-8"))
        except Exception as exc:
            raise SecretStoreCorruptedError("加密凭证库明文结构损坏") from exc

        if not isinstance(data, dict):
            raise SecretStoreCorruptedError("加密凭证库根节点格式非法")

        normalized: dict[str, dict[str, str]] = {}
        for mod_id, entries in data.items():
            if isinstance(mod_id, str) and isinstance(entries, dict):
                normalized[mod_id] = {
                    str(k): str(v) for k, v in entries.items() if isinstance(k, str)
                }
        return normalized, matched_key

    def _save_all_locked(self, data: dict[str, dict[str, str]], key: bytes) -> None:
        plain = json.dumps(data, ensure_ascii=False).encode("utf-8")
        token = Fernet(key).encrypt(plain)
        _atomic_write_bytes(self.store_path, token)

    def get_secret(self, module_id: str, key: str) -> Optional[str]:
        with self._lock:
            data, _ = self._load_all_locked()
            return data.get(module_id, {}).get(key)

    def has_secret(self, module_id: str, key: str) -> bool:
        val = self.get_secret(module_id, key)
        return val is not None and val != ""

    def set_secret(self, module_id: str, key: str, value: str) -> None:
        self.set_secrets(module_id, {key: value})

    def set_secrets(self, module_id: str, values: dict[str, str]) -> None:
        """将同一模块的相关凭据作为一次原子更新写入。"""
        with self._lock:
            data, existing_key = self._load_all_locked()
            master_key = self.key_provider.create_key() if existing_key is None else existing_key
            data.setdefault(module_id, {}).update(values)
            self._save_all_locked(data, master_key)

    def delete_secret(self, module_id: str, key: str) -> bool:
        with self._lock:
            if not self.store_path.exists():
                return False
            data, master_key = self._load_all_locked()
            if master_key is None:
                return False
            mod_entries = data.get(module_id)
            if not mod_entries or key not in mod_entries:
                return False
            del mod_entries[key]
            if not mod_entries:
                del data[module_id]
            self._save_all_locked(data, master_key)
            return True

    def list_secret_values(self, module_id: str) -> list[str]:
        """返回指定模块当前保存的所有敏感值（仅限内部脱敏清洗用，永不抛错）。"""
        with self._lock:
            try:
                data, _ = self._load_all_locked()
            except Exception:
                return []
            return [v for v in data.get(module_id, {}).values() if v]
