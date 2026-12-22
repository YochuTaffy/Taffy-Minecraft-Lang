"""Tests for the v5 optional Credential Manager key store (no real writes)."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path

import pytest

from src import api_key_store as store


win_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows Credential Manager layout")

# The autouse conftest fixture replaces these wrappers with safety stubs so
# GUI tests can never touch a real credential.  Low-level wrapper tests put
# the real functions back explicitly before exercising fake advapi32 calls.
_ORIGINAL_CRED_WRITE = store._cred_write
_ORIGINAL_CRED_READ = store._cred_read
_ORIGINAL_CRED_DELETE = store._cred_delete


def test_mask_api_key_only_shows_prefix_and_last_four():
    key = "sk-test-1234567890ef3a"
    masked = store.mask_api_key(key)
    assert masked == "sk-****ef3a"
    assert key not in masked
    assert store.mask_api_key("sk-short") == "****"
    assert store.mask_api_key("") == ""
    assert store.mask_api_key(None) == ""
    # Non-standard long values never expose the original prefix/middle.
    other = "custom-provider-value-9876"
    assert store.mask_api_key(other) == "****9876"
    assert other not in store.mask_api_key(other)


def test_credential_target_and_constants():
    assert store.CREDENTIAL_TARGET == "MC_LANG_PACKER_DEEPSEEK_API_KEY"
    assert store.CRED_TYPE_GENERIC == 1
    assert store.CRED_PERSIST_LOCAL_MACHINE == 2
    assert store.ERROR_NOT_FOUND == 1168


def test_public_save_encodes_utf16le_without_nul_and_strips_outer_space(monkeypatch):
    calls: list[tuple[str, bytes]] = []
    monkeypatch.setattr(store, "_cred_write", lambda target, blob: calls.append((target, blob)))
    key = "  sk-abc-1234567890ef3a  "
    store.save_api_key(key)
    assert len(calls) == 1
    target, blob = calls[0]
    assert target == store.CREDENTIAL_TARGET
    raw = "sk-abc-1234567890ef3a".encode("utf-16-le")
    assert blob == raw
    assert not blob.endswith(b"\x00\x00")
    assert len(blob) == len("sk-abc-1234567890ef3a") * 2
    with pytest.raises(ValueError):
        store.save_api_key("   ")
    with pytest.raises(ValueError):
        store.save_api_key("sk-line\nbreak")


def test_public_load_decodes_saved_blob_and_handles_none(monkeypatch):
    key = "sk-saved-1234567890abcd"
    monkeypatch.setattr(store, "_cred_read", lambda target: key.encode("utf-16-le"))
    assert store.load_saved_api_key() == key
    monkeypatch.setattr(store, "_cred_read", lambda target: None)
    assert store.load_saved_api_key() is None
    # A NUL terminator written by another tool is tolerated, embedded NUL is not.
    monkeypatch.setattr(
        store, "_cred_read", lambda target: key.encode("utf-16-le") + b"\x00\x00"
    )
    assert store.load_saved_api_key() == key
    monkeypatch.setattr(store, "_cred_read", lambda target: b"\xff\xff")
    with pytest.raises(store.CredentialError):
        store.load_saved_api_key()
    monkeypatch.setattr(store, "_cred_read", lambda target: b"")
    with pytest.raises(store.CredentialError):
        store.load_saved_api_key()


def test_public_delete_and_aliases_are_patchable(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(store, "_cred_delete", lambda target: calls.append(target))
    store.delete_saved_api_key()
    assert calls == [store.CREDENTIAL_TARGET]
    assert store.read_saved_api_key is store.load_saved_api_key
    assert store.write_saved_api_key is store.save_api_key


def test_windows_load_is_lazy_and_platform_guarded(monkeypatch):
    monkeypatch.setattr(store.sys, "platform", "linux")
    with pytest.raises(store.CredentialUnavailableError):
        store._load_advapi32()
    assert store.credential_store_available() is False
    # The module itself imported safely on a non-Windows platform; only the
    # lazy loader refuses to touch Windows APIs.
    assert store.CREDENTIALW is not None or store.sys.platform != "win32"


@win_only
def test_credentialw_layout_and_auto_initialised_attribute_fields():
    import ctypes.wintypes as wintypes

    fields = store.CREDENTIALW._fields_
    assert [name for name, _ in fields] == [
        "Flags",
        "Type",
        "TargetName",
        "Comment",
        "LastWritten",
        "CredentialBlobSize",
        "CredentialBlob",
        "Persist",
        "AttributeCount",
        "Attributes",
        "TargetAlias",
        "UserName",
    ]
    assert ctypes.sizeof(store.CREDENTIALW) == 80
    offsets = {
        name: getattr(store.CREDENTIALW, name).offset for name, _ in fields
    }
    assert offsets == {
        "Flags": 0,
        "Type": 4,
        "TargetName": 8,
        "Comment": 16,
        "LastWritten": 24,
        "CredentialBlobSize": 32,
        "CredentialBlob": 40,
        "Persist": 48,
        "AttributeCount": 52,
        "Attributes": 56,
        "TargetAlias": 64,
        "UserName": 72,
    }
    assert fields[0][1] is wintypes.DWORD
    assert fields[1][1] is wintypes.DWORD
    assert fields[5][1] is wintypes.DWORD
    assert fields[7][1] is wintypes.DWORD
    assert fields[8][1] is wintypes.DWORD
    assert fields[6][1] == ctypes.POINTER(ctypes.c_byte)
    instance = store.CREDENTIALW()
    assert instance.AttributeCount == 0
    assert instance.Attributes is None
    assert instance.Flags == 0
    assert instance.Persist == 0


@win_only
def test_advapi32_prototypes_are_explicit():
    import ctypes.wintypes as wintypes

    dll = store._load_advapi32()
    assert list(dll.CredWriteW.argtypes) == [
        ctypes.POINTER(store.CREDENTIALW),
        wintypes.DWORD,
    ]
    assert dll.CredWriteW.restype is wintypes.BOOL
    assert list(dll.CredReadW.argtypes) == [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(store.CREDENTIALW)),
    ]
    assert dll.CredReadW.restype is wintypes.BOOL
    assert list(dll.CredDeleteW.argtypes) == [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    assert dll.CredDeleteW.restype is wintypes.BOOL
    assert list(dll.CredFree.argtypes) == [ctypes.c_void_p]
    assert dll.CredFree.restype is None


@win_only
def test_low_level_write_uses_correct_struct_fields_and_blob(monkeypatch):
    monkeypatch.setattr(store, "_cred_write", _ORIGINAL_CRED_WRITE)
    calls: list[dict] = []

    class FakeWrite:
        def __init__(self):
            self.argtypes = None
            self.restype = None

        def __call__(self, cred_ptr, flags):
            cred = ctypes.cast(cred_ptr, ctypes.POINTER(store.CREDENTIALW)).contents
            calls.append(
                {
                    "flags": flags,
                    "struct_flags": cred.Flags,
                    "type": cred.Type,
                    "target": cred.TargetName,
                    "size": cred.CredentialBlobSize,
                    "blob": ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize),
                    "persist": cred.Persist,
                    "attr_count": cred.AttributeCount,
                    "attrs": cred.Attributes,
                    "alias": cred.TargetAlias,
                    "user": cred.UserName,
                }
            )
            return 1

    class FakeDll:
        CredWriteW = FakeWrite()

    monkeypatch.setattr(store, "_load_advapi32", lambda: FakeDll())
    key = "sk-low-level-1234567890ef3a"
    blob = key.encode("utf-16-le")
    store._cred_write("TEST_TARGET", blob)
    assert len(calls) == 1
    call = calls[0]
    assert call["flags"] == 0
    assert call["struct_flags"] == 0
    assert call["type"] == 1
    assert call["target"] == "TEST_TARGET"
    assert call["size"] == len(blob)
    assert call["blob"] == blob
    assert call["persist"] == 2
    assert call["attr_count"] == 0
    assert call["attrs"] is None
    assert call["alias"] is None
    assert call["user"] is None


@win_only
def test_low_level_write_failure_checks_last_error(monkeypatch):
    monkeypatch.setattr(store, "_cred_write", _ORIGINAL_CRED_WRITE)
    class FakeWrite:
        def __init__(self):
            self.argtypes = None
            self.restype = None

        def __call__(self, cred_ptr, flags):
            return 0

    class FakeDll:
        CredWriteW = FakeWrite()

    monkeypatch.setattr(store, "_load_advapi32", lambda: FakeDll())
    monkeypatch.setattr(store, "_last_error", lambda: 87)
    with pytest.raises(store.CredentialError) as excinfo:
        store._cred_write("TEST_TARGET", b"x")
    assert excinfo.value.winerror == 87
    assert excinfo.value.operation == "write"


@win_only
def test_low_level_read_frees_credential_and_handles_not_found(monkeypatch):
    monkeypatch.setattr(store, "_cred_read", _ORIGINAL_CRED_READ)
    key = "sk-read-1234567890abcd"
    state: dict = {"freed": [], "raw": key.encode("utf-16-le"), "error": 0}

    class FakeRead:
        def __init__(self):
            self.argtypes = None
            self.restype = None
            self._keep = None
            self._cred = None
            self._buf = None

        def __call__(self, target, cred_type, flags, out_ptr):
            if state["raw"] is None:
                return 0
            blob = state["raw"]
            self._buf = (ctypes.c_byte * len(blob)).from_buffer_copy(blob)
            self._cred = store.CREDENTIALW()
            self._cred.CredentialBlobSize = len(blob)
            self._cred.CredentialBlob = ctypes.cast(
                self._buf, ctypes.POINTER(ctypes.c_byte)
            )
            # Write the CREDENTIALW* into the caller's out pointer.
            out_slot = ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_void_p))
            out_slot[0] = ctypes.addressof(self._cred)
            return 1

    reader = FakeRead()

    class FakeFree:
        def __init__(self):
            self.argtypes = None
            self.restype = None

        def __call__(self, ptr):
            state["freed"].append(ptr)

    class FakeDll:
        CredReadW = reader
        CredFree = FakeFree()

    monkeypatch.setattr(store, "_load_advapi32", lambda: FakeDll())
    monkeypatch.setattr(store, "_last_error", lambda: state["error"])
    assert store._cred_read("TEST_TARGET") == key.encode("utf-16-le")
    assert len(state["freed"]) == 1
    assert state["freed"][0] is not None

    state["raw"] = None
    state["error"] = store.ERROR_NOT_FOUND
    assert store._cred_read("TEST_TARGET") is None
    state["error"] = 5
    with pytest.raises(store.CredentialError) as excinfo:
        store._cred_read("TEST_TARGET")
    assert excinfo.value.winerror == 5


@win_only
def test_low_level_delete_handles_success_missing_and_error(monkeypatch):
    monkeypatch.setattr(store, "_cred_delete", _ORIGINAL_CRED_DELETE)
    behaviour = {"status": 1, "error": 0, "calls": []}

    class FakeDelete:
        def __init__(self):
            self.argtypes = None
            self.restype = None

        def __call__(self, target, cred_type, flags):
            behaviour["calls"].append((target, cred_type, flags))
            return behaviour["status"]

    class FakeDll:
        CredDeleteW = FakeDelete()

    monkeypatch.setattr(store, "_load_advapi32", lambda: FakeDll())
    monkeypatch.setattr(store, "_last_error", lambda: behaviour["error"])
    store._cred_delete("TEST_TARGET")
    assert behaviour["calls"] == [("TEST_TARGET", 1, 0)]
    # Missing target is idempotent success.
    behaviour["status"] = 0
    behaviour["error"] = store.ERROR_NOT_FOUND
    store._cred_delete("TEST_TARGET")
    # Other errors are surfaced.
    behaviour["error"] = 5
    with pytest.raises(store.CredentialError) as excinfo:
        store._cred_delete("TEST_TARGET")
    assert excinfo.value.operation == "delete"


def test_source_does_not_load_windows_dll_at_import_time():
    text = Path(store.__file__).read_text(encoding="utf-8")
    # The only WinDLL construction is inside the lazy loader function.
    lines = [line for line in text.splitlines() if "WinDLL(" in line]
    assert len(lines) == 1
    assert lines[0].startswith("        ")
    assert "if sys.platform == \"win32\"" in text
