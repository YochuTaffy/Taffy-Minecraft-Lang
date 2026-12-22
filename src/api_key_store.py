"""Optional permanent API-key storage backed by Windows Credential Manager.

The saved key is stored as a generic Windows credential for the current user
(``CRED_TYPE_GENERIC`` / ``CRED_PERSIST_LOCAL_MACHINE``).  There is no
plaintext file fallback: if Windows Credential Manager is unavailable the GUI
keeps the "仅本次使用" mode and explains the situation to the player.

Only the standard library is used.  All Windows API loading happens inside
``_load_advapi32`` and the ``CREDENTIALW`` definition is guarded by
``sys.platform == "win32"`` so importing this module on Linux/macOS is safe.
The three wrapper functions ``_cred_write`` / ``_cred_read`` /
``_cred_delete`` are the stable seam for tests; no test needs to patch a
PyDLL function object directly.
"""

from __future__ import annotations

import ctypes
import sys
from typing import Any

CREDENTIAL_TARGET = "MC_LANG_PACKER_DEEPSEEK_API_KEY"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168

# Keep the exact Win32 field order/types.  ctypes' default alignment matches
# the native 32/64-bit layouts (80 bytes on 64-bit Windows).
if sys.platform == "win32":  # pragma: no cover - guarded for non-Windows import
    from ctypes import wintypes

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]
else:  # pragma: no cover - non-Windows test/import environments
    CREDENTIALW = None  # type: ignore[assignment,misc]
    wintypes = None  # type: ignore[assignment]


class CredentialError(RuntimeError):
    """A Credential Manager operation failed (never contains the key value)."""

    def __init__(
        self,
        message: str,
        *,
        winerror: int | None = None,
        operation: str = "credential",
    ) -> None:
        super().__init__(message)
        self.winerror = winerror
        self.operation = operation


class CredentialUnavailableError(CredentialError):
    """Windows Credential Manager is not available on this system/session."""


def _last_error() -> int:
    try:
        return int(ctypes.get_last_error())
    except Exception:  # pragma: no cover - defensive for exotic ctypes builds
        return 0


def _load_advapi32() -> Any:
    """Load and configure advapi32 lazily; guarded for non-Windows platforms."""

    if sys.platform != "win32":
        raise CredentialUnavailableError(
            "Windows Credential Manager is only available on Windows",
            operation="load",
        )
    try:
        dll = ctypes.WinDLL("advapi32", use_last_error=True)
    except OSError as exc:
        raise CredentialUnavailableError(
            f"无法加载 Windows 凭据管理器 advapi32：{exc}",
            operation="load",
        ) from exc
    try:
        write = dll.CredWriteW
        write.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
        write.restype = wintypes.BOOL

        read = dll.CredReadW
        read.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(CREDENTIALW)),
        ]
        read.restype = wintypes.BOOL

        delete = dll.CredDeleteW
        delete.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        delete.restype = wintypes.BOOL

        free = dll.CredFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = None
    except (AttributeError, TypeError) as exc:
        raise CredentialUnavailableError(
            f"Windows 凭据管理器接口不完整：{exc}",
            operation="load",
        ) from exc
    return dll


def credential_store_available() -> bool:
    """Return True when the Windows Credential Manager API can be loaded."""

    try:
        _load_advapi32()
        return True
    except CredentialUnavailableError:
        return False


def _cred_write(target_name: str, credential: bytes) -> None:
    """Write one generic credential blob (UTF-16LE bytes, no trailing NUL)."""

    if not isinstance(target_name, str) or not target_name:
        raise ValueError("target_name must be a non-empty string")
    if not isinstance(credential, (bytes, bytearray)) or not credential:
        raise ValueError("credential must be non-empty bytes")
    data = bytes(credential)
    if CREDENTIALW is None:
        raise CredentialUnavailableError(
            "Windows Credential Manager is not available on this platform",
            operation="write",
        )
    dll = _load_advapi32()
    blob_buffer = (ctypes.c_byte * len(data)).from_buffer_copy(data)
    blob_pointer = ctypes.cast(blob_buffer, ctypes.POINTER(ctypes.c_byte))
    cred = CREDENTIALW()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target_name
    cred.Comment = "mc-lang-packer optional saved DeepSeek API key"
    cred.CredentialBlobSize = len(data)
    cred.CredentialBlob = blob_pointer
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    # Be explicit even though CREDENTIALW() already zero-initialises these.
    # CredWriteW may return ERROR_INVALID_PARAMETER if Attributes/AttributeCount
    # are inconsistent (for example after a manual/copied struct).
    cred.AttributeCount = 0
    cred.Attributes = None
    cred.TargetAlias = None
    cred.UserName = None
    try:
        ok = dll.CredWriteW(ctypes.byref(cred), 0)
    except Exception as exc:  # noqa: BLE001 - wrap ctypes/Win32 failures
        raise CredentialError(
            f"CredWriteW 调用失败：{type(exc).__name__}",
            operation="write",
        ) from exc
    # Keep the blob buffer alive until after the call returns.
    del blob_buffer, blob_pointer
    if not ok:
        error = _last_error()
        raise CredentialError(
            f"CredWriteW failed (Windows error {error})",
            winerror=error,
            operation="write",
        )


def _cred_read(target_name: str) -> bytes | None:
    """Read a credential blob; return None only for ERROR_NOT_FOUND."""

    if not isinstance(target_name, str) or not target_name:
        raise ValueError("target_name must be a non-empty string")
    if CREDENTIALW is None:
        raise CredentialUnavailableError(
            "Windows Credential Manager is not available on this platform",
            operation="read",
        )
    dll = _load_advapi32()
    credential_ptr = ctypes.POINTER(CREDENTIALW)()
    ok = dll.CredReadW(
        target_name,
        CRED_TYPE_GENERIC,
        0,
        ctypes.byref(credential_ptr),
    )
    if not ok:
        error = _last_error()
        if error == ERROR_NOT_FOUND:
            return None
        raise CredentialError(
            f"CredReadW failed (Windows error {error})",
            winerror=error,
            operation="read",
        )
    try:
        if not credential_ptr:
            raise CredentialError(
                "CredReadW returned success without a credential pointer",
                operation="read",
            )
        credential = credential_ptr.contents
        size = int(credential.CredentialBlobSize)
        if size <= 0:
            return b""
        if not credential.CredentialBlob:
            raise CredentialError(
                "CredReadW returned a credential without a blob",
                operation="read",
            )
        return bytes(ctypes.string_at(credential.CredentialBlob, size))
    finally:
        # CredReadW allocates the credential; it must always be freed.
        try:
            dll.CredFree(ctypes.cast(credential_ptr, ctypes.c_void_p))
        except Exception:  # pragma: no cover - defensive cleanup
            pass


def _cred_delete(target_name: str) -> None:
    """Delete a generic credential; missing target is treated as success."""

    if not isinstance(target_name, str) or not target_name:
        raise ValueError("target_name must be a non-empty string")
    if CREDENTIALW is None:
        raise CredentialUnavailableError(
            "Windows Credential Manager is not available on this platform",
            operation="delete",
        )
    dll = _load_advapi32()
    ok = dll.CredDeleteW(target_name, CRED_TYPE_GENERIC, 0)
    if not ok:
        error = _last_error()
        if error == ERROR_NOT_FOUND:
            return
        raise CredentialError(
            f"CredDeleteW failed (Windows error {error})",
            winerror=error,
            operation="delete",
        )


def save_api_key(key: str) -> None:
    """Persist a non-empty key as UTF-16LE bytes without a trailing NUL."""

    if not isinstance(key, str):
        raise ValueError("API Key must be a string")
    cleaned = key.strip()
    if not cleaned:
        raise ValueError("API Key 不能为空")
    if any(ch in cleaned for ch in "\r\n\0"):
        raise ValueError("API Key 不能包含换行或空字符")
    blob = cleaned.encode("utf-16-le")
    _cred_write(CREDENTIAL_TARGET, blob)


def load_saved_api_key() -> str | None:
    """Return the saved key or None when no credential exists.

    A corrupt/undecodable blob raises CredentialError instead of pretending
    that no saved key exists.
    """

    raw = _cred_read(CREDENTIAL_TARGET)
    if raw is None:
        return None
    if not raw:
        raise CredentialError(
            "已保存的 Key 内容为空，请重新保存",
            operation="read",
        )
    try:
        text = raw.decode("utf-16-le")
    except UnicodeDecodeError as exc:
        raise CredentialError(
            "已保存的 Key 内容无法读取，请重新保存",
            operation="read",
        ) from exc
    # Be tolerant of a NUL terminator written by another implementation, but
    # never accept embedded NULs or empty content.
    text = text.rstrip("\x00")
    if (
        not text.strip()
        or "\x00" in text
        or any(not ch.isprintable() for ch in text)
    ):
        raise CredentialError(
            "已保存的 Key 内容无效，请重新保存",
            operation="read",
        )
    return text


# Friendly aliases (kept explicit for callers and tests).
read_saved_api_key = load_saved_api_key
write_saved_api_key = save_api_key


def delete_saved_api_key() -> None:
    _cred_delete(CREDENTIAL_TARGET)


def mask_api_key(key: str | None) -> str:
    """Return a display mask that never reveals the whole key.

    Typical DeepSeek keys look like ``sk-****ef3a``.  Short or non-standard
    values are reduced to ``****`` (or ``****`` + last 4 when safely long) so
    the full secret can never be reconstructed from the status label.
    """

    value = "" if key is None else str(key).strip()
    if not value:
        return ""
    if len(value) <= 8:
        return "****"
    prefix = "sk-" if value.lower().startswith("sk-") else ""
    return f"{prefix}****{value[-4:]}"


__all__ = [
    "CREDENTIAL_TARGET",
    "CREDENTIALW",
    "CRED_TYPE_GENERIC",
    "CRED_PERSIST_LOCAL_MACHINE",
    "CredentialError",
    "CredentialUnavailableError",
    "credential_store_available",
    "delete_saved_api_key",
    "load_saved_api_key",
    "mask_api_key",
    "read_saved_api_key",
    "save_api_key",
    "write_saved_api_key",
]
