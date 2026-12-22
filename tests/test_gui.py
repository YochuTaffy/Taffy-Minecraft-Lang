"""Offscreen GUI tests for the player-oriented translation/packing workflow."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from gui.main_window import MainWindow
from gui.pack_adapter import CONFLICT_MESSAGE, pack_identity
from gui.player_widgets import EntryInfoDialog, TranslationRow
from gui.translation_manifest import (
    MANIFEST_FILENAME,
    entry_details,
    entry_packability,
    delete_readable_entry,
    export_translation_manifest,
    load_manifest,
    manifest_file,
    mark_archived_readable_deleted,
    write_manifest_atomic,
)
from src.jar_scanner import scan_paths

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _make_jar(
    path: Path,
    modid: str,
    *,
    display: str = "Test Mod",
    cn_name: str | None = None,
    version: str = "1.4.5",
    keys: dict[str, str] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        'modLoader="javafml"',
        "[[mods]]",
        f'modId="{modid}"',
        f'displayName="{display}"',
        f'version="{version}"',
    ]
    if cn_name:
        lines.append(f'cn_name="{cn_name}"')
    payload = keys or {
        f"itemGroup.{modid}": display,
        f"item.{modid}.thing": f"Thing {modid}",
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("META-INF/mods.toml", "\n".join(lines) + "\n")
        archive.writestr(
            f"assets/{modid}/lang/en_us.json",
            json.dumps(payload, ensure_ascii=False),
        )
    return path


def _wait_idle(window: MainWindow, timeout: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        QTest.qWait(25)
        if not window.task_running and window.last_result is not None:
            QApplication.processEvents()
            return window.last_result
    raise AssertionError("GUI task did not finish in time")


@pytest.fixture
def window(qapp, tmp_path):
    win = MainWindow()
    win.download_root = tmp_path / "downloads"
    win.show()
    QApplication.processEvents()
    QTest.qWait(40)
    yield win
    runner = win._runner
    if runner is not None and runner.isRunning():
        win.cancel_task()
        runner.wait(5000)
    win.close()
    win.deleteLater()
    QApplication.processEvents()


def _build_translation_fixture(
    root: Path,
    tmp_path: Path,
    mods: list[dict[str, Any]],
    *,
    failed_modids: set[str] | None = None,
    translation_failed: bool = False,
) -> dict[str, Any]:
    """Create realistic scan+translation output and export the manifest."""

    root.mkdir(parents=True, exist_ok=True)
    failed_modids = failed_modids or set()
    jars = []
    results = []
    for item in mods:
        modid = item["modid"]
        jar = _make_jar(
            tmp_path / "sources" / item.get("filename", f"{modid}.jar"),
            modid,
            display=item.get("display", "Test Mod"),
            cn_name=item.get("cn_name"),
            version=item.get("version", "1.4.5"),
        )
        jars.append(jar)
        lang = item.get("language", "zh_cn")
        keys = item.get("keys", {f"item.{modid}.thing": f"物品{modid}"})
        draft = root / "translated" / modid / f"{lang}.json"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(json.dumps(keys, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for key, value in keys.items():
            failed = modid in failed_modids and key == next(iter(keys))
            results.append(
                {
                    "modid": modid,
                    "source_language": "en_us",
                    "target_language": lang,
                    "jar": jar.as_posix(),
                    "source_path": f"assets/{modid}/lang/en_us.json",
                    "target_path": f"assets/{modid}/lang/{lang}.json",
                    "format": "json",
                    "key": key,
                    "source_text": f"Source {key}",
                    "translated_text": value,
                    "status": "failed" if failed else "translated",
                    "cache_hit": False,
                    "validation": {"passed": not failed, "errors": [], "warnings": []},
                }
            )
    scan_report = scan_paths(jars, auto_modid=True)
    scan_dir = root / ".mc-lang-packer" / "scan-output"
    scan_dir.mkdir(parents=True, exist_ok=True)
    scan_path = scan_dir / "scan_report.json"
    scan_path.write_text(json.dumps(scan_report, ensure_ascii=False), encoding="utf-8")
    summary = {
        "total_items": len(results),
        "translated": len(results) - (1 if failed_modids else 0),
        "cached": 0,
        "skipped": 0,
        "failed": 1 if failed_modids else 0,
    }
    results_path = root / "translation_results.json"
    results_path.write_text(
        json.dumps(
            {"target_language": "zh_cn", "summary": summary, "results": results},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    manifest = export_translation_manifest(
        root,
        scan_report_path=scan_path,
        translation_results_path=results_path,
        translation_failed=translation_failed,
    )
    return {
        "root": root,
        "jars": jars,
        "scan": scan_path,
        "results": results_path,
        "manifest": manifest,
    }


def _load_fixture_into_window(
    window: MainWindow, fixture: dict[str, Any], *, mc_version: str = "1.20.1"
) -> dict[str, Any]:
    root = fixture["root"]
    window.set_translation_directory(str(root))
    window.pack_output_edit.setText(str(root.parent / "pack-output"))
    window.mc_version_edit.setText(mc_version)
    window.mc_version_edit.setText(mc_version)
    assert window._manifest is not None
    QApplication.processEvents()
    QTest.qWait(30)
    return window._manifest


def _entry_by_modid(window: MainWindow, modid: str) -> dict[str, Any]:
    return next(
        entry for entry in window._manifest_entries() if entry["mod_id"] == modid
    )


def _rename_fixture_jar(fixture: dict[str, Any], new_name: str) -> Path:
    old = fixture["jars"][0]
    new = old.with_name(new_name)
    old.rename(new)
    fixture["jars"][0] = new
    scan = json.loads(fixture["scan"].read_text(encoding="utf-8"))
    scan["jars"][0]["path"] = new.as_posix()
    scan["jars"][0]["filename"] = new.name
    fixture["scan"].write_text(json.dumps(scan, ensure_ascii=False), encoding="utf-8")
    results = json.loads(fixture["results"].read_text(encoding="utf-8"))
    for row in results["results"]:
        if row.get("jar") == old.as_posix():
            row["jar"] = new.as_posix()
    fixture["results"].write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
    return new


def _hover(row: TranslationRow, enter: bool = True) -> None:
    row.enterEvent(QEvent(QEvent.Type.Enter)) if enter else row.leaveEvent(
        QEvent(QEvent.Type.Leave)
    )
    QApplication.processEvents()
    QTest.qWait(40)


def _assert_row_geometry(row: TranslationRow, window: MainWindow, *, compact: bool) -> None:
    actions = row.actions
    assert 0 <= row.actions.x() < row.width()
    assert actions.x() + actions.width() <= row.width()
    assert row.content_widget.x() + row.content_widget.width() <= actions.x()
    assert row.info_button.isVisible()
    assert row.info_button.x() == 0
    rightmost = row.more_button if compact else row.delete_button
    assert rightmost.isVisible()
    assert rightmost.x() + rightmost.width() <= actions.width()
    assert all(
        button.x() + button.width() <= actions.width()
        for button in row.secondary_buttons
        if button.isVisible()
    )
    for label in (
        row.display_name_label,
        row.english_name_label,
        row.version_label,
        row.file_label,
        row.meta_primary_label,
        row.meta_secondary_label,
    ):
        assert label.x() + label.width() <= row.content_widget.width()
        assert label.x() >= 0
    viewport = window.translation_scroll.viewport()
    row_right = row.mapTo(viewport, QPoint(row.width(), 0)).x()
    assert row_right <= viewport.width()
    assert row.width() <= viewport.width()
    assert window.translation_scroll.horizontalScrollBarPolicy() == (
        Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    )


# ---------------------------------------------------------------------------
# Responsive translation-row action area / More menu (no QMenu popup in tests)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [(980, 720), (1240, 1080)])
def test_responsive_row_wide_hover_shows_all_actions_without_clipping(
    window, tmp_path, size
):
    fixture = _build_translation_fixture(
        tmp_path / "layout-wide",
        tmp_path,
        [
            {"modid": "alpha_mod", "display": "Alpha Mod", "cn_name": "阿尔法模组"},
            {"modid": "beta_mod", "display": "Beta Mod", "cn_name": "贝塔模组"},
        ],
    )
    _load_fixture_into_window(window, fixture)
    window.resize(*size)
    QApplication.processEvents()
    QTest.qWait(220)
    row = next(iter(window._translation_rows.values()))
    assert row.actions_mode == "wide"
    assert row.info_button.isVisible()
    assert not row.open_folder_button.isVisible()
    assert not row.open_file_button.isVisible()
    assert not row.delete_button.isVisible()
    assert not row.more_button.isVisible()
    _hover(row)
    assert row.info_button.isVisible()
    assert row.open_folder_button.isVisible()
    assert row.open_file_button.isVisible()
    assert row.delete_button.isVisible()
    assert not row.more_button.isVisible()
    _assert_row_geometry(row, window, compact=False)
    assert row.info_button.x() < row.open_folder_button.x() < row.open_file_button.x() < row.delete_button.x()
    assert row.delete_button.x() + row.delete_button.width() <= row.actions.width()
    assert row.delete_button.x() >= row.open_file_button.x() + row.open_file_button.width()
    # Info remains clickable and opens the details callback, not a blocking modal.
    captured: list[dict[str, Any]] = []
    window.entry_info_factory = lambda details: captured.append(dict(details))
    row.info_button.click()
    QApplication.processEvents()
    assert captured and captured[0]["mod_id"] in {"alpha_mod", "beta_mod"}
    _hover(row, enter=False)
    assert not row.open_folder_button.isVisible()
    assert not row.delete_button.isVisible()
    assert row.info_button.isVisible()
    assert not row.more_button.isVisible()


def test_responsive_row_narrow_860_uses_more_menu_and_keeps_info_clickable(
    window, tmp_path
):
    fixture = _build_translation_fixture(
        tmp_path / "layout-narrow",
        tmp_path,
        [
            {"modid": "alpha_mod", "display": "Alpha Mod", "cn_name": "阿尔法模组"},
            {"modid": "beta_mod", "display": "Beta Mod", "cn_name": "贝塔模组"},
        ],
    )
    _load_fixture_into_window(window, fixture)
    window.resize(860, 620)
    QApplication.processEvents()
    QTest.qWait(240)
    row = next(iter(window._translation_rows.values()))
    assert row.actions_mode == "compact"
    assert row.compact_actions is True
    assert row.info_button.isVisible()
    assert not row.more_button.isVisible()
    assert not any(button.isVisible() for button in row.secondary_buttons)
    _hover(row)
    assert row.info_button.isVisible()
    assert row.more_button.isVisible()
    assert not any(button.isVisible() for button in row.secondary_buttons)
    assert row.more_button.menu() is not None
    menu = row.more_menu
    assert menu is row.more_button.menu()
    assert [action.text() for action in menu.actions()] == [
        "打开所在文件夹",
        "打开文件",
        "删除",
    ]
    assert [action.text() for action in row.more_actions] == [
        button.text() for button in row.secondary_buttons
    ]
    for action, button in zip(row.more_actions, row.secondary_buttons):
        assert action.icon().cacheKey() == button.icon().cacheKey()
        assert action.shortcut() == button.shortcut()
        assert action.isEnabled() == button.isEnabled()
        assert action.isVisible()
    _assert_row_geometry(row, window, compact=True)
    assert row.info_button.x() < row.more_button.x()
    assert row.more_button.x() + row.more_button.width() <= row.actions.width()
    # Disabled state propagates to the menu action without opening the menu.
    row.delete_button.setEnabled(False)
    QApplication.processEvents()
    assert row.delete_action.isEnabled() is False
    assert row.open_folder_action.isEnabled() is True
    row.delete_button.setEnabled(True)
    QApplication.processEvents()
    assert row.delete_action.isEnabled() is True
    # Info button still opens information (injected callback, no modal dialog).
    captured: list[dict[str, Any]] = []
    window.entry_info_factory = lambda details: captured.append(dict(details))
    row.info_button.click()
    QApplication.processEvents()
    assert captured and captured[0]["mod_id"] in {"alpha_mod", "beta_mod"}
    _hover(row, enter=False)
    assert row.info_button.isVisible()
    assert not row.more_button.isVisible()
    assert not any(button.isVisible() for button in row.secondary_buttons)
    # The vertical list scrollbar does not overlap the action area.
    scrollbar = window.translation_scroll.verticalScrollBar()
    assert row.mapTo(window.translation_scroll.viewport(), QPoint(row.width(), 0)).x() <= window.translation_scroll.viewport().width()
    assert row.actions.x() + row.actions.width() <= row.width()
    _ = scrollbar


def test_responsive_threshold_recomputes_and_has_only_two_states(qapp):
    long_text = "超长中文名称" * 10
    entry = {
        "file_id": "long__zh_cn__001",
        "display_name": long_text,
        "english_name": "A Very Long English Display Name " * 3,
        "version": "1.4.5-beta.12+build.20261221",
        "mod_id": "long_mod_identifier_1234567890",
        "language": "zh_cn",
        "key_count": 12345,
        "status": "completed",
        "readable_file": long_text[:80] + "__zh_cn.json",
        "file_size": 987654321,
        "updated_at": "2026-12-21T15:30:00+08:00",
        "english_name_source": "local_metadata",
    }
    row = TranslationRow(entry)
    row.resize(900, 110)
    row.show()
    QApplication.processEvents()
    QTest.qWait(80)
    baseline_height = row.height()
    modes = []
    for width in (280, 320, 360, 400, 420, 426, 430, 438, 442, 444, 450, 500, 600, 800, 1000):
        row.resize(width, 110)
        QApplication.processEvents()
        QTest.qWait(30)
        row.refresh_actions_layout()
        _hover(row)
        margin = row.actions_layout.contentsMargins()
        outer_margin = row._outer.contentsMargins()
        required = (
            sum(button.sizeHint().width() for button in row.secondary_buttons)
            + row.actions_layout.spacing() * (len(row.secondary_buttons) - 1)
            + margin.left()
            + margin.right()
            + outer_margin.right()
        )
        expected_compact = width - row._left_info_min_width() < required
        assert row.needs_more_menu_for_width(width) is expected_compact
        assert row.actions_mode == ("compact" if expected_compact else "wide")
        assert row.more_button.isVisible() is expected_compact
        visibility = [button.isVisible() for button in row.secondary_buttons]
        assert visibility == (
            [False, False, False] if expected_compact else [True, True, True]
        )
        assert row.info_button.isVisible() is True
        assert 0 <= row.actions.x() < row.width()
        assert row.actions.x() + row.actions.width() <= row.width()
        assert row.content_widget.x() + row.content_widget.width() <= row.actions.x()
        rightmost = row.more_button if expected_compact else row.delete_button
        assert rightmost.x() + rightmost.width() <= row.actions.width()
        assert all(button.x() >= 0 for button in row.secondary_buttons)
        assert row.actions.width() == (
            row.info_button.sizeHint().width()
            + row.actions_layout.spacing()
            + (
                row.more_button.sizeHint().width()
                if expected_compact
                else sum(button.sizeHint().width() for button in row.secondary_buttons)
                + row.actions_layout.spacing() * 2
            )
        )
        assert abs(row.height() - baseline_height) <= 6
        assert row.display_name_label.text() == long_text
        assert row.english_name_label.text().startswith("A Very Long English")
        assert row.file_label.text().startswith("文件：")
        modes.append(row.actions_mode)
    assert "compact" in modes and "wide" in modes
    _hover(row, enter=False)
    assert row.info_button.isVisible()
    assert not any(button.isVisible() for button in row.secondary_buttons)
    assert not row.more_button.isVisible()
    row.close()
    QApplication.processEvents()


def test_more_menu_actions_match_icons_shortcuts_enabled_and_callback(qapp):
    entry = {
        "file_id": "menu__zh_cn__001",
        "display_name": "菜单模组",
        "english_name": "Menu Mod",
        "version": "1.0.0",
        "mod_id": "menu_mod",
        "language": "zh_cn",
        "key_count": 3,
        "status": "completed",
        "readable_file": "菜单模组__zh_cn.json",
        "file_size": 321,
        "updated_at": "2026-12-21T15:30:00+08:00",
    }
    row = TranslationRow(entry)
    row.resize(420, 110)
    style = QApplication.style()
    row.open_folder_button.setIcon(style.standardIcon(style.StandardPixmap.SP_DirIcon))
    row.open_file_button.setIcon(style.standardIcon(style.StandardPixmap.SP_FileIcon))
    row.delete_button.setIcon(style.standardIcon(style.StandardPixmap.SP_TrashIcon))
    row.open_folder_button.setShortcut("Ctrl+Shift+O")
    row.open_file_button.setShortcut("Ctrl+O")
    row.delete_button.setShortcut("Delete")
    row.delete_button.setEnabled(False)
    row.show()
    QApplication.processEvents()
    QTest.qWait(80)
    row.refresh_actions_layout()
    _hover(row)
    received: list[tuple[str, str]] = []
    row.open_folder_requested.connect(lambda fid: received.append(("folder", fid)))
    row.open_file_requested.connect(lambda fid: received.append(("file", fid)))
    row.delete_requested.connect(lambda fid: received.append(("delete", fid)))
    assert row.more_button.menu() is not None
    assert [action.text() for action in row.more_menu.actions()] == [
        "打开所在文件夹",
        "打开文件",
        "删除",
    ]
    for action, button in zip(row.more_actions, row.secondary_buttons):
        assert action.text() == button.text()
        assert action.icon().cacheKey() == button.icon().cacheKey()
        assert action.shortcut().toString() == button.shortcut().toString()
        assert action.shortcut().toString() != ""
        assert action.isEnabled() == button.isEnabled()
    assert row.delete_action.isEnabled() is False
    row.open_folder_action.trigger()
    row.open_file_action.trigger()
    row.delete_action.trigger()  # disabled: must not emit
    QApplication.processEvents()
    assert received == [("folder", "menu__zh_cn__001"), ("file", "menu__zh_cn__001")]
    row.delete_button.setEnabled(True)
    QApplication.processEvents()
    row.refresh_actions_layout()
    assert row.delete_action.isEnabled() is True
    row.delete_action.trigger()
    QApplication.processEvents()
    assert received[-1] == ("delete", "menu__zh_cn__001")
    # Never invoke QMenu.exec/popup in offscreen tests; menu object + actions suffice.
    assert all(action.isVisible() for action in row.more_menu.actions())
    row.close()
    QApplication.processEvents()


def test_long_text_and_scrollbar_do_not_overlap_action_area(window, tmp_path):
    long_cn = "这是一个非常非常非常长的中文模组显示名称用于测试省略号和按钮裁切布局"
    long_en = "A Very Long English Display Name Used For Layout Regression Testing"
    long_modid = "very_long_mod_identifier_for_layout_regression_1234567890"
    long_version = "1.4.5-beta.12+build.20261221"
    fixture = _build_translation_fixture(
        tmp_path / "layout-long",
        tmp_path,
        [
            {
                "modid": long_modid,
                "display": long_en,
                "cn_name": long_cn,
                "version": long_version,
                "keys": {"item.long.a": "甲"},
            },
            {"modid": "second_mod", "display": "Second Mod", "cn_name": "第二模组"},
            {"modid": "third_mod", "display": "Third Mod", "cn_name": "第三模组"},
            {"modid": "fourth_mod", "display": "Fourth Mod", "cn_name": "第四模组"},
        ],
    )
    _load_fixture_into_window(window, fixture)
    window.resize(860, 620)
    QApplication.processEvents()
    QTest.qWait(260)
    long_row = next(
        row for row in window._translation_rows.values() if row.display_name_label.text() == long_cn
    )
    scroll = window.translation_scroll
    assert scroll.verticalScrollBar().maximum() > 0
    assert long_row.display_name_label.text() == long_cn
    assert long_row.english_name_label.text() == long_en
    assert long_row.version_label.text() == f"v{long_version}"
    assert long_row.display_name_label.width() < long_row.display_name_label.fontMetrics().horizontalAdvance(long_cn)
    assert long_row.file_label.width() < long_row.file_label.fontMetrics().horizontalAdvance(long_row.file_label.text())
    assert long_row.meta_primary_label.width() < long_row.meta_primary_label.fontMetrics().horizontalAdvance(long_row.meta_primary_label.text())
    heights = {row.height() for row in window._translation_rows.values()}
    assert max(heights) - min(heights) <= 2
    assert 88 <= long_row.height() <= 120
    _hover(long_row)
    assert long_row.actions_mode == "compact"
    _assert_row_geometry(long_row, window, compact=True)
    # Scroll to bottom; every row + action area stays inside the viewport and
    # never collides with the vertical scrollbar.
    scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
    QApplication.processEvents()
    QTest.qWait(120)
    scrollbar = scroll.verticalScrollBar()
    assert scrollbar.isVisible()
    for row in window._translation_rows.values():
        viewport = scroll.viewport()
        mapped = row.mapTo(viewport, QPoint(0, 0))
        row_right = mapped.x() + row.width()
        assert row_right <= viewport.width()
        actions_right = row.actions.mapTo(viewport, QPoint(row.actions.width(), 0)).x()
        assert actions_right <= viewport.width()
    # Width changes recompute the mode and keep labels/actions intact.
    window.resize(980, 720)
    QApplication.processEvents()
    QTest.qWait(180)
    long_row = next(
        row for row in window._translation_rows.values() if row.display_name_label.text() == long_cn
    )
    _hover(long_row)
    assert long_row.actions_mode == "wide"
    for button in long_row.secondary_buttons:
        assert button.isVisible()
    _assert_row_geometry(long_row, window, compact=False)
    window.resize(1240, 1080)
    QApplication.processEvents()
    QTest.qWait(180)
    long_row = next(
        row for row in window._translation_rows.values() if row.display_name_label.text() == long_cn
    )
    _hover(long_row)
    assert long_row.actions_mode == "wide"
    _assert_row_geometry(long_row, window, compact=False)


# ---------------------------------------------------------------------------
# PCL filename_hint: list/info/default confirmation and explicit rename flow
# ---------------------------------------------------------------------------


def test_filename_hint_list_info_dialog_and_default_confirmation(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "hint-gui",
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    _load_fixture_into_window(window, fixture)
    entry = window._manifest["entries"][0]
    fid = entry["file_id"]
    assert entry["display_name"] == "矿工乐事"
    assert entry["display_name_source"] == "filename_hint"
    assert entry["display_name_confidence"] == 0.55
    assert entry["filename_name_candidate"] == "矿工乐事"
    assert entry["filename_name_raw"] == "[矿工乐事]"
    assert entry["filename_name_confirmed"] is False
    assert entry["readable_file"] == "矿工乐事__zh_cn.json"
    row = window._translation_rows[fid]
    assert row.display_name_label.text() == "矿工乐事"
    assert row.english_name_label.text() == "Miner's Delight"
    assert row.version_label.text() == "v1.4.5"
    assert "矿工乐事__zh_cn.json" in row.file_label.text()
    assert "miners_delight" in row.meta_primary_label.text()
    assert "翻译完成" in row.meta_primary_label.text()
    # The Chinese candidate is active by default even though unconfirmed.
    details = entry_details(window._translation_root(), entry)
    assert details["filename_needs_confirmation"] == "是"
    assert details["filename_warning"] == "文件名候选尚未由用户确认"
    dialog = EntryInfoDialog(details, parent=window)
    dialog.show()
    QApplication.processEvents()
    QTest.qWait(50)
    text = dialog.browser.toPlainText()
    for expected in (
        "原始文件名：[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar",
        "英文名称：Miner's Delight",
        "display_name_source：filename_hint",
        "显示名置信度：0.55",
        "filename_name_candidate：矿工乐事",
        "filename_name_raw：[矿工乐事]",
        "filename_name_confirmed：否（false）",
        "是否需要用户确认：是",
        "文件名候选尚未由用户确认",
        "模组 ID：miners_delight",
        "模组 ID 来源：",
    ):
        assert expected in text
    assert dialog.btn_confirm_filename.isVisible()
    assert not dialog.btn_use_filename.isVisible()  # readable already uses candidate
    assert not dialog.btn_archive_filename.isVisible()
    assert not dialog.btn_keep_old.isVisible()
    assert dialog.btn_archive_display.isVisible()
    assert not dialog.btn_mark_archived_deleted.isVisible()
    emitted: list[str] = []
    dialog.confirm_filename_requested.connect(emitted.append)
    dialog.btn_confirm_filename.click()
    QApplication.processEvents()
    assert emitted == [fid]
    dialog.close()
    # Actual explicit confirmation keeps source filename_hint / 0.55.
    assert window.confirm_filename_candidate(fid) is True
    updated = window._entry_by_id(fid)
    assert updated["display_name"] == "矿工乐事"
    assert updated["display_name_source"] == "filename_hint"
    assert updated["display_name_confidence"] == 0.55
    assert updated["filename_name_confirmed"] is True
    assert updated["readable_file"] == "矿工乐事__zh_cn.json"
    after = entry_details(window._translation_root(), updated)
    assert after["filename_needs_confirmation"] == "否"
    assert after["filename_warning"] == ""
    assert (window._translation_root() / "矿工乐事__zh_cn.json").is_file()


def test_filename_english_candidate_is_marked_as_filename_candidate_in_row(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "hint-english-marker",
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "",
                "filename": "[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    _load_fixture_into_window(window, fixture)
    entry = window._manifest["entries"][0]
    row = window._translation_rows[entry["file_id"]]
    assert row.display_name_label.text() == "矿工乐事"
    assert row.english_name_label.text() == "miners delight（文件名候选）"
    assert row.version_label.text() == "v1.4.5"
    assert entry["english_name_source"] == "filename_candidate"
    assert "英文名称来源：filename_candidate" in EntryInfoDialog(
        entry_details(window._translation_root(), entry)
    ).browser.toPlainText()


def test_filename_change_gui_buttons_and_use_new_candidate(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "hint-change-gui",
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    _load_fixture_into_window(window, fixture)
    entry = window._manifest["entries"][0]
    fid = entry["file_id"]
    old_readable = window._translation_root() / "矿工乐事__zh_cn.json"
    old_bytes = old_readable.read_bytes()
    assert window.confirm_filename_candidate(fid) is True
    _rename_fixture_jar(fixture, "[新名称] miners_delight-1.20.1.jar")
    export_translation_manifest(
        fixture["root"],
        scan_report_path=fixture["scan"],
        translation_results_path=fixture["results"],
    )
    window.reload_translation_directory()
    changed = window._entry_by_id(fid)
    assert changed["display_name"] == "矿工乐事"
    assert changed["display_name_source"] == "filename_hint"
    assert changed["display_name_confidence"] == 0.55
    assert changed["filename_name_candidate"] == "新名称"
    assert changed["filename_name_raw"] == "[新名称]"
    assert changed["filename_name_confirmed"] is False
    assert changed["readable_file"] == "矿工乐事__zh_cn.json"
    assert window._translation_rows[fid].display_name_label.text() == "矿工乐事"
    details = entry_details(window._translation_root(), changed)
    assert details["filename_needs_confirmation"] == "是"
    assert details["filename_warning"] == "文件名候选已变化，当前显示的是旧候选，请重新确认。"
    assert details["filename_target_differs"] is True
    dialog = EntryInfoDialog(details, parent=window)
    dialog.show()
    QApplication.processEvents()
    QTest.qWait(50)
    assert not dialog.btn_confirm_filename.isVisible()
    assert dialog.btn_use_filename.isVisible()
    assert dialog.btn_keep_old.isVisible()
    assert dialog.btn_archive_filename.isVisible()
    assert dialog.btn_archive_display.isVisible()
    dialog.use_filename_requested.connect(window.use_filename_candidate_for)
    dialog.btn_use_filename.click()
    QApplication.processEvents()
    QTest.qWait(80)
    dialog.close()
    used = window._entry_by_id(fid)
    assert used["display_name"] == "新名称"
    assert used["display_name_source"] == "filename_hint"
    assert used["display_name_confidence"] == 0.55
    assert used["filename_name_confirmed"] is True
    assert used["readable_file"] == "新名称__zh_cn.json"
    assert used["previous_readable_file"] == "矿工乐事__zh_cn.json"
    assert used["previous_readable_file_size"] == len(old_bytes)
    assert used["previous_readable_file_sha256"] == hashlib.sha256(old_bytes).hexdigest()
    assert not old_readable.exists()
    assert (window._translation_root() / "新名称__zh_cn.json").read_bytes() == old_bytes
    assert window._translation_rows[fid].display_name_label.text() == "新名称"
    assert "新名称" in window._translation_rows[fid].file_label.text()
    assert entry_details(window._translation_root(), used)["filename_needs_confirmation"] == "否"


def test_keep_old_name_choice_gui_becomes_user_override_and_survives_rescan(
    window, tmp_path
):
    fixture = _build_translation_fixture(
        tmp_path / "hint-keep-old-gui",
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    _load_fixture_into_window(window, fixture)
    entry = window._manifest["entries"][0]
    fid = entry["file_id"]
    window.confirm_filename_candidate(fid)
    _rename_fixture_jar(fixture, "[新名称] miners_delight-1.20.1.jar")
    export_translation_manifest(
        fixture["root"],
        scan_report_path=fixture["scan"],
        translation_results_path=fixture["results"],
    )
    window.reload_translation_directory()
    details = entry_details(window._translation_root(), window._entry_by_id(fid))
    assert details["filename_warning"] == "文件名候选已变化，当前显示的是旧候选，请重新确认。"
    dialog = EntryInfoDialog(details, parent=window)
    dialog.show()
    QApplication.processEvents()
    QTest.qWait(40)
    assert dialog.btn_keep_old.isVisible()
    dialog.keep_old_filename_requested.connect(window.keep_old_filename_display_for)
    dialog.btn_keep_old.click()
    QApplication.processEvents()
    QTest.qWait(80)
    dialog.close()
    kept = window._entry_by_id(fid)
    assert kept["display_name"] == "矿工乐事"
    assert kept["display_name_source"] == "user_override"
    assert kept["display_name_confidence"] == 1.0
    assert kept["filename_name_candidate"] == "新名称"
    assert kept["filename_name_confirmed"] is False
    assert kept["readable_file"] == "矿工乐事__zh_cn.json"
    assert window._translation_rows[fid].display_name_label.text() == "矿工乐事"
    _rename_fixture_jar(fixture, "[第三名称] miners_delight-1.20.1.jar")
    export_translation_manifest(
        fixture["root"],
        scan_report_path=fixture["scan"],
        translation_results_path=fixture["results"],
    )
    window.reload_translation_directory()
    final = window._entry_by_id(fid)
    assert final["display_name"] == "矿工乐事"
    assert final["display_name_source"] == "user_override"
    assert final["filename_name_candidate"] == "第三名称"
    assert final["readable_file"] == "矿工乐事__zh_cn.json"
    assert entry_details(window._translation_root(), final)["filename_needs_confirmation"] == "否"


def test_old_english_readable_gui_rename_conflict_cancel_auto_and_manual(
    window, tmp_path
):
    fixture = _build_translation_fixture(
        tmp_path / "hint-old-english-gui",
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "miners_delight-1.20.1-1.4.5-backport.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    _load_fixture_into_window(window, fixture)
    entry = window._manifest["entries"][0]
    fid = entry["file_id"]
    old_readable = window._translation_root() / "Miner's Delight__zh_cn.json"
    old_bytes = old_readable.read_bytes()
    assert entry["display_name_source"] == "fallback_english"
    _rename_fixture_jar(fixture, "[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar")
    export_translation_manifest(
        fixture["root"],
        scan_report_path=fixture["scan"],
        translation_results_path=fixture["results"],
    )
    window.reload_translation_directory()
    hinted = window._entry_by_id(fid)
    assert hinted["display_name"] == "矿工乐事"
    assert hinted["display_name_source"] == "filename_hint"
    assert hinted["filename_name_confirmed"] is False
    assert hinted["readable_file"] == "Miner's Delight__zh_cn.json"
    assert old_readable.is_file() and old_readable.read_bytes() == old_bytes
    assert not (window._translation_root() / "矿工乐事__zh_cn.json").exists()
    row = window._translation_rows[fid]
    assert row.display_name_label.text() == "矿工乐事"
    assert row.english_name_label.text() == "Miner's Delight"
    details = entry_details(window._translation_root(), hinted)
    assert details["readable_target_differs"] is True
    assert details["filename_target_differs"] is True
    dialog = EntryInfoDialog(details, parent=window)
    dialog.show()
    QApplication.processEvents()
    QTest.qWait(40)
    assert dialog.btn_confirm_filename.isVisible()
    assert dialog.btn_use_filename.isVisible()
    assert dialog.btn_archive_filename.isVisible()
    assert not dialog.btn_keep_old.isVisible()
    dialog.close()
    # Confirming only does not rename old English readable.
    assert window.confirm_filename_candidate(fid) is True
    assert window._entry_by_id(fid)["readable_file"] == "Miner's Delight__zh_cn.json"
    assert old_readable.is_file()
    occupied = window._translation_root() / "矿工乐事__zh_cn.json"
    occupied.write_text("occupied-by-someone-else", encoding="utf-8")
    window.rename_conflict_resolver = lambda entry, target: None
    assert window.use_filename_candidate_for(fid) is False
    assert occupied.read_text(encoding="utf-8") == "occupied-by-someone-else"
    assert old_readable.is_file()
    assert window._entry_by_id(fid)["readable_file"] == "Miner's Delight__zh_cn.json"
    window.rename_conflict_resolver = lambda entry, target: "auto_suffix"
    assert window.use_filename_candidate_for(fid) is True
    auto = window._entry_by_id(fid)
    assert auto["display_name"] == "矿工乐事"
    assert auto["display_name_source"] == "filename_hint"
    assert auto["filename_name_confirmed"] is True
    assert auto["readable_file"] == "矿工乐事 (miners_delight)__zh_cn.json"
    assert auto["previous_readable_file"] == "Miner's Delight__zh_cn.json"
    assert occupied.read_text(encoding="utf-8") == "occupied-by-someone-else"
    assert not old_readable.exists()
    assert (window._translation_root() / auto["readable_file"]).read_bytes() == old_bytes
    # Manual conflict resolution (player enters a different readable filename).
    occupied2 = window._translation_root() / "矿工乐事 v2__zh_cn.json"
    occupied2.write_text("occupied2", encoding="utf-8")
    window.rename_conflict_resolver = lambda entry, target: "手动指定名__zh_cn.json"
    assert window.set_entry_display_name(fid, "矿工乐事 v2") is True
    manual = window._entry_by_id(fid)
    assert manual["display_name"] == "矿工乐事 v2"
    assert manual["display_name_source"] == "user_override"
    assert manual["filename_name_confirmed"] is False
    assert manual["readable_file"] == "手动指定名__zh_cn.json"
    assert manual["previous_readable_file"] == "矿工乐事 (miners_delight)__zh_cn.json"
    assert occupied2.read_text(encoding="utf-8") == "occupied2"


def test_gui_archive_history_and_archive_delete_detection(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "archive-gui",
        tmp_path,
        [
            {
                "modid": "archive_mod",
                "display": "Archive Mod",
                "filename": "[归档模组] archive_mod-1.20.1.jar",
                "keys": {"item.archive_mod.a": "甲"},
            }
        ],
    )
    _load_fixture_into_window(window, fixture)
    fid = window._manifest["entries"][0]["file_id"]
    root = window._translation_root()
    assert window.archive_entry_with_display_name(fid, "归档 v2") is True
    first = window._entry_by_id(fid)
    assert first["display_name"] == "归档 v2"
    assert first["archived_readable_file"] == "归档模组__zh_cn.json"
    assert first["previous_readable_file"] is None
    assert first["archived_readable_file_status"] == "completed"
    assert first["status"] == "completed"
    archive1 = root / "归档模组__zh_cn.json"
    current1 = root / "归档 v2__zh_cn.json"
    assert archive1.is_file() and current1.is_file()
    details = entry_details(root, first)
    assert details["archived_readable_file_status"] == "completed"
    assert details["archived_exists"] is True
    assert details["archived_reason"] == "replaced_by_new_readable_file"
    dialog = EntryInfoDialog(details, parent=window)
    dialog.show()
    QApplication.processEvents()
    QTest.qWait(40)
    assert dialog.btn_mark_archived_deleted.isVisible()
    dialog.close()
    # Refresh detects the missing archived old file, never the current entry.
    archive1.unlink()
    window.reload_translation_directory(user_initiated=True)
    after_refresh = window._entry_by_id(fid)
    assert after_refresh["status"] == "completed"
    assert after_refresh["archived_readable_file_status"] == "deleted"
    assert after_refresh["archived_readable_file_deletion_method"] == "refresh"
    assert after_refresh["archived_readable_file_deleted_at"]
    assert current1.is_file()
    # Start-pack re-check records task_start and still allows the current entry.
    assert window.archive_entry_with_display_name(fid, "归档 v3") is True
    second = window._entry_by_id(fid)
    assert second["archived_readable_file"] == "归档 v2__zh_cn.json"
    assert second["previous_readable_file"] is None
    archive2 = root / "归档 v2__zh_cn.json"
    current2 = root / "归档 v3__zh_cn.json"
    assert archive2.is_file() and current2.is_file()
    archive2.unlink()
    window.clear_pack_selection()
    assert window.start_pack() is False
    task_checked = window._entry_by_id(fid)
    assert task_checked["archived_readable_file_status"] == "deleted"
    assert task_checked["archived_readable_file_deletion_method"] == "task_start"
    assert task_checked["status"] == "completed"
    assert "请先勾选至少一个翻译文件" in window.error_text()
    # Manual "标记为已删除" keeps current file; archived disk file isn't unlinked.
    assert window.archive_entry_with_display_name(fid, "归档 v4") is True
    manual_archive = root / window._entry_by_id(fid)["archived_readable_file"]
    assert manual_archive.is_file()
    assert window.mark_archived_entry_deleted(fid) is True
    manual = window._entry_by_id(fid)
    assert manual["status"] == "completed"
    assert manual["archived_readable_file_status"] == "deleted"
    assert manual["archived_readable_file_deletion_method"] == "manual"
    assert manual["archived_readable_file_deleted_at"]
    assert manual["archived_readable_file_deleted_sha256"] == manual["archived_readable_file_sha256"]
    assert manual_archive.is_file()
    assert (root / manual["readable_file"]).is_file()
    assert entry_packability(root, manual)[0] is True


def test_filename_hint_pack_keeps_modid_namespace_and_original_readable(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "hint-pack",
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar",
                "keys": {"item.miners_delight.a": "热可可", "item.miners_delight.b": "锅"},
            }
        ],
    )
    _load_fixture_into_window(window, fixture)
    root = window._translation_root()
    entry = window._manifest["entries"][0]
    readable = root / "矿工乐事__zh_cn.json"
    before = (readable.stat().st_size, readable.stat().st_mtime_ns, hashlib.sha256(readable.read_bytes()).hexdigest())
    window.select_all_pack_entries()
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    out = Path(window.collect_form_values()["pack_output"])
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert archive.namelist() == [
            "pack.mcmeta",
            "assets/miners_delight/lang/zh_cn.json",
        ]
        assert json.loads(archive.read("pack.mcmeta"))["pack"]["description"] == "mc-lang-pack"
        payload = json.loads(archive.read("assets/miners_delight/lang/zh_cn.json"))
        assert payload == {"item.miners_delight.a": "热可可", "item.miners_delight.b": "锅"}
    report = json.loads((out / "pack_report.json").read_text(encoding="utf-8"))
    mapping = report["selected_entries"][0]
    assert mapping["source_display_name"] == "矿工乐事"
    assert mapping["source_readable_file"] == readable.as_posix()
    assert mapping["mod_id"] == "miners_delight"
    assert mapping["adapted_file"] == "translated/miners_delight/zh_cn.json"
    assert mapping["pack_path"] == "assets/miners_delight/lang/zh_cn.json"
    assert report["all_source_files_preserved"] is True
    after = window._entry_by_id(entry["file_id"])
    assert after["mod_id"] == "miners_delight"
    assert after["internal_file"] == "translated/miners_delight/zh_cn.json"
    assert after["readable_file"] == "矿工乐事__zh_cn.json"
    assert after["display_name_source"] == "filename_hint"
    assert after["display_name_confidence"] == 0.55
    assert (readable.stat().st_size, readable.stat().st_mtime_ns, hashlib.sha256(readable.read_bytes()).hexdigest()) == before


# ---------------------------------------------------------------------------
# Layout / advanced settings / basic visibility
# ---------------------------------------------------------------------------


def test_player_layout_defaults_and_basic_controls(window):
    assert window.windowTitle() == "Minecraft 模组语言打包工具"
    assert window.size().width() == 980 and window.size().height() == 720
    assert window.minimumSize().width() == 860 and window.minimumSize().height() == 620
    assert window.step1_section.title_button.text() == "① 拖入模组"
    assert window.step2_section.title_button.text() == "② 翻译"
    assert window.step3_section.title_button.text() == "③ 打包资源包"
    assert window.step1_section.expanded is True
    assert window.step2_section.expanded is True
    assert window.step3_section.expanded is False
    assert window.drop_zone.title_label.text() == "将模组 JAR、ZIP、文件夹或混合内容拖到这里"
    assert window.btn_run_all.text() == "一键扫描、翻译并打包"
    assert window.btn_cancel.text() == "取消任务"
    assert window.btn_open_output.text() == "打开输出目录"
    assert window.btn_translate.text() == "开始翻译"
    assert window.pack_name_edit.text() == "mc-lang-pack"
    assert window.btn_pack.text() == "打包资源包（已选 0 个）"
    assert window.translation_list_section.title_button.text() == "翻译文件（0）"
    assert window.translation_empty_label.text() == "暂无翻译文件"
    assert window.translation_list_section.expanded is True
    # All advanced groups are collapsed by default.
    assert window.step1_advanced_panel.isHidden()
    assert window.translation_advanced_panel.isHidden()
    assert window.pack_advanced_panel.isHidden()
    # Basic player-facing translation area hides developer parameters.
    for widget in (
        window.backend_combo,
        window.target_language_edit,
        window.translate_dry_run_check,
        window.scan_output_edit,
        window.cache_file_edit,
        window.batch_size_spin,
    ):
        assert not widget.isVisible()
        # Every hidden developer widget lives under translation advanced.
        parent = widget.parentWidget()
        found = False
        while parent is not None:
            if parent is window.translation_advanced_panel:
                found = True
                break
            parent = parent.parentWidget()
        assert found
    # Pack basic area only has name/output/list; version/pack_format are advanced.
    assert not window.mc_version_edit.isVisible()
    assert not window.pack_dry_run_check.isVisible()
    assert not hasattr(window, "pack_format_spin")
    assert not hasattr(window, "translate_modid_edit")
    assert not hasattr(window, "pack_modid_edit")
    # Scan directory appears only in translation advanced settings.
    assert window.scan_output_edit.parentWidget() is not None
    parent = window.scan_output_edit.parentWidget()
    inside = False
    while parent is not None:
        if parent is window.translation_advanced_panel:
            inside = True
            break
        parent = parent.parentWidget()
    assert inside
    # Required advanced content exists.
    assert window.nested_policy_combo.count() == 1
    assert window.nonjar_policy_combo.count() == 1
    assert window.local_metadata_check.isChecked()
    assert window.modrinth_fallback_check.isChecked()
    assert "下载缓存" in [label.text() for label in window.findChildren(type(window.stage_label))]
    assert window.keep_modid_downloads_check.text() == "保留下载的候选模组文件"
    assert window.mc_version_edit.accessibleName() == "Minecraft 版本"
    labels = [label.text() for label in window.findChildren(type(window.stage_label))]
    assert "请填写目标游戏版本，例如 1.20.1。" in labels
    assert "Minecraft 版本" in labels
    # No second pack_format/version field in pack advanced.
    pack_advanced_texts = [label.text() for label in window.pack_advanced_panel.findChildren(type(window.stage_label))]
    assert "资源包格式" not in " ".join(pack_advanced_texts)
    assert window.step2_section.title_button.text() in [
        button.text() for button in window.findChildren(QPushButton)
    ]
    # Collapse/expand works for the three steps.
    window.step1_section.set_expanded(False)
    window.step2_section.set_expanded(False)
    window.step3_section.set_expanded(True)
    QApplication.processEvents()
    assert not window.step1_section.body.isVisible()
    assert not window.step2_section.body.isVisible()
    assert window.step3_section.body.isVisible()


def test_advanced_toggles_expand_required_sections(window):
    window.step3_section.set_expanded(True)
    QApplication.processEvents()
    window.step1_advanced_toggle.click()
    window.translation_advanced_toggle.click()
    window.pack_advanced_toggle.click()
    QApplication.processEvents()
    assert window.step1_advanced_panel.isVisible()
    assert window.translation_advanced_panel.isVisible()
    assert window.pack_advanced_panel.isVisible()
    # Pack advanced: only Minecraft version (no independent pack_format field),
    # target language, preview, retain extracted dir, report, checks, conflicts.
    assert window.mc_version_edit.isVisible()
    for widget in (
        window.pack_target_language_edit,
        window.pack_dry_run_check,
        window.keep_resource_pack_check,
        window.generate_pack_report_check,
        window.check_pack_keys_check,
        window.pack_conflict_policy_combo,
    ):
        assert widget.isVisible()
    assert window.pack_conflict_policy_combo.count() >= 2
    # Translation advanced contains readable naming and display/modid editors.
    for widget in (
        window.readable_naming_combo,
        window.btn_edit_display_name,
        window.btn_edit_modid,
    ):
        assert widget.isVisible()


# ---------------------------------------------------------------------------
# Input list / drag-drop / import
# ---------------------------------------------------------------------------


def test_import_mixed_types_rows_remove_and_clear(window, tmp_path):
    jar = _make_jar(tmp_path / "mods" / "A 模组.jar", "mod_a")
    zip_path = tmp_path / "mods" / "B 压缩包.zip"
    shutil.copy2(jar, zip_path)
    folder = tmp_path / "mods" / "文件夹"
    nested = folder / "嵌套 子目录"
    _make_jar(nested / "C.jar", "mod_c")
    unsupported = tmp_path / "mods" / "说明 文档.txt"
    unsupported.write_text("hello", encoding="utf-8")
    window.import_paths([str(jar), str(zip_path), str(folder), str(unsupported)])
    items = window.input_items()
    assert [item.kind for item in items] == ["JAR", "ZIP", "文件夹", "不支持"]
    assert [item.status for item in items] == ["待扫描"] * 4
    assert items[3].supported is False
    assert window.input_table.rowCount() == 4
    assert window.input_table.item(0, 1).text() == "JAR"
    assert window.input_table.item(1, 1).text() == "ZIP"
    assert window.input_table.item(2, 1).text() == "文件夹"
    assert window.input_table.item(3, 1).text() == "不支持"
    assert window.input_table.item(0, 0).text() == "A 模组.jar"
    assert window.input_table.cellWidget(0, 3).text() == "移除"
    assert "可处理 3 个" in window.input_summary.text()
    assert "不支持 1 个" in window.input_summary.text()
    # Removing a row only updates the pending list, never disk files.
    assert window.remove_input_item(items[0].item_id) is True
    assert [item.name for item in window.input_items()] == ["B 压缩包.zip", "文件夹", "说明 文档.txt"]
    assert jar.is_file()
    assert window.task_running is False
    window.clear_inputs()
    assert window.input_items() == []
    assert window.input_summary.text() == "尚未添加任何模组。"
    assert jar.is_file() and zip_path.is_file() and unsupported.is_file()


def test_drop_events_highlight_unicode_mixed_paths_and_no_auto_scan(window, tmp_path):
    folder = tmp_path / "拖入 中文 (路径)"
    jar = _make_jar(folder / "示例 模组.jar", "drop_mod")
    txt = folder / "readme.txt"
    txt.write_text("x", encoding="utf-8")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(jar)), QUrl.fromLocalFile(str(txt))])
    enter = QDragEnterEvent(
        QPoint(10, 10),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.drop_zone.dragEnterEvent(enter)
    assert enter.isAccepted()
    assert window.drop_zone.drag_active is True
    assert window.drop_zone.property("dragActive") is True
    drop = QDropEvent(
        QPointF(10, 10),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        QEvent.Type.Drop,
    )
    window.drop_zone.dropEvent(drop)
    QApplication.processEvents()
    assert window.drop_zone.drag_active is False
    assert [item.kind for item in window.input_items()] == ["JAR", "不支持"]
    assert window.task_running is False
    assert not (folder / "mc-lang-packer-output").exists()
    window.drop_zone.dragEnterEvent(enter)
    assert window.drop_zone.drag_active is True
    window.drop_zone.dragLeaveEvent(QDragLeaveEvent())
    assert window.drop_zone.drag_active is False


def test_empty_or_unsupported_only_input_reports_player_error(window, tmp_path):
    assert window.start_translation() is False
    assert "请先拖入模组" in window.error_text()
    txt = tmp_path / "only.txt"
    txt.write_text("x", encoding="utf-8")
    window.import_paths([str(txt)])
    assert window.start_translation() is False
    assert "至少添加一个可处理" in window.error_text()
    assert window.task_running is False
    assert window._manifest is None


# ---------------------------------------------------------------------------
# Automatic scan → translate → readable export → manifest → list refresh
# ---------------------------------------------------------------------------


def test_click_translate_automatically_scans_exports_manifest_and_refreshes(window, tmp_path):
    jar = _make_jar(
        tmp_path / "输入 中文 空格" / "演示 模组.jar",
        "demo_mod",
        display="Demo Mod",
        cn_name="演示模组",
        version="1.4.5",
        keys={
            "itemGroup.demo_mod": "Demo Mod",
            "item.demo_mod.a": "Thing %s",
            "item.demo_mod.b": "Other",
        },
    )
    window.import_paths([str(jar)])
    values = window.collect_form_values()
    # Scan directory is automatic and lives only in advanced settings.
    assert values["scan_output"].endswith(".mc-lang-packer\\scan-output") or values["scan_output"].endswith(".mc-lang-packer/scan-output")
    assert values["translate_output"]
    assert window.start_translation() is True
    manifest_path = Path(values["translate_output"]) / MANIFEST_FILENAME
    assert not manifest_path.exists()  # no empty manifest at task start
    result = _wait_idle(window)
    assert result["success"] is True
    assert result["failed_stage"] is None
    assert result["error"] is None
    assert [item["stage"] for item in result["stages"]] == ["scan", "translate"]
    assert manifest_path.is_file()
    manifest = load_manifest(values["translate_output"])
    entry = manifest["entries"][0]
    assert entry["mod_id"] == "demo_mod"
    assert entry["display_name"] == "演示模组"
    assert entry["english_name"] == "Demo Mod"
    assert entry["display_name_source"] == "local_metadata"
    assert entry["display_name_confidence"] == 1.0
    assert entry["metadata_file"] == "META-INF/mods.toml"
    assert entry["version"] == "1.4.5"
    assert entry["language"] == "zh_cn"
    assert entry["status"] == "completed"
    assert entry["json_valid"] is True
    assert entry["deleted_at"] is None
    assert entry["key_count"] == 3
    assert entry["source_mod"] == "演示 模组.jar"
    assert entry["source_mod_path"] == jar.resolve().as_posix()
    assert entry["readable_file"] == "演示模组__zh_cn.json"
    assert entry["internal_file"] == "translated/demo_mod/zh_cn.json"
    readable = Path(values["translate_output"]) / entry["readable_file"]
    internal = Path(values["translate_output"]) / entry["internal_file"]
    assert readable.is_file() and internal.is_file()
    assert readable.read_bytes() == internal.read_bytes()
    assert entry["sha256"] == hashlib.sha256(readable.read_bytes()).hexdigest()
    assert entry["file_size"] == readable.stat().st_size
    # Scan report actually exists at the automatic advanced location.
    assert Path(entry["scan_report_path"]).is_file()
    # UI list refreshed, stage3 now expandable/expanded, row status updated.
    assert window.translation_list_section.title_button.text() == "翻译文件（1）"
    assert "成功 1" in window.translation_counts_label.text()
    assert window.step3_section.expanded is True
    assert len(window._translation_rows) == 1
    row = next(iter(window._translation_rows.values()))
    assert row.display_name_label.text() == "演示模组"
    assert row.english_name_label.text() == "Demo Mod"
    assert "演示模组__zh_cn.json" in row.file_label.text()
    meta_text = " ".join(label.text() for label in row.meta_labels)
    assert "demo_mod" in meta_text and "zh_cn" in meta_text and "99" not in meta_text
    assert "3" in meta_text and "翻译完成" in meta_text
    assert [item.status for item in window.input_items()] == ["翻译完成"]
    log = window.log_edit.toPlainText()
    assert log.index("正在读取模组元数据") < log.index("[阶段] 翻译开始") < log.index("[清单] 已导出可读翻译文件")
    assert "已从 META-INF/mods.toml 识别模组 ID：demo_mod" in window.recognition_label.text()
    assert window.output_summary.text().count("翻译清单") == 1
    assert str(manifest_path) in window.output_summary.text() or manifest_path.as_posix() in window.output_summary.text()


def test_english_only_metadata_falls_back_without_inventing_chinese(window, tmp_path):
    jar = _make_jar(
        tmp_path / "in" / "english.jar",
        "english_mod",
        display="Miner's Delight",
        cn_name=None,
        keys={"itemGroup.english_mod": "Miner's Delight", "item.english_mod.a": "Thing"},
    )
    window.import_paths([str(jar)])
    assert window.start_translation()
    result = _wait_idle(window)
    assert result["success"] is True
    entry = window._manifest["entries"][0]
    assert entry["display_name_source"] == "fallback_english"
    assert entry["display_name_confidence"] is None
    assert entry["display_name"] == entry["english_name"] == "Miner's Delight"
    assert entry["readable_file"] == "Miner's Delight__zh_cn.json"
    assert entry["mod_id"] == "english_mod"
    # Mock translation marker is not Chinese; no fabricated Chinese name.
    assert "矿工乐事" not in entry["display_name"]
    assert entry["display_name_source"] != "extracted_from_lang"
    assert (Path(window.collect_form_values()["translate_output"]) / entry["readable_file"]).is_file()


def test_one_click_handles_zip_nested_folder_unsupported_and_packs_all(window, tmp_path):
    folder = tmp_path / "输入 (一键)"
    jar_a = _make_jar(folder / "A.jar", "mod_a", display="Alpha Mod", cn_name="阿尔法", keys={"item.mod_a.a": "甲", "item.mod_a.b": "乙"})
    nested = folder / "文件夹 外层" / "嵌套 子层"
    zip_path = nested / "B 模组.zip"
    _make_jar(zip_path, "mod_b", display="Beta Mod", cn_name="贝塔", keys={"item.mod_b.a": "丙"})
    jar_c = nested / "C.jar"
    _make_jar(jar_c, "mod_c", display="Gamma Mod", keys={"item.mod_c.a": "丁"})
    txt = folder / "说明.txt"
    txt.write_text("not a mod", encoding="utf-8")
    zip_before = zip_path.read_bytes()
    window.import_paths([str(jar_a), str(folder / "文件夹 外层"), str(txt)])
    window.mc_version_edit.setText("1.20.1")
    assert window.start_translation(one_click=True)
    result = _wait_idle(window)
    assert result["success"] is True
    assert [item["stage"] for item in result["stages"]] == ["scan", "translate", "pack"]
    assert window._manifest is not None
    entries = window._manifest["entries"]
    assert {e["mod_id"] for e in entries} == {"mod_a", "mod_b", "mod_c"}
    by_mod = {e["mod_id"]: e for e in entries}
    assert by_mod["mod_b"]["source_mod"] == "B 模组.zip"
    assert by_mod["mod_b"]["source_mod_path"] == zip_path.resolve().as_posix()
    assert by_mod["mod_a"]["display_name_source"] == "local_metadata"
    assert by_mod["mod_c"]["display_name_source"] == "fallback_english"
    assert by_mod["mod_c"]["readable_file"] == "Gamma Mod__zh_cn.json"
    assert zip_path.read_bytes() == zip_before  # ZIP source never modified
    # Selected all completed automatically for one-click.
    assert {e["mod_id"] for e in entries} == {
        e["mod_id"] for e in entries if e["file_id"] in result["selected_file_ids"]
    }
    out = Path(window.collect_form_values()["pack_output"])
    zip_out = out / "mc-lang-pack.zip"
    assert zip_out.is_file()
    with zipfile.ZipFile(zip_out) as archive:
        names = sorted(archive.namelist())
        assert names == [
            "assets/mod_a/lang/zh_cn.json",
            "assets/mod_b/lang/zh_cn.json",
            "assets/mod_c/lang/zh_cn.json",
            "pack.mcmeta",
        ]
        meta = json.loads(archive.read("pack.mcmeta"))
        assert meta["pack"]["description"] == "mc-lang-pack"
        assert meta["pack"]["pack_format"] == 15
        assert not any("__zh_cn" in name for name in names)
    rows = {item.name: item for item in window.input_items()}
    assert rows["A.jar"].status == "翻译完成"
    assert rows["文件夹 外层"].status == "翻译完成"
    assert rows["说明.txt"].status == "失败"
    assert "不支持" in rows["说明.txt"].reason
    report = json.loads((out / "pack_report.json").read_text(encoding="utf-8"))
    assert report["all_source_files_preserved"] is True
    assert len(report["selected_entries"]) == 3
    assert report["pack_name"] == "mc-lang-pack"
    # Original readable files remain after one-click pack.
    for entry in entries:
        assert (Path(window.collect_form_values()["translate_output"]) / entry["readable_file"]).is_file()
    assert "全部完成" in window.stage_label.text()
    assert "任务完成，但有警告" in window.error_text()  # unsupported file warning


def test_translation_api_failure_creates_no_empty_manifest(window, tmp_path, monkeypatch):
    monkeypatch.delenv("MC_GUI_MISSING_API_KEY", raising=False)
    jar = _make_jar(tmp_path / "in" / "fail.jar", "fail_mod", display="Fail Mod")
    window.import_paths([str(jar)])
    window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
    window.api_key_env_edit.setText("MC_GUI_MISSING_API_KEY")
    assert window.start_translation()
    result = _wait_idle(window)
    assert result["success"] is False
    assert result["failed_stage"] == "translate"
    translation_dir = Path(window.collect_form_values()["translate_output"])
    assert not (translation_dir / MANIFEST_FILENAME).exists()
    assert "失败" in window.stage_label.text()
    assert window.btn_translate.isEnabled()
    assert not window.btn_cancel.isEnabled()
    assert [item.status for item in window.input_items()] == ["失败"]


def test_translation_partial_failure_exports_failed_then_retry_completes(window, tmp_path, monkeypatch):
    jar = _make_jar(
        tmp_path / "in" / "partial.jar",
        "partial_mod",
        display="Partial Mod",
        cn_name="部分模组",
        keys={"item.partial_mod.a": "甲", "item.partial_mod.b": "乙"},
    )
    window.import_paths([str(jar)])
    script = tmp_path / "fake_partial_translate.py"
    monkeypatch.setenv("MC_TEST_JAR", jar.as_posix())
    payload = {
        "target_language": "zh_cn",
        "summary": {"total_items": 2, "translated": 1, "cached": 0, "skipped": 0, "failed": 1},
        "results": [
            {
                "modid": "partial_mod",
                "target_language": "zh_cn",
                "jar": jar.as_posix(),
                "key": "item.partial_mod.a",
                "source_text": "A",
                "translated_text": "甲",
                "status": "translated",
                "validation": {"passed": True, "errors": [], "warnings": []},
            },
            {
                "modid": "partial_mod",
                "target_language": "zh_cn",
                "jar": jar.as_posix(),
                "key": "item.partial_mod.b",
                "source_text": "B",
                "translated_text": "乙",
                "status": "failed",
                "validation": {"passed": False, "errors": ["placeholder_missing"], "warnings": []},
            },
        ],
    }
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "out = Path(os.environ['MC_TEST_TRANSLATE_OUT'])\n"
        "draft = out / 'translated' / 'partial_mod' / 'zh_cn.json'\n"
        "draft.parent.mkdir(parents=True, exist_ok=True)\n"
        "draft.write_text(json.dumps({'item.partial_mod.a': '甲', 'item.partial_mod.b': '乙'}, ensure_ascii=False), encoding='utf-8')\n"
        "payload = json.loads(os.environ['MC_TEST_PARTIAL_PAYLOAD'])\n"
        "(out / 'translation_results.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')\n"
        "(out / 'failed_translations.json').write_text(json.dumps({'items': [{'modid': 'partial_mod', 'key': 'item.partial_mod.b'}]}), encoding='utf-8')\n"
        "print('partial translation failed', file=sys.stderr, flush=True)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    real_builder = window.cli_builder

    def builder(stage, values):
        if stage == "translate":
            os.environ["MC_TEST_TRANSLATE_OUT"] = str(values["translate_output"])
            os.environ["MC_TEST_PARTIAL_PAYLOAD"] = json.dumps(payload, ensure_ascii=False)
            return [sys.executable, "-u", str(script)]
        return real_builder(stage, values)

    window.cli_builder = builder
    assert window.start_translation() is True
    result = _wait_idle(window)
    assert result["success"] is False
    assert result["failed_stage"] == "translate"
    root = Path(window.collect_form_values()["translate_output"])
    manifest = load_manifest(root)
    assert manifest is not None
    entry = manifest["entries"][0]
    assert entry["status"] == "failed"
    assert entry["json_valid"] is True
    assert entry["display_name"] == "部分模组"
    readable = root / entry["readable_file"]
    assert readable.is_file()
    assert entry["deleted_at"] is None
    assert "失败" in window.stage_label.text() and "翻译" in window.stage_label.text()
    assert "可重新翻译的失败条目" in window.error_text()
    assert window.pack_table.rowCount() == 1
    assert not (window.pack_table.item(0, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable)
    assert "翻译失败" in window.pack_table.item(0, 4).text()
    assert window.selected_file_ids() == []
    assert [item.status for item in window.input_items()] == ["失败"]
    # Replace the fake translator with a fully successful run; the same entry
    # must become completed and selectable again.
    payload["summary"]["failed"] = 0
    payload["summary"]["translated"] = 2
    payload["results"][1]["status"] = "translated"
    payload["results"][1]["validation"] = {"passed": True, "errors": [], "warnings": []}
    script.write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "out = Path(os.environ['MC_TEST_TRANSLATE_OUT'])\n"
        "draft = out / 'translated' / 'partial_mod' / 'zh_cn.json'\n"
        "draft.parent.mkdir(parents=True, exist_ok=True)\n"
        "draft.write_text(json.dumps({'item.partial_mod.a': '甲', 'item.partial_mod.b': '乙'}, ensure_ascii=False), encoding='utf-8')\n"
        "payload = json.loads(os.environ['MC_TEST_PARTIAL_PAYLOAD'])\n"
        "(out / 'translation_results.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')\n"
        "(out / 'failed_translations.json').unlink(missing_ok=True)\n"
        "print('partial translation succeeded', flush=True)\n",
        encoding="utf-8",
    )
    assert window.start_translation() is True
    result2 = _wait_idle(window)
    assert result2["success"] is True
    manifest2 = load_manifest(root)
    completed = manifest2["entries"][0]
    assert completed["file_id"] == entry["file_id"]
    assert completed["status"] == "completed"
    assert completed["deleted_at"] is None
    assert window._eligible_entries()[0]["file_id"] == entry["file_id"]
    window.mc_version_edit.setText("1.20.1")
    window.select_all_pack_entries()
    assert window.start_pack() is True
    packed = _wait_idle(window)
    assert packed["success"] is True
    assert (Path(window.collect_form_values()["pack_output"]) / "mc-lang-pack.zip").is_file()


# ---------------------------------------------------------------------------
# Translation list search/sort/info/open/delete/rename
# ---------------------------------------------------------------------------


def test_translation_list_search_sort_counts_info_and_open_actions(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [
            {"modid": "alpha_mod", "display": "Alpha Mod", "cn_name": "阿尔法模组", "version": "1.0.0"},
            {"modid": "beta_mod", "display": "Beta Mod", "cn_name": "贝塔模组", "version": "2.0.0"},
        ],
    )
    _load_fixture_into_window(window, fixture)
    assert window.translation_list_section.title_button.text() == "翻译文件（2）"
    counts = window.translation_counts_label.text()
    assert "共 2 个" in counts and "成功 2" in counts and "失败 0" in counts and "未确认 0" in counts
    assert len(window._translation_rows) == 2
    # Search across CN/EN/file/modid.
    for query, expected in (
        ("阿尔法", "alpha_mod"),
        ("Beta Mod", "beta_mod"),
        ("贝塔模组__zh_cn.json", "beta_mod"),
        ("alpha_mod", "alpha_mod"),
    ):
        window.set_translation_search(query)
        visible = window.visible_translation_entries()
        assert [entry["mod_id"] for entry in visible] == [expected]
        assert list(window._translation_rows) == [visible[0]["file_id"]]
    window.set_translation_search("no-such-thing")
    assert window.visible_translation_entries() == []
    assert window.translation_empty_label.text() == "没有匹配的翻译文件"
    assert window.translation_empty_label.isVisible()
    window.set_translation_search("")
    # Sort by mod id descending and by key count.
    window.set_translation_sort("mod_id", reverse=True)
    assert [e["mod_id"] for e in window.visible_translation_entries()] == ["beta_mod", "alpha_mod"]
    window.set_translation_sort("name", reverse=False)
    assert [e["mod_id"] for e in window.visible_translation_entries()] == [
        e["mod_id"]
        for e in sorted(window._manifest["entries"], key=lambda item: (item["display_name"], item["english_name"]))
    ]
    # Row hover reveals actions; info shows all real provenance fields.
    QApplication.processEvents()
    QTest.qWait(20)
    row = window._translation_rows[_entry_by_modid(window, "alpha_mod")["file_id"]]
    assert row.info_button.isVisible()
    assert not row.open_folder_button.isVisible()
    row.enterEvent(QEvent(QEvent.Type.Enter))
    assert row.open_folder_button.isVisible() and row.open_file_button.isVisible() and row.delete_button.isVisible()
    row.leaveEvent(QEvent(QEvent.Type.Leave))
    assert not row.open_folder_button.isVisible()
    captured: list[dict[str, Any]] = []
    window.entry_info_factory = lambda details: captured.append(dict(details))
    window._on_translation_row_activated(row.file_id)
    assert window.show_entry_info(row.file_id) is True
    details = captured[0]
    assert details["mod_id"] == "alpha_mod"
    assert details["readable_file"] == "阿尔法模组__zh_cn.json"
    assert details["display_name_source"] == "local_metadata"
    assert details["display_name_confidence"] == 1.0
    assert details["metadata_file"] == "META-INF/mods.toml"
    assert details["sha256"] == row.entry["sha256"]
    assert details["readable_path"] and Path(details["readable_path"]).is_file()
    assert details["internal_path"] and Path(details["internal_path"]).is_file()
    # Open folder/file hooks.
    opened_folders: list[tuple[Path, Path]] = []
    opened_files: list[Path] = []
    window.folder_opener = lambda directory, path: (opened_folders.append((directory, path)) or True)
    window.file_opener = lambda path: (opened_files.append(path) or True)
    assert window.open_entry_folder(row.file_id) is True
    assert window.open_entry_file(row.file_id) is True
    assert opened_folders[0][1].name == "阿尔法模组__zh_cn.json"
    assert opened_files[0].name == "阿尔法模组__zh_cn.json"


def test_delete_confirmation_exact_manifest_deleted_and_original_preserved(window, tmp_path, monkeypatch):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [{"modid": "delete_mod", "display": "Delete Mod", "cn_name": "删除模组"}],
    )
    _load_fixture_into_window(window, fixture)
    entry = window._manifest["entries"][0]
    root = fixture["root"]
    readable = root / entry["readable_file"]
    internal = root / entry["internal_file"]
    jar = fixture["jars"][0]
    jar_bytes = jar.read_bytes()
    internal_bytes = internal.read_bytes()
    old_size, old_sha = readable.stat().st_size, entry["sha256"]
    window.select_all_pack_entries()
    assert window.selected_file_ids() == [entry["file_id"]]
    # First answer "No" in the default confirmation; exact wording must be shown.
    seen_messages: list[str] = []

    def fake_question(parent, title, text, buttons, default):
        seen_messages.append(text)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", staticmethod(fake_question))
    assert window.delete_entry(entry["file_id"], confirm=True) is False
    assert seen_messages == ["删除的是翻译结果文件，不会删除原始模组。"]
    assert readable.is_file()
    loaded = load_manifest(root)
    assert loaded["entries"][0]["status"] == "completed"
    # Confirmed delete: manifest/deleted_at/file_size/sha kept, selection cleared.
    window.delete_confirmer = lambda file_id, item: True
    assert window.delete_entry(entry["file_id"], confirm=True) is True
    assert not readable.exists()
    assert internal.read_bytes() == internal_bytes
    assert jar.read_bytes() == jar_bytes
    loaded = load_manifest(root)
    deleted = loaded["entries"][0]
    assert deleted["status"] == "deleted"
    assert deleted["deleted_at"]
    assert deleted["deleted_at"] != "None"
    assert deleted["file_size"] == old_size
    assert deleted["sha256"] == old_sha
    assert deleted["deleted_at"] and deleted["updated_at"]
    assert window.selected_file_ids() == []
    assert window._selected_file_ids == set()
    assert window.translation_list_section.title_button.text() == "翻译文件（1）"
    assert "已删除 1" in window.translation_counts_label.text()
    # Entry still appears in the pack table, disabled, with deletion reason.
    assert window.pack_table.rowCount() == 1
    check_item = window.pack_table.item(0, 0)
    assert not (check_item.flags() & Qt.ItemFlag.ItemIsUserCheckable)
    assert "删除" in window.pack_table.item(0, 4).text()
    assert window.start_pack() is False
    assert "请先勾选至少一个翻译文件" in window.error_text()
    # Original JAR and stage-2 file are still present.
    assert jar.is_file() and internal.is_file()


def test_delete_then_retranslate_recreates_readable_and_completed(window, tmp_path):
    jar = _make_jar(
        tmp_path / "in" / "retry.jar",
        "retry_mod",
        display="Retry Mod",
        cn_name="重试模组",
        keys={"item.retry_mod.a": "甲"},
    )
    window.import_paths([str(jar)])
    assert window.start_translation()
    _wait_idle(window)
    entry = window._manifest["entries"][0]
    root = Path(window.collect_form_values()["translate_output"])
    window.delete_confirmer = lambda file_id, item: True
    assert window.delete_entry(entry["file_id"]) is True
    assert load_manifest(root)["entries"][0]["status"] == "deleted"
    assert not (root / entry["readable_file"]).exists()
    assert window.start_translation()
    result = _wait_idle(window)
    assert result["success"] is True
    loaded = load_manifest(root)
    revived = loaded["entries"][0]
    assert revived["file_id"] == entry["file_id"]
    assert revived["status"] == "completed"
    assert revived["deleted_at"] is None
    assert (root / revived["readable_file"]).is_file()
    assert window._translation_rows


def test_display_name_manual_override_updates_file_and_manifest_only(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [{"modid": "miners_delight", "display": "Miner's Delight", "cn_name": "矿工乐事"}],
    )
    _load_fixture_into_window(window, fixture)
    entry = window._manifest["entries"][0]
    root = fixture["root"]
    internal = root / entry["internal_file"]
    internal_before = internal.read_bytes()
    window._on_translation_row_activated(entry["file_id"])
    window.display_name_editor = lambda item: "新的 中文名"
    window._edit_active_display_name()
    loaded = load_manifest(root)
    updated = loaded["entries"][0]
    assert updated["display_name"] == "新的 中文名"
    assert updated["display_name_source"] == "user_override"
    assert updated["display_name_confidence"] == 1.0
    assert updated["mod_id"] == "miners_delight"
    assert updated["internal_file"] == entry["internal_file"]
    assert updated["readable_file"] == "新的 中文名__zh_cn.json"
    assert (root / updated["readable_file"]).is_file()
    assert not (root / entry["readable_file"]).exists()
    assert internal.read_bytes() == internal_before
    assert window._translation_rows
    assert "新的 中文名" in window._translation_rows[entry["file_id"]].display_name_label.text()


# ---------------------------------------------------------------------------
# Pack selection / eligibility / conflict / MC version
# ---------------------------------------------------------------------------


def test_pack_table_checkbox_rules_and_selection_controls(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [
            {"modid": "good_one", "display": "Good One", "cn_name": "好一"},
            {"modid": "good_two", "display": "Good Two", "cn_name": "好二"},
            {"modid": "failed_one", "display": "Failed One", "cn_name": "失败一", "keys": {"item.failed_one.a": "甲", "item.failed_one.b": "乙"}},
        ],
        failed_modids={"failed_one"},
    )
    root = fixture["root"]
    _load_fixture_into_window(window, fixture)
    # Delete readable for good_two -> disabled deleted.
    good_two = _entry_by_modid(window, "good_two")
    delete_readable_entry(root, good_two["file_id"], when="2026-12-21T12:10:00+08:00")
    # Corrupt readable for good_one -> disabled JSON invalid.
    good_one = _entry_by_modid(window, "good_one")
    (root / good_one["readable_file"]).write_text("{broken", encoding="utf-8")
    # Add a mod_id_unconfirmed root readable entry (legacy-style) to the manifest.
    manifest = load_manifest(root)
    unconfirmed = dict(good_one)
    unconfirmed.update(
        {
            "file_id": "unconfirmed__zh_cn__001",
            "readable_file": "未确认模组__zh_cn.json",
            "internal_file": "translated/unconfirmed/zh_cn.json",
            "mod_id": None,
            "display_name": "未确认模组",
            "english_name": "Unknown Mod",
            "display_name_source": "fallback_english",
            "display_name_confidence": None,
            "metadata_file": None,
            "version": None,
            "key_count": 1,
            "status": "mod_id_unconfirmed",
            "json_valid": True,
            "deleted_at": None,
            "error_message": "无法确认真实模组 ID，禁止自动打包",
        }
    )
    (root / unconfirmed["readable_file"]).write_text(json.dumps({"item.x.a": "值"}), encoding="utf-8")
    manifest["entries"].append(unconfirmed)
    manifest["entries"] = [
        item
        for item in manifest["entries"]
        if not (item["mod_id"] == "good_one" and item["file_id"] != good_one["file_id"])
    ]
    write_manifest_atomic(root, manifest)
    # Reload GUI from disk; corrupt file sync marks json_valid false.
    window.reload_translation_directory()
    entries = window._manifest_entries()
    assert {e["mod_id"] for e in entries} == {"good_one", "good_two", "failed_one", None}
    table = window.pack_table
    assert table.rowCount() == 4
    row_by_modid = {
        table.item(row, 2).text().split("\n")[-1]: row
        for row in range(table.rowCount())
    }
    status_by_modid = {
        table.item(row, 2).text().split("\n")[-1]: table.item(row, 4).text()
        for row in range(table.rowCount())
    }
    assert "JSON" in status_by_modid["good_one"]
    assert "删除" in status_by_modid["good_two"]
    assert "翻译失败" in status_by_modid["failed_one"]
    assert "未确认" in status_by_modid["未确认"]
    for modid in ("good_one", "good_two", "failed_one", "未确认"):
        row = row_by_modid[modid]
        assert not (table.item(row, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable)
    assert "可打包 0 个" in window.pack_count_label.text()
    assert window._eligible_entries() == []
    assert window.start_pack() is False
    assert window.error_text().strip() == "请先勾选至少一个翻译文件。"

    # Now test a healthy two-entry manifest for select all/none/invert.
    good_fixture = _build_translation_fixture(
        tmp_path / "healthy",
        tmp_path,
        [
            {"modid": "alpha_mod", "display": "Alpha Mod", "cn_name": "阿尔法"},
            {"modid": "beta_mod", "display": "Beta Mod", "cn_name": "贝塔"},
        ],
    )
    _load_fixture_into_window(window, good_fixture)
    assert window.pack_table.rowCount() == 2
    assert "可打包 2 个 · 已选 0 个" == window.pack_count_label.text()
    window.select_all_pack_entries()
    assert set(window.selected_file_ids()) == {
        e["file_id"] for e in window._manifest["entries"]
    }
    assert window.btn_pack.text() == "打包资源包（已选 2 个）"
    window.invert_pack_selection()
    assert window.selected_file_ids() == []
    window.set_pack_entry_checked(window._manifest["entries"][0]["file_id"], True)
    assert window.selected_file_ids() == [window._manifest["entries"][0]["file_id"]]
    window.invert_pack_selection()
    assert window.selected_file_ids() == [window._manifest["entries"][1]["file_id"]]
    window.clear_pack_selection()
    assert window.selected_file_ids() == []
    assert window.btn_pack.text() == "打包资源包（已选 0 个）"


def test_pack_selected_only_custom_name_report_and_original_files_retained(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "cn_name": "矿工乐事",
                "version": "1.4.5",
                "keys": {"item.miners_delight.a": "热可可", "item.miners_delight.b": "锅"},
            },
            {
                "modid": "other_mod",
                "display": "Other Mod",
                "cn_name": "其他模组",
                "keys": {"item.other_mod.a": "其他"},
            },
        ],
    )
    _load_fixture_into_window(window, fixture)
    root = fixture["root"]
    entries = window._manifest["entries"]
    target = _entry_by_modid(window, "miners_delight")
    other = _entry_by_modid(window, "other_mod")
    originals = {}
    for entry in entries:
        path = root / entry["readable_file"]
        originals[path] = (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
    window.set_pack_entry_checked(target["file_id"], True)
    window.pack_name_edit.setText("矿工乐事 汉化包: v1")
    window.mc_version_edit.setText("1.20.1")
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    output = Path(window.collect_form_values()["pack_output"])
    zip_path = output / "矿工乐事 汉化包 v1.zip"
    assert zip_path.is_file()
    assert (output / "mc-lang-pack.zip").exists() is False
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
        assert names == ["pack.mcmeta", "assets/miners_delight/lang/zh_cn.json"]
        assert not any("矿工乐事__zh_cn" in name for name in names)
        meta = json.loads(archive.read("pack.mcmeta"))
        assert meta["pack"]["description"] == "矿工乐事 汉化包: v1"
        assert meta["pack"]["pack_format"] == 15
        payload = json.loads(archive.read("assets/miners_delight/lang/zh_cn.json"))
        assert payload == {"item.miners_delight.a": "热可可", "item.miners_delight.b": "锅"}
    report = json.loads((output / "pack_report.json").read_text(encoding="utf-8"))
    assert report["zip_path"].endswith("矿工乐事 汉化包 v1.zip")
    assert report["zip_sha256"] == hashlib.sha256(zip_path.read_bytes()).hexdigest()
    assert report["pack_name"] == "矿工乐事 汉化包: v1"
    assert report["pack_format"] == 15
    assert report["summary"]["mods_packed"] == 1
    assert report["summary"]["successful_keys"] == 2
    assert len(report["selected_entries"]) == 1
    mapping = report["selected_entries"][0]
    assert mapping["file_id"] == target["file_id"]
    assert mapping["source_readable_file"] == (root / target["readable_file"]).as_posix()
    assert mapping["source_display_name"] == "矿工乐事"
    assert mapping["mod_id"] == "miners_delight"
    assert mapping["language"] == "zh_cn"
    assert mapping["adapted_file"] == "translated/miners_delight/zh_cn.json"
    assert mapping["pack_path"] == "assets/miners_delight/lang/zh_cn.json"
    assert mapping["key_count"] == 2
    assert mapping["status"] == "packed"
    assert [e["mod_id"] for e in report["unselected_entries"]] == ["other_mod"]
    assert report["zip_verification"]["valid"] is True
    assert report["zip_verification"]["readable_filenames_present"] == []
    assert report["all_source_files_preserved"] is True
    assert all(item["sha256_unchanged"] and item["mtime_unchanged"] for item in report["source_files_preserved"])
    assert report["placeholder_consistency"]["consistent"] is True
    assert report["missing_keys"] == [] and report["extra_keys"] == []
    assert report["resource_pack_retained"] is True
    assert (output / "resource_pack").is_dir()
    # Originals preserved byte-for-byte; stage-2 files intact.
    for path, (size, mtime_ns, sha) in originals.items():
        assert path.is_file()
        assert path.stat().st_size == size
        assert path.stat().st_mtime_ns == mtime_ns
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sha
    for entry in entries:
        assert (root / entry["internal_file"]).is_file()
    # Temp adapter directory has been cleaned.
    assert not Path(report["adapter_directory"]).exists()
    summary = window.output_summary.text()
    assert "矿工乐事 汉化包 v1.zip" in summary and "[已生成]" in summary
    assert "翻译清单" in summary and "_translation_manifest.json" in summary
    assert "全部完成" in window.stage_label.text()
    assert window.error_text() == ""


def test_pack_options_keep_resource_pack_false_and_no_report(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [{"modid": "option_mod", "display": "Option Mod", "cn_name": "选项模组"}],
    )
    _load_fixture_into_window(window, fixture)
    window.select_all_pack_entries()
    window.keep_resource_pack_check.setChecked(False)
    window.generate_pack_report_check.setChecked(False)
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    out = Path(window.collect_form_values()["pack_output"])
    assert (out / "mc-lang-pack.zip").is_file()
    assert not (out / "resource_pack").exists()
    assert not (out / "pack_report.json").exists()
    assert result["resource_pack_retained"] is False
    assert result.get("pack_report_written") is False
    assert result.get("pack_report") is not None
    assert result["pack_report"]["all_source_files_preserved"] is True
    assert (fixture["root"] / fixture["manifest"]["entries"][0]["readable_file"]).is_file()


def test_minecraft_version_required_mapped_and_no_pack_format_field(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [{"modid": "ver_mod", "display": "Ver Mod", "cn_name": "版本模组"}],
    )
    _load_fixture_into_window(window, fixture)
    window.select_all_pack_entries()
    window.mc_version_edit.setText("")
    assert window.start_pack() is False
    assert "请填写 Minecraft 版本" in window.error_text()
    window.mc_version_edit.setText("1.99.9")
    assert window.start_pack() is False
    assert "无法识别 Minecraft 版本" in window.error_text()
    assert "pack_format" in window.error_text()
    assert not hasattr(window, "pack_format_spin")
    # Valid version maps automatically via existing mapping (1.20.1 -> 15).
    window.mc_version_edit.setText("1.20.1")
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    assert result["pack_format"] == 15
    out = Path(window.collect_form_values()["pack_output"])
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        meta = json.loads(archive.read("pack.mcmeta"))
        assert meta["pack"]["pack_format"] == 15


def test_pack_with_no_selection_reports_exact_message(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [{"modid": "noselect_mod", "display": "NoSelect Mod", "cn_name": "未选模组"}],
    )
    _load_fixture_into_window(window, fixture)
    window.clear_pack_selection()
    assert window.start_pack() is False
    assert window.error_text().strip() == "请先勾选至少一个翻译文件。"
    assert window.task_running is False


def test_duplicate_modid_conflict_blocks_then_keep_first_policy(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [
            {"modid": "conflict_one", "display": "Conflict One", "cn_name": "冲突一"},
            {"modid": "conflict_two", "display": "Conflict Two", "cn_name": "冲突二"},
        ],
    )
    _load_fixture_into_window(window, fixture)
    entries = window._manifest["entries"]
    window.set_entry_modid(entries[1]["file_id"], "conflict_one")
    assert window._manifest is not None
    window.select_all_pack_entries()
    assert len(window.selected_file_ids()) == 2
    out = Path(window.collect_form_values()["pack_output"])
    assert window.start_pack() is False
    assert CONFLICT_MESSAGE in window.error_text()
    assert "取消打包" in window.error_text()
    assert not (out / "mc-lang-pack.zip").exists()
    assert window.task_running is False
    # Advanced conflict policy: keep only the first entry.
    index = window.pack_conflict_policy_combo.findData("keep_first")
    window.pack_conflict_policy_combo.setCurrentIndex(index)
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    report = json.loads((out / "pack_report.json").read_text(encoding="utf-8"))
    assert len(report["selected_entries"]) == 1
    assert report["selected_entries"][0]["mod_id"] == "conflict_one"
    assert report["dropped_conflict_file_ids"] == [entries[1]["file_id"]]
    assert report["modid_conflicts"]
    assert any(
        "重复模组 ID" in item.get("reason", "")
        for item in report["disabled_entries"]
    )
    assert report["all_source_files_preserved"] is True


# ---------------------------------------------------------------------------
# Reload / moved manifest / legacy recovery / remove-original-JAR packing
# ---------------------------------------------------------------------------


def test_reload_moved_copy_and_pack_after_original_jar_deleted(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "original-translation",
        tmp_path,
        [{"modid": "move_mod", "display": "Move Mod", "cn_name": "迁移模组"}],
    )
    source_root = fixture["root"]
    moved = tmp_path / "copied 翻译 目录"
    shutil.copytree(source_root, moved)
    shutil.rmtree(source_root)
    jar = fixture["jars"][0]
    jar.unlink()
    window.set_translation_directory(str(moved))
    assert window._manifest is not None
    entry = window._manifest["entries"][0]
    assert entry["mod_id"] == "move_mod"
    assert entry["source_mod_path"] == jar.resolve().as_posix()  # historical path
    assert Path(entry["source_mod_path"]).exists() is False
    assert window._manifest["translation_directory"] == source_root.resolve().as_posix()
    assert (moved / entry["readable_file"]).is_file()
    assert len(window._translation_rows) == 1
    window.mc_version_edit.setText("1.20.1")
    window.select_all_pack_entries()
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    zip_path = Path(window.collect_form_values()["pack_output"]) / "mc-lang-pack.zip"
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as archive:
        assert archive.namelist() == ["pack.mcmeta", "assets/move_mod/lang/zh_cn.json"]
    # No generated translated/ folder existed in the old root-only style; adapter
    # built from readable. Original readable stays untouched.
    assert (moved / entry["readable_file"]).is_file()


def test_legacy_internal_directory_recovers_readable_manifest_and_packs(window, tmp_path):
    root = tmp_path / "legacy-internal"
    draft = root / "translated" / "legacy_mod" / "zh_cn.json"
    draft.parent.mkdir(parents=True)
    payload = {"itemGroup.legacy_mod": "旧版模组", "item.legacy_mod.a": "甲"}
    draft.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    draft_before = draft.read_bytes()
    assert not (root / MANIFEST_FILENAME).exists()
    window.set_translation_directory(str(root))
    assert window._manifest is not None
    assert (root / MANIFEST_FILENAME).is_file()
    entry = window._manifest["entries"][0]
    assert entry["mod_id"] == "legacy_mod"
    assert entry["status"] == "completed"
    assert entry["display_name"] == "旧版模组"
    assert entry["display_name_source"] == "extracted_from_lang"
    assert entry["display_name_confidence"] == 0.8
    assert entry["readable_file"] == "旧版模组__zh_cn.json"
    assert (root / entry["readable_file"]).is_file()
    assert draft.read_bytes() == draft_before
    assert window.translation_list_section.title_button.text() == "翻译文件（1）"
    window.mc_version_edit.setText("1.20.1")
    window.select_all_pack_entries()
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    zip_path = Path(window.collect_form_values()["pack_output"]) / "mc-lang-pack.zip"
    with zipfile.ZipFile(zip_path) as archive:
        assert archive.namelist() == ["pack.mcmeta", "assets/legacy_mod/lang/zh_cn.json"]
        assert json.loads(archive.read("assets/legacy_mod/lang/zh_cn.json")) == payload


def test_legacy_root_only_and_unconfirmed_entries_are_selected_or_blocked(window, tmp_path):
    # Root-only readable with consistent key namespace: recover modid without
    # looking at the Chinese file name.
    root = tmp_path / "legacy-root"
    root.mkdir()
    readable = root / "矿工乐事__zh_cn.json"
    payload = {
        "itemGroup.recovered_mod": "矿工乐事",
        "item.recovered_mod.a": "甲",
        "block.recovered_mod.b": "乙",
    }
    readable.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    window.set_translation_directory(str(root))
    assert window._manifest is not None
    entry = window._manifest["entries"][0]
    assert entry["mod_id"] == "recovered_mod"
    assert entry["status"] == "completed"
    assert entry["readable_file"] == "矿工乐事__zh_cn.json"
    assert not (root / "translated").exists()
    window.mc_version_edit.setText("1.20.1")
    window.select_all_pack_entries()
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    out = Path(window.collect_form_values()["pack_output"])
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert archive.namelist() == ["pack.mcmeta", "assets/recovered_mod/lang/zh_cn.json"]
    assert readable.is_file()
    # Unconfirmed: multiple namespaces + misleading Chinese filename.
    bad_root = tmp_path / "legacy-unconfirmed"
    bad_root.mkdir()
    bad = bad_root / "矿工乐事__zh_cn.json"
    bad.write_text(
        json.dumps(
            {
                "item.one_mod.a": "甲",
                "item.two_mod.b": "乙",
                "plain_without_namespace": "丙",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    window.set_translation_directory(str(bad_root))
    manifest = window._manifest
    assert manifest is not None
    bad_entry = manifest["entries"][0]
    assert bad_entry["mod_id"] is None
    assert bad_entry["status"] == "mod_id_unconfirmed"
    assert bad_entry["readable_file"] == "矿工乐事__zh_cn.json"
    assert window.pack_table.rowCount() == 1
    assert not (window.pack_table.item(0, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable)
    assert "未确认" in window.pack_table.item(0, 4).text()
    assert window.start_pack() is False
    assert "请先勾选至少一个翻译文件" in window.error_text()


def test_remove_input_and_delete_original_jar_still_packs_from_manifest(window, tmp_path):
    jar = _make_jar(
        tmp_path / "in" / "detach.jar",
        "detach_mod",
        display="Detach Mod",
        cn_name="脱离模组",
        keys={"item.detach_mod.a": "甲"},
    )
    window.import_paths([str(jar)])
    assert window.start_translation()
    _wait_idle(window)
    entry = window._manifest["entries"][0]
    root = Path(window.collect_form_values()["translate_output"])
    readable = root / entry["readable_file"]
    before = readable.read_bytes()
    assert window.remove_input_item(window.input_items()[0].item_id) is True
    jar.unlink()
    assert not jar.exists()
    window.mc_version_edit.setText("1.20.1")
    window.select_all_pack_entries()
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    assert readable.read_bytes() == before
    zip_path = Path(window.collect_form_values()["pack_output"]) / "mc-lang-pack.zip"
    with zipfile.ZipFile(zip_path) as archive:
        assert archive.namelist() == ["pack.mcmeta", "assets/detach_mod/lang/zh_cn.json"]


# ---------------------------------------------------------------------------
# Cancellation / docs / logs
# ---------------------------------------------------------------------------


def test_cancel_during_slow_translate_preserves_existing_manifest_and_cleans_temp(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [{"modid": "cancel_mod", "display": "Cancel Mod", "cn_name": "取消模组"}],
    )
    jar = _make_jar(tmp_path / "in" / "slow.jar", "slow_mod", display="Slow Mod", cn_name="慢模组")
    window.import_paths([str(jar)])
    _load_fixture_into_window(window, fixture)
    root = fixture["root"]
    manifest_before = (root / MANIFEST_FILENAME).read_bytes()
    readable_before = (root / "取消模组__zh_cn.json").read_bytes()
    slow = tmp_path / "slow_translate.py"
    slow.write_text(
        "import sys, time\n"
        "print('SLOW TRANSLATE READY', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    real_builder = window.cli_builder

    def builder(stage, values):
        if stage == "translate":
            return [sys.executable, "-u", str(slow)]
        return real_builder(stage, values)

    window.cli_builder = builder
    assert window.start_translation() is True
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        QApplication.processEvents()
        QTest.qWait(25)
        if "SLOW TRANSLATE READY" in window.log_edit.toPlainText():
            break
    else:
        raise AssertionError("slow translate did not start")
    assert window.task_running is True
    assert not window.btn_translate.isEnabled()
    assert window.btn_cancel.isEnabled()
    assert window.cancel_task() is True
    result = _wait_idle(window, timeout=15)
    assert result["cancelled"] is True
    assert result["success"] is False
    assert "任务已取消，正在写入的文件可能不完整。" in window.error_text()
    assert "已取消" in window.stage_label.text()
    assert window.btn_translate.isEnabled() and window.btn_run_all.isEnabled()
    assert not window.btn_cancel.isEnabled()
    assert (root / MANIFEST_FILENAME).read_bytes() == manifest_before
    assert (root / "取消模组__zh_cn.json").read_bytes() == readable_before
    # Old slow-mod row marked failed; prior completed rows remain as loaded.
    rows = {item.name: item for item in window.input_items()}
    assert rows["slow.jar"].status == "失败"
    assert any(entry["mod_id"] == "cancel_mod" for entry in window._manifest["entries"])
    assert window._task_context is None
    # No worker threads left behind.
    assert not [
        thread.name
        for thread in threading.enumerate()
        if thread.name.startswith("mc-lang-packer-") and thread.is_alive()
    ]
    # No task workspace leftovers under the injected download root.
    download_root = window.download_root
    if download_root.exists():
        assert not any(path.name.startswith("task-") for path in download_root.iterdir())


def test_cancel_during_pack_cleans_adapter_and_writes_no_final_zip(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [{"modid": "pack_cancel_mod", "display": "Pack Cancel Mod", "cn_name": "打包取消模组"}],
    )
    _load_fixture_into_window(window, fixture)
    window.select_all_pack_entries()
    slow = tmp_path / "slow_pack.py"
    slow.write_text(
        "import time\n"
        "print('SLOW PACK READY', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    window.cli_builder = lambda stage, values: [sys.executable, "-u", str(slow)]
    assert window.start_pack() is True
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        QApplication.processEvents()
        QTest.qWait(20)
        if "SLOW PACK READY" in window.log_edit.toPlainText():
            break
    else:
        raise AssertionError("slow pack did not start")
    ctx = window._task_context
    assert ctx is not None and ctx.get("pack_adapter") is not None
    adapter_dir = Path(ctx["pack_adapter"].adapter_dir)
    assert adapter_dir.is_dir()
    out = Path(window.collect_form_values()["pack_output"])
    assert window.cancel_task() is True
    result = _wait_idle(window, timeout=15)
    assert result["cancelled"] is True
    assert result["success"] is False
    assert "任务已取消，正在写入的文件可能不完整。" in window.error_text()
    assert "已取消" in window.stage_label.text()
    assert not adapter_dir.exists()
    assert not (out / "mc-lang-pack.zip").exists()
    loaded = load_manifest(fixture["root"])
    assert loaded["entries"][0]["status"] == "completed"
    assert (fixture["root"] / loaded["entries"][0]["readable_file"]).is_file()
    assert window.btn_pack.isEnabled() and window.btn_translate.isEnabled()
    assert not window.btn_cancel.isEnabled()
    assert window._task_context is None


def test_empty_resource_pack_name_falls_back_to_default(window, tmp_path):
    fixture = _build_translation_fixture(
        tmp_path / "translation",
        tmp_path,
        [{"modid": "empty_name_mod", "display": "Empty Name Mod", "cn_name": "空名模组"}],
    )
    _load_fixture_into_window(window, fixture)
    window.pack_name_edit.setText("   ")
    window.select_all_pack_entries()
    assert window.start_pack() is True
    result = _wait_idle(window)
    assert result["success"] is True
    out = Path(window.collect_form_values()["pack_output"])
    assert (out / "mc-lang-pack.zip").is_file()
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        meta = json.loads(archive.read("pack.mcmeta"))
        assert meta["pack"]["description"] == "mc-lang-pack"
    report = json.loads((out / "pack_report.json").read_text(encoding="utf-8"))
    assert report["pack_name"] == "mc-lang-pack"
    assert report["zip_filename"] == "mc-lang-pack.zip"


def test_log_ansi_redaction_copy_save_and_clear(window, tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-super-secret-gui-value")
    window.append_log(
        "\x1b[31merror\x1b[0m key=sk-super-secret-gui-value "
        "Authorization: Bearer abcdef1234567890 "
        "download=C:/Temp/task-abcdef123456/mc-lang-pack.zip"
    )
    text = window.log_edit.toPlainText()
    assert "\x1b" not in text
    assert "sk-super-secret-gui-value" not in text
    assert "abcdef1234567890" not in text
    assert "task-abcdef123456" in text
    assert window.copy_log() == text
    assert QApplication.clipboard().text() == text
    target = tmp_path / "日志 (测试).log"
    window.save_log_to(target)
    assert target.read_text(encoding="utf-8") == text
    window.clear_log()
    assert window.log_edit.toPlainText() == ""
