"""New v5.1 tests: bundled resource path, app icon and release build config.

Existing tests are intentionally untouched; these tests only cover the new
read-only resource resolver and icon/release metadata.
"""

from __future__ import annotations

import ast
import struct
import sys
from pathlib import Path

import pytest

from src import app_paths


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ICO_PATH = PROJECT_ROOT / "assets" / "app.ico"
REQUIRED_ICO_SIZES = {
    (16, 16),
    (24, 24),
    (32, 32),
    (48, 48),
    (64, 64),
    (128, 128),
    (256, 256),
}


def _ico_directory_sizes(path: Path) -> set[tuple[int, int]]:
    """Parse the ICO directory without requiring Pillow at test time."""

    raw = path.read_bytes()
    reserved, image_type, count = struct.unpack_from("<HHH", raw, 0)
    assert reserved == 0
    assert image_type == 1  # icon, not cursor
    sizes: set[tuple[int, int]] = set()
    for index in range(count):
        width, height = struct.unpack_from("<BB", raw, 6 + index * 16)
        sizes.add((width or 256, height or 256))
    return sizes


def test_resource_path_in_source_mode_uses_project_root(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    assert app_paths.is_frozen() is False
    resolved = app_paths.resource_path("assets/app.ico")
    assert resolved == PROJECT_ROOT / "assets" / "app.ico"
    assert resolved.is_file()
    # PathLike inputs behave the same as strings.
    assert app_paths.resource_path(Path("assets") / "app.ico") == resolved


def test_resource_path_in_frozen_mode_uses_meipass_not_exe_dir(monkeypatch, tmp_path):
    exe_dir = tmp_path / "portable"
    exe_dir.mkdir()
    exe = exe_dir / "Taffy Minecraft Lang.exe"
    exe.write_bytes(b"gui")
    meipass = tmp_path / "_MEIicon123"
    (meipass / "assets").mkdir(parents=True)
    (meipass / "assets" / "app.ico").write_bytes(b"ico")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)

    resolved = app_paths.resource_path("assets/app.ico")
    assert app_paths.is_frozen() is True
    assert resolved == meipass / "assets" / "app.ico"
    assert resolved != exe_dir / "assets" / "app.ico"
    assert resolved.read_bytes() == b"ico"


def test_app_ico_contains_all_seven_required_sizes():
    assert ICO_PATH.is_file()
    sizes = _ico_directory_sizes(ICO_PATH)
    assert sizes == REQUIRED_ICO_SIZES
    assert len(sizes) == 7
    # The file also has a real 256px frame (not a placeholder/stub).
    raw = ICO_PATH.read_bytes()
    _reserved, _type, count = struct.unpack_from("<HHH", raw, 0)
    assert count == 7
    assert len(raw) > 10_000


def test_gui_spec_keeps_original_parameters_and_only_renames_gui_output():
    spec_path = PROJECT_ROOT / "mc-lang-packer-gui.spec"
    source = spec_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    calls = {
        node.func.id: node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "Analysis" in calls and "EXE" in calls
    assert "COLLECT" not in calls  # still onefile (no onedir COLLECT)
    assert "collect_submodules('src')" in source
    assert "collect_submodules('gui')" in source

    exe_kwargs = {kw.arg: kw.value for kw in calls["EXE"].keywords}
    assert ast.literal_eval(exe_kwargs["name"]) == "Taffy Minecraft Lang"
    assert ast.literal_eval(exe_kwargs["icon"]) == "assets/app.ico"
    assert ast.literal_eval(exe_kwargs["console"]) is False  # --windowed equivalent

    analysis_kwargs = {kw.arg: kw.value for kw in calls["Analysis"].keywords}
    assert ast.literal_eval(analysis_kwargs["binaries"]) == []
    assert ast.literal_eval(analysis_kwargs["excludes"]) == []
    datas = ast.literal_eval(analysis_kwargs["datas"])
    assert ("config.example.json", ".") in datas
    assert ("dist/mc-lang-packer.exe", ".") in datas
    assert ("assets/app.ico", "assets") in datas
    assert analysis_kwargs["hiddenimports"] is not None

    # CLI spec remains its own artifact with its original name/entry.
    cli_source = (PROJECT_ROOT / "mc-lang-packer.spec").read_text(encoding="utf-8")
    cli_tree = ast.parse(cli_source)
    cli_exe = next(
        node
        for node in ast.walk(cli_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "EXE"
    )
    cli_kwargs = {kw.arg: kw.value for kw in cli_exe.keywords}
    assert ast.literal_eval(cli_kwargs["name"]) == "mc-lang-packer"
    assert "icon" not in cli_kwargs
    assert "assets/app.ico" not in cli_source


def test_qapplication_main_window_and_dialogs_use_new_icon(qapp):
    import main_gui
    from gui.api_key_dialogs import (
        DeleteSavedKeyDialog,
        DisclaimerDialog,
        QAHelpDialog,
        SaveKeyRiskDialog,
        SecurityInfoDialog,
        SwitchToSessionDialog,
    )
    from gui.main_window import MainWindow

    app = main_gui._create_application()
    app_icon = app.windowIcon()
    assert app_icon.isNull() is False
    assert REQUIRED_ICO_SIZES.issubset(
        {(size.width(), size.height()) for size in app_icon.availableSizes()}
    )

    window = MainWindow()
    try:
        assert not window.windowIcon().isNull()
        # The product/display title must stay exactly the original text.
        assert window.windowTitle() == "Minecraft 模组语言打包工具"
        for dialog_class in (
            QAHelpDialog,
            SaveKeyRiskDialog,
            DeleteSavedKeyDialog,
            SwitchToSessionDialog,
            SecurityInfoDialog,
            DisclaimerDialog,
        ):
            dialog = dialog_class(window)
            try:
                assert not dialog.windowIcon().isNull(), dialog_class.__name__
            finally:
                dialog.close()
    finally:
        window.close()
