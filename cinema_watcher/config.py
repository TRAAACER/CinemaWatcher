from __future__ import annotations

import base64
import ctypes
import json
import os
import tempfile
from ctypes import wintypes
from pathlib import Path

from .models import AppConfig


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


if os.name == "nt":
    _crypt32 = ctypes.WinDLL("crypt32.dll", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    _crypt_protect_data = _crypt32.CryptProtectData
    _crypt_protect_data.argtypes = (
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    )
    _crypt_protect_data.restype = wintypes.BOOL
    _crypt_unprotect_data = _crypt32.CryptUnprotectData
    _crypt_unprotect_data.argtypes = (
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    )
    _crypt_unprotect_data.restype = wintypes.BOOL
    _local_free = _kernel32.LocalFree
    _local_free.argtypes = (wintypes.HLOCAL,)
    _local_free.restype = wintypes.HLOCAL


def _protect_text(value: str) -> str:
    if not value or os.name != "nt":
        return value
    raw = value.encode("utf-8")
    input_buffer = ctypes.create_string_buffer(raw)
    input_blob = _DataBlob(len(raw), ctypes.cast(input_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output_blob = _DataBlob()
    success = _crypt_protect_data(
        ctypes.byref(input_blob),
        "CinemaWatcher",
        None,
        None,
        None,
        0x01,
        ctypes.byref(output_blob),
    )
    if not success:
        error = ctypes.get_last_error()
        raise OSError(error, f"Windows 无法加密推送密钥：{ctypes.FormatError(error)}")
    try:
        encrypted = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        return "dpapi:" + base64.b64encode(encrypted).decode("ascii")
    finally:
        _local_free(ctypes.cast(output_blob.pbData, wintypes.HLOCAL))


def _unprotect_text(value: str) -> str:
    if not value.startswith("dpapi:"):
        return value
    if os.name != "nt":
        raise OSError("非 Windows 环境无法解密 DPAPI 密钥。")
    encrypted = base64.b64decode(value[6:])
    input_buffer = ctypes.create_string_buffer(encrypted)
    input_blob = _DataBlob(len(encrypted), ctypes.cast(input_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output_blob = _DataBlob()
    success = _crypt_unprotect_data(
        ctypes.byref(input_blob),
        None,
        None,
        None,
        None,
        0x01,
        ctypes.byref(output_blob),
    )
    if not success:
        error = ctypes.get_last_error()
        raise OSError(error, f"Windows 无法解密推送密钥：{ctypes.FormatError(error)}")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData).decode("utf-8")
    finally:
        _local_free(ctypes.cast(output_blob.pbData, wintypes.HLOCAL))


def _try_unprotect(value: object) -> tuple[str, str, str]:
    """Return (plaintext, preserved_ciphertext, error_message)."""
    text = str(value or "")
    if not text.startswith("dpapi:"):
        return text, "", ""
    try:
        return _unprotect_text(text), "", ""
    except (OSError, ValueError) as error:
        return "", text, str(error)


def data_dir() -> Path:
    override = os.environ.get("CINEMA_WATCHER_DATA_DIR")
    if override:
        root = Path(override)
    else:
        root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CinemaWatcher"
    root.mkdir(parents=True, exist_ok=True)
    return root


def config_path() -> Path:
    return data_dir() / "config.json"


def load_config() -> AppConfig:
    path = config_path()
    if not path.exists():
        config = AppConfig.default()
        save_config(config)
        return config
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("配置文件根节点必须是 JSON 对象")
        errors: list[str] = []
        preserved_token = ""
        preserved_webhook = ""
        notification = raw.get("notification")
        if isinstance(notification, dict):
            notification = dict(notification)
            token_plain, preserved_token, token_err = _try_unprotect(notification.get("token", ""))
            hook_plain, preserved_webhook, hook_err = _try_unprotect(notification.get("webhook_url", ""))
            notification["token"] = token_plain
            notification["webhook_url"] = hook_plain
            if token_err:
                errors.append(f"Token 解密失败：{token_err}")
            if hook_err:
                errors.append(f"Webhook 解密失败：{hook_err}")
            raw = dict(raw)
            raw["notification"] = notification
        config = AppConfig.from_dict(raw)
        config.notification.preserved_token_cipher = preserved_token
        config.notification.preserved_webhook_cipher = preserved_webhook
        config.notification.secret_load_error = "；".join(errors)
        return config
    except (OSError, ValueError, TypeError, KeyError):
        broken = path.with_suffix(".broken.json")
        try:
            path.replace(broken)
        except OSError:
            pass
        config = AppConfig.default()
        save_config(config)
        return config


def save_config(config: AppConfig) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = config.to_dict()
    notification = serialized["notification"]

    token_plain = str(notification.get("token", ""))
    if token_plain:
        notification["token"] = _protect_text(token_plain)
        config.notification.preserved_token_cipher = ""
    elif config.notification.preserved_token_cipher:
        # Preserve original ciphertext when DPAPI failed to decrypt and user did not enter a replacement
        notification["token"] = config.notification.preserved_token_cipher
    else:
        notification["token"] = ""

    webhook_plain = str(notification.get("webhook_url", ""))
    if webhook_plain:
        notification["webhook_url"] = _protect_text(webhook_plain)
        config.notification.preserved_webhook_cipher = ""
    elif config.notification.preserved_webhook_cipher:
        notification["webhook_url"] = config.notification.preserved_webhook_cipher
    else:
        notification["webhook_url"] = ""

    payload = json.dumps(serialized, ensure_ascii=False, indent=2).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix="config-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
