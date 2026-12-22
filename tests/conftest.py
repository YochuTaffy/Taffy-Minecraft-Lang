"""Shared fixtures for dynamically building test JARs.

No binary JARs are committed to the project.  Every archive used by the tests
is created under pytest's ``tmp_path`` with :mod:`zipfile`.
"""

from __future__ import annotations

import os
import sys
import zipfile
from collections.abc import Mapping
from pathlib import Path

import pytest


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture(autouse=True)
def isolate_portable_data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Keep every test's portable data root and legacy-profile locations isolated.

    The application resolves data_root() dynamically from
    MC_LANG_PACKER_TEST_DATA_ROOT; tests must never touch the real user's
    mc-lang-packer-data / %APPDATA% / %LOCALAPPDATA% / ~/.mc-lang-packer.
    """

    test_root = tmp_path / "_portable_data"
    legacy_home = tmp_path / "_legacy_home"
    legacy_home.mkdir()
    monkeypatch.setenv("MC_LANG_PACKER_TEST_DATA_ROOT", str(test_root))
    monkeypatch.delenv("MC_LANG_PACKER_DATA_ROOT", raising=False)
    monkeypatch.setenv("USERPROFILE", str(legacy_home))
    monkeypatch.setenv("HOME", str(legacy_home))
    monkeypatch.setenv("APPDATA", str(legacy_home / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(legacy_home / "AppData" / "Local"))
    yield


@pytest.fixture(autouse=True)
def isolate_saved_api_key(monkeypatch: pytest.MonkeyPatch):
    """Never read/write the real Windows credential used by the player app.

    GUI tests get a virtual "no saved key" state by default.  Dedicated tests
    override ``_cred_read/_cred_write/_cred_delete`` with an in-memory fake;
    the production target is never touched by pytest.
    """

    from src import api_key_store

    monkeypatch.setattr(api_key_store, "_cred_read", lambda _target: None)

    def _forbidden_write(target_name, credential):  # pragma: no cover - safety net
        raise AssertionError(
            "test attempted a real CredWriteW; patch src.api_key_store._cred_write"
        )

    def _forbidden_delete(target_name):  # pragma: no cover - safety net
        raise AssertionError(
            "test attempted a real CredDeleteW; patch src.api_key_store._cred_delete"
        )

    monkeypatch.setattr(api_key_store, "_cred_write", _forbidden_write)
    monkeypatch.setattr(api_key_store, "_cred_delete", _forbidden_delete)
    yield


@pytest.fixture
def jar_factory(tmp_path: Path):
    """Return a function that builds a JAR under ``tmp_path/mods``."""

    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()

    def make(name: str, files: Mapping[str, str | bytes]) -> Path:
        jar_path = mods_dir / name
        jar_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(jar_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for arcname, content in files.items():
                if isinstance(content, str):
                    payload = content.encode("utf-8")
                elif isinstance(content, bytes):
                    payload = content
                else:
                    raise TypeError(f"unsupported fixture content for {arcname!r}")
                archive.writestr(arcname, payload)
        return jar_path

    return make


@pytest.fixture(scope="module")
def qapp():
    """Single offscreen QApplication shared by all GUI tests in a module."""

    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app
