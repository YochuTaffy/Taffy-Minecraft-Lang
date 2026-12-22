"""v4 single-file portable distribution / data-root tests."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import main as cli_main
import main_gui
from src import app_paths


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = PROJECT_ROOT / "config.example.json"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _isolate_startup_log(monkeypatch, tmp_path: Path) -> Path:
    log = tmp_path / "mc-lang-packer-gui-startup.log"
    monkeypatch.setattr(app_paths, "startup_log_path", lambda: log)
    return log


# ---------------------------------------------------------------------------
# 1-6. app_root / is_frozen / bundled_cli_path / dynamic env precedence
# ---------------------------------------------------------------------------


def test_frozen_app_root_and_bundled_cli_use_executable_and_meipass(
    monkeypatch, tmp_path
):
    exe_dir = tmp_path / "portable"
    exe_dir.mkdir()
    exe = exe_dir / "mc-lang-packer-gui.exe"
    exe.write_bytes(b"gui")
    mei = tmp_path / "_MEIabc123"
    mei.mkdir()
    (mei / "mc-lang-packer.exe").write_bytes(b"cli")
    for name in (app_paths.TEST_DATA_ROOT_ENV, app_paths.DATA_ROOT_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(mei), raising=False)

    assert app_paths.is_frozen() is True
    assert isinstance(app_paths.is_frozen(), bool)
    assert app_paths.app_root() == exe_dir
    # app_root is the EXE directory, never sys._MEIPASS.
    assert app_paths.app_root() != mei
    assert app_paths.data_root() == exe_dir / "mc-lang-packer-data"
    assert app_paths.bundled_cli_path() == mei / "mc-lang-packer.exe"


def test_source_mode_paths_and_bundled_cli(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    for name in (app_paths.TEST_DATA_ROOT_ENV, app_paths.DATA_ROOT_ENV):
        monkeypatch.delenv(name, raising=False)
    assert app_paths.is_frozen() is False
    assert isinstance(app_paths.is_frozen(), bool)
    assert app_paths.app_root() == PROJECT_ROOT
    assert app_paths.bundled_cli_path() == PROJECT_ROOT / "dist" / "mc-lang-packer.exe"
    assert app_paths.data_root() == PROJECT_ROOT / "mc-lang-packer-data"


def test_test_root_overrides_data_env_and_changes_are_dynamic(monkeypatch, tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    data_env = tmp_path / "explicit-data-env"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(first))
    monkeypatch.setenv(app_paths.DATA_ROOT_ENV, str(data_env))
    assert app_paths.data_root() == first
    # No module reload: the very next call must see the changed env value.
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(second))
    assert app_paths.data_root() == second
    assert app_paths.data_root_source() == "test_env"
    # TEST wins while set; removing it reveals the explicit production override.
    monkeypatch.delenv(app_paths.TEST_DATA_ROOT_ENV)
    assert app_paths.data_root() == data_env
    assert app_paths.data_root_source() == "data_env"
    monkeypatch.delenv(app_paths.DATA_ROOT_ENV)
    assert app_paths.data_root() == app_paths.app_root() / "mc-lang-packer-data"


def test_ensure_data_dirs_creates_six_dirs_and_all_paths_are_under_root(
    monkeypatch, tmp_path
):
    root = tmp_path / "portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    created = app_paths.ensure_data_dirs()
    assert set(created) == {"config", "cache", "logs", "translations", "output", "temp"}
    assert sorted(p.name for p in root.iterdir()) == [
        "cache",
        "config",
        "logs",
        "output",
        "temp",
        "translations",
    ]
    assert not (root / "pictures").exists()
    assert not (root / "musics").exists()
    assert app_paths.config_dir() == root / "config"
    assert app_paths.cache_dir() == root / "cache"
    assert app_paths.logs_dir() == root / "logs"
    assert app_paths.translations_dir() == root / "translations"
    assert app_paths.output_dir() == root / "output"
    assert app_paths.temp_dir() == root / "temp"
    assert app_paths.config_file() == root / "config" / "config.json"
    assert not (elsewhere / "mc-lang-packer-data").exists()
    # Changing cwd afterwards must not change the data root.
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    assert app_paths.data_root() == root
    assert not (other_cwd / "mc-lang-packer-data").exists()


def test_data_dir_creation_failure_has_chinese_error_and_no_fallback(
    monkeypatch, tmp_path
):
    blocked = tmp_path / "blocked-root"
    blocked.write_text("this is a file, not a directory", encoding="utf-8")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(blocked))
    monkeypatch.chdir(cwd)
    with pytest.raises(app_paths.AppPathsError) as excinfo:
        app_paths.ensure_data_dirs()
    message = str(excinfo.value)
    assert "无法在 EXE 所在目录创建数据目录" in message
    assert "写入权限或杀毒软件拦截" in message
    assert blocked.read_text(encoding="utf-8") == "this is a file, not a directory"
    assert not (cwd / "mc-lang-packer-data").exists()
    assert not (cwd / "translations").exists()


def test_bundle_temp_cli_context_is_rejected_without_env(monkeypatch, tmp_path):
    mei = tmp_path / "_MEIparent123"
    mei.mkdir()
    exe = mei / "mc-lang-packer.exe"
    exe.write_bytes(b"cli")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_MEIown456"), raising=False)
    for name in (app_paths.TEST_DATA_ROOT_ENV, app_paths.DATA_ROOT_ENV):
        monkeypatch.delenv(name, raising=False)
    assert app_paths.is_running_from_bundle_temp() is True
    assert app_paths.data_root_source() == "invalid_bundle_temp"
    with pytest.raises(app_paths.AppPathsError) as excinfo:
        app_paths.data_root()
    assert "PyInstaller" in str(excinfo.value)
    assert "MC_LANG_PACKER_DATA_ROOT" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 7-9. config template seeding: atomic, no overwrite, concurrent
# ---------------------------------------------------------------------------


def test_config_seeding_creates_config_json_once_from_template(monkeypatch, tmp_path):
    root = tmp_path / "portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    template = tmp_path / "custom-template.json"
    template.write_text('{"translation": {"model": "seed-model"}}\n', encoding="utf-8")
    first = app_paths.initialize_user_config(template_path=template)
    assert first["created"] is True
    target = root / "config" / "config.json"
    assert Path(first["path"]) == target
    assert target.read_bytes() == template.read_bytes()
    assert not (root / "config" / "config.example.json").exists()
    assert not list((root / "config").glob("config.json.tmp.*"))

    target.write_text('{"user": "edited"}\n', encoding="utf-8")
    second = app_paths.initialize_user_config(template_path=template)
    assert second["created"] is False
    assert second["conflict"] is True
    assert target.read_text(encoding="utf-8") == '{"user": "edited"}\n'
    assert template.read_text(encoding="utf-8") == '{"translation": {"model": "seed-model"}}\n'


def test_config_concurrent_first_initialization_has_single_creator(tmp_path):
    template = tmp_path / "template.json"
    template.write_text('{"marker": "seed"}\n', encoding="utf-8")
    target = tmp_path / "data" / "config" / "config.json"
    barrier = threading.Barrier(6)

    def worker(_index: int):
        barrier.wait()
        return app_paths.initialize_user_config(
            template_path=template, target_path=target
        )

    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(worker, range(6)))
    assert sum(1 for item in results if item["created"]) == 1
    assert all(item["conflict"] for item in results if not item["created"])
    assert target.read_text(encoding="utf-8") == '{"marker": "seed"}\n'
    assert not list(target.parent.glob("config.json.tmp.*"))


def test_config_seeding_falls_back_to_o_excl_when_hardlink_unsupported(
    monkeypatch, tmp_path
):
    template = tmp_path / "template.json"
    template.write_text('{"marker": "fallback"}\n', encoding="utf-8")
    target = tmp_path / "data" / "config" / "config.json"

    def broken_link(_src, _dst):
        raise OSError("hard links not supported on this filesystem")

    monkeypatch.setattr(app_paths.os, "link", broken_link)
    barrier = threading.Barrier(4)

    def worker(_index: int):
        barrier.wait()
        return app_paths.initialize_user_config(
            template_path=template, target_path=target
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(worker, range(4)))
    assert sum(1 for item in results if item["created"]) == 1
    assert all(item["conflict"] for item in results if not item["created"])
    assert target.read_text(encoding="utf-8") == '{"marker": "fallback"}\n'
    assert not list(target.parent.glob("config.json.tmp.*"))


def test_missing_config_template_is_a_clear_error(monkeypatch, tmp_path):
    root = tmp_path / "portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    missing = tmp_path / "missing-template.json"
    with pytest.raises(app_paths.ConfigTemplateMissingError) as excinfo:
        app_paths.initialize_user_config(template_path=missing)
    assert "config.example.json" in str(excinfo.value)
    assert not (root / "config" / "config.json").exists()
    with pytest.raises(app_paths.ConfigTemplateMissingError):
        app_paths.initialize_portable_environment(
            template_path=missing,
            home=tmp_path / "empty-home",
            appdata=tmp_path / "empty-appdata",
            localappdata=tmp_path / "empty-local",
        )
    assert not (root / "config" / "config.json").exists()


# ---------------------------------------------------------------------------
# 10-13. legacy standard-directory migration: copy only, no overwrite, logs
# ---------------------------------------------------------------------------


def _legacy_fixture(tmp_path: Path):
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    legacy_home = home / ".mc-lang-packer"
    legacy_roaming = appdata / "mc-lang-packer"
    legacy_local = localappdata / "mc-lang-packer"
    _write(
        legacy_home / "config" / "config.json",
        '{"translation": {"api_key_env": "DEEPSEEK_API_KEY"}, "api_key": "sk-legacy-secret-123456", "legacy": "home"}\n',
    )
    _write(legacy_roaming / "cache" / "translation_cache.json", '{"entries": {}}\n')
    _write(legacy_roaming / "cache" / "shared.json", '{"winner": "roaming"}\n')
    _write(legacy_local / "logs" / "old.log", "legacy log line\n")
    _write(legacy_home / "cache" / "shared.json", '{"winner": "home"}\n')
    return home, appdata, localappdata


def test_migration_copies_only_standard_sources_before_log_and_never_deletes(
    monkeypatch, tmp_path
):
    home, appdata, localappdata = _legacy_fixture(tmp_path)
    legacy_home = home / ".mc-lang-packer"
    legacy_roaming = appdata / "mc-lang-packer"
    legacy_local = localappdata / "mc-lang-packer"
    before = {
        p: _sha(p)
        for p in [
            legacy_home / "config" / "config.json",
            legacy_roaming / "cache" / "translation_cache.json",
            legacy_roaming / "cache" / "shared.json",
            legacy_local / "logs" / "old.log",
            legacy_home / "cache" / "shared.json",
        ]
    }
    # Project-like historical artifacts must never be migration sources.
    cwd = tmp_path / "project"
    protected = [
        _write(cwd / "smoke-output" / "a.json", '{"smoke": true}\n'),
        _write(cwd / "scan-output" / "b.json", '{"scan": true}\n'),
        _write(cwd / "pack-input-99" / "input.json", '{"input": true}\n'),
        _write(cwd / "pack-output-stage4" / "out.bin", "package"),
        _write(cwd / "pack-99keys-output" / "zipinfo.json", '{"zip": true}\n'),
    ]
    protected_before = {p: _sha(p) for p in protected}
    before_tree = sorted(str(p.relative_to(cwd)) for p in cwd.rglob("*"))
    monkeypatch.chdir(cwd)

    target = tmp_path / "portable-data"
    log_path = target / "logs" / "migration.log"
    seen_log_before_copy: list[bool] = []
    real_copy2 = app_paths.shutil.copy2

    def spy_copy2(src, dst, *args, **kwargs):
        seen_log_before_copy.append(
            log_path.is_file()
            and "开始迁移旧标准数据目录" in log_path.read_text(encoding="utf-8")
            and "只复制" in log_path.read_text(encoding="utf-8")
        )
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(app_paths.shutil, "copy2", spy_copy2)
    result = app_paths.migrate_legacy_data(
        target_root=target,
        home=home,
        appdata=appdata,
        localappdata=localappdata,
        when="2026-12-21T17:00:00+08:00",
    )
    assert result["status"] == "migrated"
    assert result["copied_files"] == 4
    assert result["skipped_existing"] == 1  # home/cache/shared.json duplicate
    assert seen_log_before_copy and all(seen_log_before_copy)
    assert (target / "config" / "config.json").is_file()
    assert (target / "cache" / "translation_cache.json").is_file()
    assert (target / "logs" / "old.log").is_file()
    assert json.loads((target / "cache" / "shared.json").read_text(encoding="utf-8")) == {
        "winner": "roaming"
    }
    # Sources are retained byte-for-byte, never moved/deleted.
    assert {p: _sha(p) for p in before} == before
    # Project artifacts untouched and never copied/migrated.
    assert {p: _sha(p) for p in protected} == protected_before
    assert sorted(str(p.relative_to(cwd)) for p in cwd.rglob("*")) == before_tree
    for name in ("smoke-output", "scan-output", "pack-input-99", "pack-output-stage4", "pack-99keys-output"):
        assert not (target / name).exists()
    log_text = log_path.read_text(encoding="utf-8")
    assert "只复制，不删除源数据" in log_text
    assert "%APPDATA%/mc-lang-packer" in log_text
    assert "data-queue-secret" not in log_text
    assert "sk-legacy-secret-123456" not in log_text
    # No pictures/musics created.
    assert not (target / "pictures").exists()
    assert not (target / "musics").exists()


def test_migration_never_overwrites_existing_portable_data_and_logs_notice(
    tmp_path,
):
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    legacy = home / ".mc-lang-packer"
    secret = "sk-legacy-conflict-987654321"
    _write(legacy / "config" / "config.json", f'{{"api_key": "{secret}"}}\n')
    _write(legacy / "translations" / "new-legacy-file.json", '{"new": true}\n')
    target = tmp_path / "portable-data"
    keep = _write(target / "config" / "config.json", '{"existing": "keep-me"}\n')
    existing_other = _write(target / "translations" / "existing.json", '{"existing": true}\n')
    result = app_paths.migrate_legacy_data(
        target_root=target,
        home=home,
        appdata=appdata,
        localappdata=localappdata,
    )
    assert result["status"] == "conflict"
    assert result["copied_files"] == 0
    assert result["notices"] and "未自动迁移" in result["notices"][0]
    assert keep.read_text(encoding="utf-8") == '{"existing": "keep-me"}\n'
    assert existing_other.read_text(encoding="utf-8") == '{"existing": true}\n'
    assert not (target / "translations" / "new-legacy-file.json").exists()
    # Source data is retained after a conflict too.
    assert (legacy / "translations" / "new-legacy-file.json").is_file()
    log_text = (target / "logs" / "migration.log").read_text(encoding="utf-8")
    assert "未自动迁移" in log_text
    assert "不覆盖" in log_text
    assert secret not in log_text
    assert "new-legacy-file" not in log_text


def test_initialize_portable_environment_migrates_then_seeds_without_overwrite(
    monkeypatch, tmp_path
):
    root = tmp_path / "portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    legacy_config = _write(
        home / ".mc-lang-packer" / "config" / "config.json",
        '{"user_legacy": "keep-this"}\n',
    )
    _write(home / ".mc-lang-packer" / "translations" / "legacy.json", '{"k": "v"}\n')
    result = app_paths.initialize_portable_environment(
        home=home,
        appdata=appdata,
        localappdata=localappdata,
    )
    assert result["migration"]["status"] == "migrated"
    assert result["migration"]["copied_files"] == 2
    assert result["config_created"] is False
    assert (root / "config" / "config.json").read_text(encoding="utf-8") == '{"user_legacy": "keep-this"}\n'
    assert legacy_config.is_file()
    assert (root / "translations" / "legacy.json").is_file()
    assert sorted(p.name for p in root.iterdir()) == [
        "cache",
        "config",
        "logs",
        "output",
        "temp",
        "translations",
    ]
    assert result["notices"]
    assert (root / "logs" / "startup.log").is_file()
    startup_text = (root / "logs" / "startup.log").read_text(encoding="utf-8")
    assert "migration_status=migrated" in startup_text


def test_initialize_portable_environment_conflict_keeps_existing_user_config(
    monkeypatch, tmp_path
):
    root = tmp_path / "portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    _write(root / "config" / "config.json", '{"portable_user": "keep"}\n')
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    _write(home / ".mc-lang-packer" / "config" / "config.json", '{"legacy": "do-not-win"}\n')
    _write(home / ".mc-lang-packer" / "translations" / "old.json", '{"legacy": true}\n')
    result = app_paths.initialize_portable_environment(
        home=home, appdata=appdata, localappdata=localappdata
    )
    assert result["migration"]["status"] == "conflict"
    assert result["config_created"] is False
    assert (root / "config" / "config.json").read_text(encoding="utf-8") == '{"portable_user": "keep"}\n'
    assert not (root / "translations" / "old.json").exists()
    assert result["notices"] and "未自动迁移" in result["notices"][0]


def test_initialize_portable_environment_creates_all_dirs_and_template_config(
    monkeypatch, tmp_path
):
    root = tmp_path / "fresh-portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    home = tmp_path / "empty-home"
    home.mkdir()
    result = app_paths.initialize_portable_environment(
        home=home,
        appdata=tmp_path / "empty-appdata",
        localappdata=tmp_path / "empty-localdata",
        when="2026-12-21T17:10:00+08:00",
    )
    assert result["migration"]["status"] == "none"
    assert result["config_created"] is True
    assert result["config_path"] == str(root / "config" / "config.json")
    assert (root / "config" / "config.json").read_bytes() == TEMPLATE.read_bytes()
    assert not (root / "config" / "config.example.json").exists()
    assert result["directories"] == list(app_paths.DATA_SUBDIRS)
    assert sorted(p.name for p in root.iterdir()) == sorted(app_paths.DATA_SUBDIRS)
    startup_text = (root / "logs" / "startup.log").read_text(encoding="utf-8")
    assert "config_created=True" in startup_text
    assert "migration_status=none" in startup_text


# ---------------------------------------------------------------------------
# 14-15. startup log and redaction
# ---------------------------------------------------------------------------


def test_startup_log_overwrites_each_launch_and_appends_failures(
    monkeypatch, tmp_path
):
    log = _isolate_startup_log(monkeypatch, tmp_path)
    log.write_text("previous run content\n", encoding="utf-8")
    app_paths.write_startup_log("first\n", overwrite=True)
    assert log.read_text(encoding="utf-8") == "first\n"
    app_paths.write_startup_log("second\n", overwrite=True)
    text = log.read_text(encoding="utf-8")
    assert text == "second\n"
    assert "first" not in text and "previous run" not in text
    app_paths.append_startup_log("traceback line\n")
    assert log.read_text(encoding="utf-8") == "second\ntraceback line\n"


def test_startup_log_overwrite_failure_falls_back_to_append(monkeypatch, tmp_path):
    log = _isolate_startup_log(monkeypatch, tmp_path)
    log.write_text("old line\n", encoding="utf-8")
    real_write_text = Path.write_text

    def failing_write_text(self, *args, **kwargs):
        raise OSError("simulated overwrite failure")

    monkeypatch.setattr(Path, "write_text", failing_write_text)
    returned = app_paths.write_startup_log("new line\n", overwrite=True)
    monkeypatch.setattr(Path, "write_text", real_write_text)
    assert returned == log
    text = log.read_text(encoding="utf-8")
    assert "old line" in text
    assert "new line" in text


def test_log_redaction_masks_api_keys_auth_headers_and_user_profile(monkeypatch, tmp_path):
    from gui.runner import redact_sensitive

    home = tmp_path / "SecretUserName"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-secret-abcdef123456")
    text = (
        f"open {home}\\translations\\x.json\n"
        "Authorization: Bearer headersecret123\n"
        "api_key=inline-secret-456\n"
        "value sk-raw-secret-789012345678\n"
        "key sk-env-secret-abcdef123456\n"
    )
    result = redact_sensitive(text)
    assert "%USERPROFILE%\\translations\\x.json" in result
    assert "SecretUserName" not in result
    assert "headersecret123" not in result
    assert "inline-secret-456" not in result
    assert "sk-raw-secret-789012345678" not in result
    assert "sk-env-secret-abcdef123456" not in result
    assert "***" in result


def test_migration_log_never_contains_api_key_or_credentials(tmp_path):
    home = tmp_path / "home"
    legacy = home / ".mc-lang-packer"
    secret = "sk-migration-secret-abcdef123456"
    _write(legacy / "config" / "config.json", f'{{"api_key": "{secret}"}}\n')
    _write(legacy / ".env", f"DEEPSEEK_API_KEY={secret}\n")
    target = tmp_path / "portable-data"
    app_paths.migrate_legacy_data(
        target_root=target,
        home=home,
        appdata=tmp_path / "appdata",
        localappdata=tmp_path / "localappdata",
    )
    log_text = (target / "logs" / "migration.log").read_text(encoding="utf-8")
    assert secret not in log_text
    assert "DEEPSEEK_API_KEY=" not in log_text
    assert "config.json" not in log_text  # only labels/counts/relative names are safe; no contents


# ---------------------------------------------------------------------------
# 16-18. main_gui startup paths, early failure critical dialog, exit 1
# ---------------------------------------------------------------------------


def _capture_critical(monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    calls: list[tuple] = []

    def fake_critical(*args, **kwargs):
        calls.append((args, kwargs))
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "critical", fake_critical)
    return calls


def test_gui_startup_failure_shows_critical_exit1_and_never_enters_main(
    qapp, monkeypatch, tmp_path
):
    root = tmp_path / "blocked-root"
    root.write_text("file blocks directory creation", encoding="utf-8")
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    monkeypatch.delenv(app_paths.DATA_ROOT_ENV, raising=False)
    log = _isolate_startup_log(monkeypatch, tmp_path)
    critical = _capture_critical(monkeypatch)
    normal_calls: list[object] = []
    monkeypatch.setattr(
        main_gui, "_run_normal_gui", lambda *a, **k: normal_calls.append(1) or 0
    )
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    code = main_gui.main([])

    assert code == 1
    assert normal_calls == []
    assert len(critical) == 1
    args = critical[0][0]
    message = args[-1]
    assert "无法在 EXE 同级创建 mc-lang-packer-data" in message
    assert "可写目录" in message
    assert "写入权限或杀毒软件拦截" in message
    assert root.read_text(encoding="utf-8") == "file blocks directory creation"
    assert not (cwd / "mc-lang-packer-data").exists()
    assert not (cwd / "translations").exists()
    log_text = log.read_text(encoding="utf-8")
    assert "type=AppPathsError" in log_text
    assert "traceback:" in log_text
    assert "python=" in log_text
    assert "DEEPSEEK_API_KEY=" not in log_text


def test_gui_startup_missing_template_shows_critical_exit1(
    qapp, monkeypatch, tmp_path
):
    root = tmp_path / "portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    _isolate_startup_log(monkeypatch, tmp_path)
    critical = _capture_critical(monkeypatch)
    monkeypatch.setattr(
        app_paths, "config_template_path", lambda: tmp_path / "missing-config.example.json"
    )
    monkeypatch.setattr(
        main_gui, "_run_normal_gui", lambda *a, **k: pytest.fail("must not enter main window")
    )
    code = main_gui.main([])
    assert code == 1
    assert len(critical) == 1
    assert "config.example.json" in critical[0][0][-1]
    assert not (root / "config" / "config.json").exists()


def test_gui_startup_creates_portable_tree_config_and_logs_then_runs(
    qapp, monkeypatch, tmp_path
):
    root = tmp_path / "portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    monkeypatch.delenv(app_paths.DATA_ROOT_ENV, raising=False)
    log = _isolate_startup_log(monkeypatch, tmp_path)
    captured: dict = {}

    def fake_run(app, bootstrap):
        captured.update(bootstrap)
        return 7

    monkeypatch.setattr(main_gui, "_run_normal_gui", fake_run)
    cwd = tmp_path / "other-cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    # Isolate migration from any real user profile locations.
    monkeypatch.setenv("APPDATA", str(tmp_path / "no-appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-localappdata"))

    code = main_gui.main([])

    assert code == 7
    assert captured["data_root"] == str(root)
    assert captured["config_created"] is True
    assert sorted(p.name for p in root.iterdir()) == sorted(app_paths.DATA_SUBDIRS)
    assert (root / "config" / "config.json").read_bytes() == TEMPLATE.read_bytes()
    assert not (root / "config" / "config.example.json").exists()
    assert not (root / "pictures").exists() and not (root / "musics").exists()
    assert not (cwd / "mc-lang-packer-data").exists()
    startup_log_text = log.read_text(encoding="utf-8")
    assert "mc-lang-packer GUI 启动" in startup_log_text
    assert "启动成功" in startup_log_text
    assert "python=" in startup_log_text and "frozen=" in startup_log_text
    assert (root / "logs" / "startup.log").is_file()


def test_gui_restart_keeps_existing_config_and_logs(qapp, monkeypatch, tmp_path):
    root = tmp_path / "portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    _isolate_startup_log(monkeypatch, tmp_path)
    _write(root / "config" / "config.json", '{"user": "keep-across-restart"}\n')
    _write(root / "cache" / "translation_cache.json", '{"entries": {"keep": 1}}\n')
    captured: dict = {}

    def fake_run(app, bootstrap):
        captured.update(bootstrap)
        return 0

    monkeypatch.setattr(main_gui, "_run_normal_gui", fake_run)
    monkeypatch.setenv("APPDATA", str(tmp_path / "no-appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-localappdata"))
    assert main_gui.main([]) == 0
    assert (root / "config" / "config.json").read_text(encoding="utf-8") == '{"user": "keep-across-restart"}\n'
    assert (root / "cache" / "translation_cache.json").read_text(encoding="utf-8") == '{"entries": {"keep": 1}}\n'
    assert captured["config_created"] is False


# ---------------------------------------------------------------------------
# 19. GUI default paths, log file, config/cache/defaults all in portable data
# ---------------------------------------------------------------------------


def test_gui_defaults_paths_cache_and_logs_are_under_portable_data(
    qapp, monkeypatch, tmp_path
):
    root = tmp_path / "portable-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    monkeypatch.setenv("APPDATA", str(tmp_path / "no-appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-localappdata"))
    base = app_paths.initialize_portable_environment(
        home=tmp_path / "_empty_home",
        appdata=tmp_path / "no-appdata",
        localappdata=tmp_path / "no-localappdata",
    )
    cwd = tmp_path / "unrelated-cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    from gui.main_window import MainWindow

    window = MainWindow(startup_notices=base["notices"])
    try:
        values = window.collect_form_values()
        assert Path(values["translate_output"]) == root / "translations"
        assert Path(values["pack_output"]) == root / "output"
        assert Path(values["scan_output"]) == root / "translations" / ".mc-lang-packer" / "scan-output"
        assert Path(values["scan_report"]) == root / "translations" / ".mc-lang-packer" / "scan-output" / "scan_report.json"
        assert Path(values["cache_file"]) == root / "cache" / "translation_cache.json"
        assert Path(values["config_file"]) == root / "config" / "config.json"
        assert window.download_root == root / "temp"
        assert window.log_file_path == root / "logs" / "gui.log"
        assert window.log_file_path.is_file()
        log_text = window.log_edit.toPlainText()
        assert "[数据目录]" in log_text
        assert str(root) in log_text
        assert not (cwd / "mc-lang-packer-data").exists()
        assert not (cwd / "translations").exists()
        # Log widget + file are redacted; clear_log clears only the widget.
        window.append_log(
            f"open {Path.home()}\\secret.txt Authorization: Bearer topsecret123 api_key=abc123"
        )
        shown = window.log_edit.toPlainText()
        assert "Bearer topsecret123" not in shown
        assert "api_key=abc123" not in shown
        assert "%USERPROFILE%" in shown
        assert Path.home().name not in shown
        file_text = window.log_file_path.read_text(encoding="utf-8")
        assert "Bearer topsecret123" not in file_text
        assert "%USERPROFILE%" in file_text
        window.clear_log()
        assert window.log_edit.toPlainText() == ""
        assert window.log_file_path.is_file()
        assert "[数据目录]" in window.log_file_path.read_text(encoding="utf-8")
    finally:
        window.close()


# ---------------------------------------------------------------------------
# 20-21. CLI static/import-chain checks, frozen CLI _MEI guard
# ---------------------------------------------------------------------------


def test_src_has_no_gui_imports_and_cli_import_chain_is_pure():
    forbidden_roots = {
        "PySide6",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "shiboken6",
        "shiboken2",
        "tkinter",
        "gui",
    }
    for path in sorted((PROJECT_ROOT / "src").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                root = name.split(".")[0]
                assert root not in forbidden_roots, f"{path.name} imports {name}"

    # gui/__init__.py must stay pure (no eager Qt imports).
    init_tree = ast.parse((PROJECT_ROOT / "gui" / "__init__.py").read_text(encoding="utf-8-sig"))
    for node in ast.walk(init_tree):
        if isinstance(node, ast.Import):
            pytest.fail(f"gui/__init__.py imports: {[a.name for a in node.names]}")
        if isinstance(node, ast.ImportFrom) and node.module not in {"__future__"}:
            pytest.fail(f"gui/__init__.py imports from: {node.module}")

    # Transitive local import chain of main.py (CLI entry, must stay as main.py).
    seen: set[Path] = set()
    gui_or_qt: list[str] = []

    def local_target(module: str) -> Path | None:
        for candidate in (
            PROJECT_ROOT / (module.replace(".", "/") + ".py"),
            PROJECT_ROOT / module.replace(".", "/") / "__init__.py",
        ):
            if candidate.is_file():
                return candidate
        return None

    def visit(path: Path) -> None:
        if path in seen:
            return
        seen.add(path)
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for module in modules:
                root = module.split(".")[0]
                if root in {"gui", "PySide6", "PyQt5", "PyQt6", "PySide2"}:
                    gui_or_qt.append(f"{path.name}: {module}")
                target = local_target(module)
                if target is not None:
                    visit(target)

    visit(PROJECT_ROOT / "main.py")
    assert not gui_or_qt
    assert PROJECT_ROOT / "main.py" in seen
    assert (PROJECT_ROOT / "src" / "app_paths.py") in seen
    assert all("gui" not in str(p.relative_to(PROJECT_ROOT)).lower() for p in seen)
    # CLI entry point remains main.py (no main_cli.py introduced).
    assert not (PROJECT_ROOT / "main_cli.py").exists()


def test_frozen_cli_direct_meipass_invocation_fails_stderr_exit1_no_writes(
    monkeypatch, tmp_path, capsys
):
    mei = tmp_path / "_MEIparent123"
    mei.mkdir()
    exe = mei / "mc-lang-packer.exe"
    exe.write_bytes(b"cli")
    for name in (app_paths.TEST_DATA_ROOT_ENV, app_paths.DATA_ROOT_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_MEIown456"), raising=False)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    exit_code = cli_main.run_cli(["--help"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "PyInstaller" in captured.err
    assert "临时解压目录" in captured.err
    assert "MC_LANG_PACKER_DATA_ROOT" in captured.err
    assert "通过 GUI 启动" in captured.err
    # Nothing was written into the extraction directory, cwd, or a data dir.
    assert sorted(p.name for p in mei.iterdir()) == ["mc-lang-packer.exe"]
    assert not (cwd / "mc-lang-packer-data").exists()
    assert not (cwd / "config").exists()
    assert not (tmp_path / "mc-lang-packer-data").exists()


def test_frozen_cli_in_bundle_temp_is_allowed_with_explicit_data_root(
    monkeypatch, tmp_path
):
    mei = tmp_path / "_MEIparent123"
    mei.mkdir()
    exe = mei / "mc-lang-packer.exe"
    exe.write_bytes(b"cli")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_MEIown456"), raising=False)
    data = tmp_path / "explicit-portable-data"
    monkeypatch.setenv(app_paths.DATA_ROOT_ENV, str(data))
    monkeypatch.delenv(app_paths.TEST_DATA_ROOT_ENV, raising=False)
    assert app_paths.is_running_from_bundle_temp() is True
    assert app_paths.data_root() == data
    app_paths.validate_cli_data_environment()  # must not raise: env is explicit


def test_cli_environment_creates_dirs_config_and_is_idempotent(monkeypatch, tmp_path):
    root = tmp_path / "cli-data"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    monkeypatch.delenv(app_paths.DATA_ROOT_ENV, raising=False)
    first = app_paths.initialize_cli_environment()
    assert first["config_created"] is True
    assert (root / "config" / "config.json").read_bytes() == TEMPLATE.read_bytes()
    assert sorted(p.name for p in root.iterdir()) == sorted(app_paths.DATA_SUBDIRS)
    second = app_paths.initialize_cli_environment()
    assert second["config_created"] is False
    assert (root / "config" / "config.json").read_bytes() == TEMPLATE.read_bytes()


# ---------------------------------------------------------------------------
# 22. GUI -> CLI runner env/cwd injection
# ---------------------------------------------------------------------------


def test_runner_injects_mc_lang_packer_data_root_and_controlled_cwd(
    qapp, monkeypatch, tmp_path
):
    from gui.runner import StageSpec, TaskRunner

    script = tmp_path / "child_probe.py"
    payload_path = tmp_path / "child_result.json"
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text(json.dumps({\n"
        "  'data_env': os.environ.get('MC_LANG_PACKER_DATA_ROOT'),\n"
        "  'test_env': os.environ.get('MC_LANG_PACKER_TEST_DATA_ROOT'),\n"
        "  'cwd': os.getcwd(),\n"
        "  'python_unbuffered': os.environ.get('PYTHONUNBUFFERED'),\n"
        "  'python_utf8': os.environ.get('PYTHONUTF8'),\n"
        "}), encoding='utf-8')\n"
        "print('child-ok')\n",
        encoding="utf-8",
    )
    spec = StageSpec(
        stage="scan",
        argv=[sys.executable, "-u", str(script), str(payload_path)],
        output_dir=str(tmp_path / "out"),
        report_path=str(tmp_path / "out" / "scan_report.json"),
    )
    runner = TaskRunner([spec])
    results: list[dict] = []
    output_lines: list[str] = []
    finished = threading.Event()

    def on_finished(result: dict):
        results.append(result)
        finished.set()

    runner.task_finished.connect(on_finished)
    runner.stage_output.connect(lambda _stage, _stream, text: output_lines.append(str(text)))
    runner.run()
    assert finished.is_set() or results
    assert results
    result = results[-1]
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    expected = str(app_paths.data_root())
    assert payload["data_env"] == expected
    assert payload["test_env"] == expected
    assert result["data_root"] == expected
    assert payload["cwd"] == str(app_paths.app_root())
    assert payload["cwd"] != os.getcwd() or Path(payload["cwd"]).resolve() == app_paths.app_root().resolve()
    assert payload["python_unbuffered"] == "1"
    assert payload["python_utf8"] == "1"
    assert result["success"] is True
    assert result["stages"][0]["exit_code"] == 0
    assert any("child-ok" in line for line in output_lines)


# ---------------------------------------------------------------------------
# 23. CLI mapping resolves bundled CLI in frozen mode; source mode main.py
# ---------------------------------------------------------------------------


def test_cli_mapping_frozen_prefix_uses_bundled_cli(monkeypatch, tmp_path):
    from gui import cli_mapping

    mei = tmp_path / "_MEIabc"
    mei.mkdir()
    cli = mei / "mc-lang-packer.exe"
    cli.write_bytes(b"cli")
    monkeypatch.setattr(cli_mapping, "is_frozen", lambda: True)
    monkeypatch.setattr(cli_mapping, "bundled_cli_path", lambda: cli)
    monkeypatch.delenv("MC_LANG_PACKER_CLI", raising=False)
    assert cli_mapping.resolve_cli_prefix() == [str(cli)]
    cli.unlink()
    with pytest.raises(cli_mapping.CliNotFoundError) as excinfo:
        cli_mapping.resolve_cli_prefix()
    assert "内置" in str(excinfo.value)
    assert "mc-lang-packer.exe" in str(excinfo.value)


def test_cli_mapping_source_prefix_uses_main_py(monkeypatch):
    from gui import cli_mapping

    monkeypatch.setattr(cli_mapping, "is_frozen", lambda: False)
    monkeypatch.delenv("MC_LANG_PACKER_CLI", raising=False)
    prefix = cli_mapping.resolve_cli_prefix()
    assert prefix == [sys.executable, "-u", str(PROJECT_ROOT / "main.py")]


def test_cli_mapping_default_outputs_are_portable(monkeypatch, tmp_path):
    from gui import cli_mapping

    root = tmp_path / "portable-defaults"
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(root))
    values = cli_mapping.default_outputs([str(tmp_path / "somewhere" / "mod.jar")])
    assert Path(values["translate_output"]) == root / "translations"
    assert Path(values["pack_output"]) == root / "output"
    assert Path(values["scan_output"]) == root / "translations" / ".mc-lang-packer" / "scan-output"
    assert Path(values["scan_report"]) == root / "translations" / ".mc-lang-packer" / "scan-output" / "scan_report.json"
    assert Path(values["output_root"]) == root / "translations"
