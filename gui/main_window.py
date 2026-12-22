"""Player-facing three-step PySide6 GUI for Minecraft mod language packs.

The window scans/translates through the existing ``main.py`` CLI in subprocesses,
exports player-readable JSON plus a self-contained manifest, and adapts only the
checked translations into a temporary ``translated/<modid>/<lang>.json`` tree
before invoking the existing pack service.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from PySide6.QtCore import QProcess, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QCloseEvent, QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from src import api_key_store
from src.api_config import ApiConfigError, apply_api_overrides, load_api_config
from src.connection_test import (
    MOCK_MESSAGE,
    MSG_401,
    MSG_402,
    MSG_403,
    MSG_429,
    MSG_NETWORK,
    SOURCE_ENV,
    SOURCE_INPUT,
    SOURCE_SAVED,
    TEST_NO_KEY_MESSAGE,
    TRANSLATION_NO_KEY_MESSAGE,
    ConnectionTestResult,
    NoApiKeyError,
    resolve_test_key,
)
from src.resource_pack_builder import map_mc_version_to_pack_format
from src.app_paths import (
    cache_dir,
    config_file,
    data_root,
    demo_cache_file,
    demo_output_dir,
    demo_translations_dir,
    ensure_data_dirs,
    load_ui_state,
    logs_dir,
    output_dir,
    resource_path,
    temp_dir,
    translations_dir,
)
from src.task_isolation import (
    demo_marker_active,
    real_marker_active,
)

from .cli_mapping import (
    MODID_CONFIRMATION_EXIT,
    PACK_REPORT_FILENAME,
    TRANSLATION_RESULTS_FILENAME,
    UNABLE_TO_CONFIRM_MESSAGE,
    build_cli_command,
    default_outputs,
    resolved_scan_report,
    validate_stage_plan,
)
from .display_names import is_valid_language, normalize_display_text
from .api_key_dialogs import (
    DeleteSavedKeyDialog,
    DisclaimerDialog,
    QAHelpDialog,
    SaveKeyRiskDialog,
    SecurityInfoDialog,
    SwitchToSessionDialog,
)
from .connection_test_worker import ConnectionTestThread
from .input_validation import format_size
from .modid_dialog import ModidSelectionDialog
from .pack_adapter import (
    CONFLICT_MESSAGE,
    AdapterContext,
    PackSelectionError,
    build_pack_report,
    build_pack_failure_report,
    build_selection_adapter,
    pack_identity,
    write_pack_report,
)
from .player_widgets import (
    CollapsibleSection,
    DropZone,
    EntryInfoDialog,
    TranslationRow,
    format_timestamp,
)
from .runner import StageSpec, TaskRunner, redact_sensitive
from .theme import apply_theme, add_shadow
from .translation_manifest import (
    MANIFEST_FILENAME,
    STATUS_LABELS,
    ManifestError,
    ReadableFileTargetExistsError,
    archive_readable_file,
    confirm_filename_name,
    delete_readable_entry,
    entry_details,
    entry_packability,
    export_translation_manifest,
    filter_and_sort_entries,
    internal_path,
    keep_old_filename_display,
    load_manifest,
    load_or_recover_manifest,
    manifest_file,
    mark_archived_readable_deleted,
    readable_path,
    rename_readable_file,
    set_display_name,
    set_entry_modid,
    summarize_entries,
    use_filename_candidate,
)


SCAN_CN = "扫描"
TRANSLATE_CN = "翻译"
PACK_CN = "打包"
_RECOGNITION_PHRASES = (
    "正在读取模组元数据",
    "本地未找到模组 ID",
    "正在下载候选版本文件",
    "已确认模组 ID",
    "已从 ",
    "发现多个候选模组 ID",
)
_SKIP_DIR_NAMES = frozenset(
    {
        ".mc-lang-packer",
        ".git",
        "__pycache__",
        ".pytest_cache",
        "mc-lang-packer-output",
    }
)
DEMO_MODE_BANNER = (
    "当前是演示模式：演示结果只是占位内容，只用于验证流程，不是真正翻译，不能用于游戏。"
)
DEMO_RESULTS_NEED_REAL = (
    "当前显示的是演示模式占位结果，不能用于游戏。"
    "请点击“开始翻译”用 DeepSeek 重新翻译后再打包。"
)
CREDENTIAL_UNAVAILABLE_MESSAGE = (
    "当前电脑无法安全保存 Key。请选择“仅本次使用”模式，或检查系统安全存储是否正常。"
)
CREDENTIAL_SAVE_ERROR_MESSAGE = (
    "无法访问 Windows 安全存储（凭据管理器）。可能是系统策略限制或权限不足。"
    "请使用仅本次使用模式，或将 Key 配置到系统环境变量。"
)
CREDENTIAL_DELETE_ERROR_MESSAGE = (
    "无法删除已保存的 Key。请稍后重试；如果问题持续，请检查 Windows 凭据管理器或系统安全存储设置。"
)
DEMO_PACK_BLOCK_MESSAGE = (
    "当前列表是演示模式的占位结果，不能用于游戏。"
    "请先点击“开始翻译”用 DeepSeek 重新翻译，再打包。"
)
API_TEST_REQUIRED_HINT = "填写 API Key 后可以测试连接。"


@dataclass
class InputItem:
    item_id: int
    path: str
    name: str
    kind: str  # JAR | ZIP | 文件夹 | 不支持
    supported: bool
    status: str = "待扫描"
    reason: str = ""
    archive_count: int = 0


@dataclass
class ArchiveRef:
    scan_path: str
    original_path: str
    item_id: int
    kind: str


class MainWindow(QMainWindow):
    """Three collapsible steps on the left and status/logs/errors on the right."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        startup_notices: Sequence[str] = (),
        auto_open_guide: bool = False,
    ) -> None:
        super().__init__(parent)
        apply_theme(QApplication.instance())
        self.setWindowTitle("Minecraft 模组语言打包工具")
        self.setWindowIcon(QIcon(str(resource_path("assets/app.ico"))))
        self.setMinimumSize(860, 620)
        self.resize(980, 720)

        self._runner: TaskRunner | None = None
        self._task_context: dict[str, Any] | None = None
        self._active_values: dict[str, Any] | None = None
        self._active_stages: list[str] = []
        self._closing = False
        self._last_error = ""
        self.task_running = False
        self.last_result: dict[str, Any] | None = None
        self.last_paths: dict[str, str] = {}
        self.last_metrics: dict[str, Any] = {}
        self._next_item_id = 1
        self._input_items: list[InputItem] = []
        self._archive_refs: list[ArchiveRef] = []
        self._manifest: dict[str, Any] | None = None
        self._selected_file_ids: set[str] = set()
        self._active_file_id: str | None = None
        self._translation_rows: dict[str, TranslationRow] = {}
        self._pack_rows: dict[str, int] = {}
        self._updating_pack_table = False
        self._auto_translation = ""
        self._auto_pack = ""
        self._auto_scan = ""
        self._loaded_root = ""
        self._source_map: dict[str, str] = {}
        self._last_pack_report: dict[str, Any] | None = None
        self._last_adapter: AdapterContext | None = None
        self._preview_mode = False
        self.startup_notices = [str(item) for item in startup_notices]
        self._auto_open_guide = bool(auto_open_guide)
        self._guide_auto_open_attempted = False
        self._last_guide_dialog: Any = None
        self._last_security_dialog: Any = None
        self._last_disclaimer_dialog: Any = None
        # API-key UI state.  The full key only lives in the password input,
        # the in-memory saved copy and (during one HTTP request) a worker.
        self._saved_api_key: str | None = None
        self._api_key_scope = "session"  # "session" | "permanent"
        self._api_key_loaded_from_store = False
        self._api_key_echo_visible = False
        self._loading_api_key = False
        self._credential_available = True
        self._credential_unavailable_reason = ""
        self._credential_technical_detail = ""
        self._connection_test_thread: ConnectionTestThread | None = None
        self._connection_test_running = False
        self._last_backend = "mock"
        self._real_workspace_paths: dict[str, str] | None = None
        self._last_connection_test_result: ConnectionTestResult | None = None
        # Creating the six data directories is idempotent; failure raises
        # AppPathsError and is handled by main_gui's critical dialog path.
        self.portable_dirs = ensure_data_dirs()
        # The TXT handbook is created by the GUI startup path (not by the
        # lower-level portable bootstrap) so path/config initialization tests
        # keep their original six-entry contract.  It is create-only: an
        # existing/edited handbook is never overwritten.
        self.handbook_path = data_root() / "使用说明.txt"
        try:
            from src.qa_content import ensure_handbook_file

            self._handbook_info = ensure_handbook_file(data_root())
        except Exception as exc:  # noqa: BLE001 - never block the GUI on TXT
            self._handbook_info = {
                "path": str(self.handbook_path),
                "created": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            self.startup_notices.append(
                "使用说明.txt 未能生成；程序仍可使用，内置“使用说明”窗口不受影响。"
            )
        self.download_root = temp_dir()
        self.log_file_path = logs_dir() / "gui.log"
        self.modid_selector: Any = None
        self.cli_builder = build_cli_command
        # Injectable UI hooks keep tests deterministic without modal dialogs.
        self.delete_confirmer: Callable[[str, Mapping[str, Any]], bool] | None = None
        self.display_name_editor: Callable[[Mapping[str, Any]], str | None] | None = None
        self.modid_editor: Callable[[Mapping[str, Any]], str | None] | None = None
        self.folder_opener: Callable[[Path, Path], bool] | None = None
        self.file_opener: Callable[[Path], bool] | None = None
        self.entry_info_factory: Callable[[Mapping[str, Any]], Any] | None = None
        # A conflict resolver receives (entry, target_filename) and returns
        # ``"auto_suffix"``, a manual .json filename, or None/"cancel".
        self.rename_conflict_resolver: Callable[
            [Mapping[str, Any], str], str | None
        ] | None = None
        # New v5 injectable hooks for deterministic dialog tests.
        self.save_key_risk_confirmer: Callable[[], bool] | None = None
        self.switch_scope_confirmer: Callable[[], str] | None = None
        self.delete_saved_key_confirmer: Callable[[], bool] | None = None
        self.guide_dialog_factory: Callable[[QWidget | None], Any] = QAHelpDialog
        self.security_dialog_factory: Callable[[QWidget | None], Any] = SecurityInfoDialog
        self.disclaimer_dialog_factory: Callable[[QWidget | None], Any] = DisclaimerDialog
        self.connection_test_thread_factory: Any = ConnectionTestThread

        self._build_ui()
        self._connect_signals()
        self._last_backend = self.backend_combo.currentData() or "mock"
        self._set_busy(False)
        self._apply_portable_defaults()
        self._init_api_key_state()
        self._initialize_backend_workspace()
        self._update_api_key_ui()
        self._refresh_backend_warning()
        self._log_portable_startup()
        self._refresh_output_summary()

    def _apply_portable_defaults(self) -> None:
        """Point GUI defaults at the sibling ``mc-lang-packer-data`` tree."""

        translation = str(translations_dir())
        pack_output = str(output_dir())
        scan_output = self._default_scan_output_for(translation)
        self.translate_output_edit.setText(translation)
        self._auto_translation = translation
        self.pack_output_edit.setText(pack_output)
        self._auto_pack = pack_output
        self.scan_output_edit.setText(scan_output)
        self._auto_scan = scan_output
        self.cache_file_edit.setText(str(cache_dir() / "translation_cache.json"))
        config = config_file()
        if config.is_file():
            self.config_edit.setText(str(config))

    def _append_log_file(self, text: str) -> None:
        """Append a redacted line to ``<data_root>/logs/gui.log``; UI-safe."""

        try:
            path = self.log_file_path
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(f"[{stamp}] {text}\n")
        except OSError:
            pass

    def _log_portable_startup(self) -> None:
        self._append_log_file("===== GUI 启动（便携数据目录） =====")
        self.append_log(f"[数据目录] {data_root()}")
        self.append_log(f"[翻译目录] {self.translate_output_edit.text().strip()}")
        self.append_log(f"[输出目录] {self.pack_output_edit.text().strip()}")
        self.append_log(f"[缓存] {self.cache_file_edit.text().strip()}")
        if self._is_demo_workspace():
            self.append_log(
                f"[演示隔离] 当前使用独立演示目录；演示缓存：{demo_cache_file()}"
            )
        self.append_log(f"[临时目录] {temp_dir()}")
        self.append_log(f"[日志] {self.log_file_path}")
        handbook = data_root() / "使用说明.txt"
        self.append_log(
            f"[使用说明] {handbook}" + ("（已存在）" if handbook.is_file() else "（将在启动时补齐）")
        )
        config = config_file()
        self.append_log(
            f"[配置] {config}" + ("（已加载）" if config.is_file() else "（尚未初始化，将由首次启动生成）")
        )
        for notice in self.startup_notices:
            self.append_log("[便携数据] " + notice)

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------
    def _named(self, widget: QWidget, name: str, accessible: str | None = None) -> QWidget:
        widget.setObjectName(name)
        if accessible:
            widget.setAccessibleName(accessible)
        return widget

    def _line_edit(self, name: str, placeholder: str = "", text: str = "") -> QLineEdit:
        edit = QLineEdit()
        self._named(edit, name, placeholder or name)
        edit.setPlaceholderText(placeholder)
        edit.setText(text)
        return edit

    def _spin(
        self,
        name: str,
        minimum: int,
        maximum: int,
        default: int,
        *,
        special: str | None = None,
    ) -> QSpinBox:
        spin = QSpinBox()
        self._named(spin, name)
        spin.setRange(minimum, maximum)
        spin.setValue(default)
        if special:
            spin.setSpecialValueText(special)
        return spin

    def _double_spin(
        self,
        name: str,
        minimum: float,
        maximum: float,
        default: float,
        *,
        decimals: int = 2,
        step: float = 0.1,
        special: str | None = None,
    ) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        self._named(spin, name)
        spin.setDecimals(decimals)
        spin.setRange(minimum, maximum)
        spin.setSingleStep(step)
        spin.setValue(default)
        if special:
            spin.setSpecialValueText(special)
        return spin

    def _check(self, name: str, text: str, *, checked: bool = False) -> QCheckBox:
        check = QCheckBox(text)
        self._named(check, name, text)
        check.setChecked(checked)
        return check

    def _button(
        self,
        name: str,
        text: str,
        *,
        primary: bool = False,
        danger: bool = False,
        link: bool = False,
    ) -> QPushButton:
        button = QPushButton(text)
        self._named(button, name, text)
        if primary:
            button.setProperty("primary", True)
        if danger:
            button.setProperty("danger", True)
        if link:
            button.setProperty("link", True)
        return button

    def _browse_button(self, name: str) -> QPushButton:
        return self._button(name, "浏览…")

    def _card(self, title: str | None = None) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(6)
        if title:
            heading = QLabel(title)
            heading.setObjectName("sectionStep")
            layout.addWidget(heading)
        return card, layout

    def _wire_toggle(self, toggle: QToolButton, panel: QWidget) -> None:
        def apply(checked: bool) -> None:
            panel.setVisible(bool(checked))
            toggle.setArrowType(
                Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow
            )

        toggle.setCheckable(True)
        toggle.setChecked(False)
        toggle.setArrowType(Qt.ArrowType.RightArrow)
        toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        toggle.toggled.connect(apply)
        panel.setVisible(False)

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(9)

        header = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(0)
        title = QLabel("Minecraft 模组语言打包工具")
        title.setObjectName("appTitle")
        subtitle = QLabel("拖入模组，识别模组 ID，扫描、翻译并生成可直接使用的资源包。")
        subtitle.setObjectName("appSubtitle")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        header.addLayout(titles, 1)
        self.btn_run_all = self._button(
            "btn_run_all", "一键扫描、翻译并打包", primary=True
        )
        self.btn_run_all.setMinimumHeight(38)
        add_shadow(self.btn_run_all, blur=20, y_offset=3, alpha=45)
        self.btn_cancel = self._button("btn_cancel", "取消任务", danger=True)
        self.btn_open_output = self._button("btn_open_output", "打开输出目录")
        self.btn_help_guide = self._button("btn_help_guide", "使用说明")
        self.btn_help_guide.setToolTip("打开首次使用向导和 Q&A 使用说明")
        header.addWidget(self.btn_run_all)
        header.addWidget(self.btn_cancel)
        header.addWidget(self.btn_open_output)
        header.addWidget(self.btn_help_guide)
        root.addLayout(header)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)

        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)
        # Keep enough room for the always-visible right status/log/error column
        # at 860x620; the row itself adapts to its measured width.
        left_scroll.setMinimumWidth(420)
        left_column = QWidget()
        left_layout = QVBoxLayout(left_column)
        left_layout.setContentsMargins(0, 0, 6, 0)
        left_layout.setSpacing(8)
        left_layout.addWidget(self._build_step1())
        left_layout.addWidget(self._build_step2())
        left_layout.addWidget(self._build_step3())
        left_layout.addStretch(1)
        left_scroll.setWidget(left_column)
        self.left_scroll = left_scroll
        splitter.addWidget(left_scroll)

        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(4, 0, 0, 0)
        right_layout.setSpacing(8)
        right_layout.addWidget(self._build_status_card())
        right_layout.addWidget(self._build_output_card())
        right_layout.addWidget(self._build_log_card(), 1)
        right_layout.addWidget(self._build_error_card())
        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, 55)
        splitter.setStretchFactor(1, 45)
        splitter.setSizes([540, 440])
        root.addWidget(splitter, 1)

    def _build_step1(self) -> CollapsibleSection:
        section = CollapsibleSection(
            "① 拖入模组", expanded=True, object_name="step1Section"
        )
        self.step1_section = section
        self.drop_zone = DropZone()
        self.drop_zone.setAccessibleName("拖拽 JAR、ZIP、文件夹或混合内容到此处")
        section.add_widget(self.drop_zone)

        row = QHBoxLayout()
        row.setSpacing(7)
        self.btn_select_files = self._button("btn_select_files", "选择文件")
        self.btn_select_folder = self._button("btn_select_folder", "选择文件夹")
        self.btn_clear_inputs = self._button("btn_clear_inputs", "清空")
        self.btn_clear_inputs.setProperty("link", True)
        row.addWidget(self.btn_select_files)
        row.addWidget(self.btn_select_folder)
        row.addStretch(1)
        row.addWidget(self.btn_clear_inputs)
        section.add_layout(row)

        self.input_summary = QLabel("尚未添加任何模组。")
        self.input_summary.setObjectName("mutedHint")
        self.input_summary.setWordWrap(True)
        section.add_widget(self.input_summary)

        self.input_table = QTableWidget(0, 4)
        self._named(self.input_table, "input_table", "已添加项目")
        self.input_table.setHorizontalHeaderLabels(["名称", "类型", "状态", "操作"])
        self.input_table.verticalHeader().setVisible(False)
        self.input_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.input_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.input_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.input_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        header = self.input_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.input_table.setColumnWidth(3, 68)
        self.input_table.setMinimumHeight(36)
        self.input_table.setMaximumHeight(140)
        self.input_table.setVisible(False)
        section.add_widget(self.input_table)

        self.step1_advanced_toggle = QToolButton()
        self._named(self.step1_advanced_toggle, "step1_advanced_toggle", "模组导入高级设置")
        self.step1_advanced_toggle.setText("模组导入高级设置")
        section.add_widget(self.step1_advanced_toggle)
        self.step1_advanced_panel = self._build_import_advanced_panel()
        section.add_widget(self.step1_advanced_panel)
        self._wire_toggle(self.step1_advanced_toggle, self.step1_advanced_panel)
        # Common aliases for callers/tests.
        self.import_advanced_toggle = self.step1_advanced_toggle
        self.import_advanced_panel = self.step1_advanced_panel
        return section

    def _build_import_advanced_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("importAdvancedPanel")
        grid = QGridLayout(panel)
        grid.setContentsMargins(0, 2, 0, 2)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)
        self.nested_policy_combo = QComboBox()
        self.nested_policy_combo.addItem("仅记录嵌套 JAR，不展开", "record_only")
        self.nonjar_policy_combo = QComboBox()
        self.nonjar_policy_combo.addItem("保留在列表并标记为不支持", "retain_unsupported")
        self.local_metadata_check = self._check(
            "local_metadata_check", "启用本地元数据解析（严格模式）", checked=True
        )
        self.modrinth_fallback_check = self._check(
            "modrinth_fallback_check",
            "本地无法识别时使用 Modrinth 联网识别",
            checked=True,
        )
        self.local_metadata_check.setEnabled(False)
        self.modrinth_fallback_check.setEnabled(False)
        self.keep_modid_downloads_check = self._check(
            "keep_modid_downloads_check", "保留下载的候选模组文件"
        )
        self.keep_downloads_check = self.keep_modid_downloads_check
        self.download_cache_label = QLabel(str(self.download_root))
        self.download_cache_label.setWordWrap(True)
        self.download_cache_label.setObjectName("mutedHint")
        self.confidence_rules_label = QLabel(
            "标准元数据 1.00 · MANIFEST 0.75 · Modrinth 下载 0.95 · 高匹配阈值 0.80"
        )
        self.confidence_rules_label.setObjectName("mutedHint")
        self.confidence_rules_label.setWordWrap(True)
        grid.addWidget(QLabel("嵌套 JAR 处理"), 0, 0)
        grid.addWidget(self.nested_policy_combo, 0, 1)
        grid.addWidget(QLabel("非 JAR 文件处理"), 1, 0)
        grid.addWidget(self.nonjar_policy_combo, 1, 1)
        grid.addWidget(self.local_metadata_check, 2, 0, 1, 2)
        grid.addWidget(self.modrinth_fallback_check, 3, 0, 1, 2)
        grid.addWidget(QLabel("下载缓存"), 4, 0)
        grid.addWidget(self.download_cache_label, 4, 1)
        grid.addWidget(self.keep_modid_downloads_check, 5, 0, 1, 2)
        grid.addWidget(self.confidence_rules_label, 6, 0, 1, 2)
        grid.setColumnStretch(1, 1)
        return panel

    def _build_api_key_section(self) -> QGroupBox:
        """Always-visible API Key area at the top of ② 翻译 (never folded)."""

        group = QGroupBox("API Key")
        group.setObjectName("apiKeySection")
        layout = QVBoxLayout(group)
        layout.setContentsMargins(10, 8, 10, 9)
        layout.setSpacing(5)

        top = QHBoxLayout()
        top.setSpacing(4)
        note = QLabel("仅本次使用不会保存；永久保存前会先确认风险。")
        note.setObjectName("mutedHint")
        note.setWordWrap(True)
        top.addWidget(note, 1)
        self.btn_help_security = self._button(
            "btn_help_security", "安全说明", link=True
        )
        self.btn_help_disclaimer = self._button(
            "btn_help_disclaimer", "免责声明", link=True
        )
        top.addWidget(self.btn_help_security)
        top.addWidget(self.btn_help_disclaimer)
        layout.addLayout(top)

        input_row = QHBoxLayout()
        input_row.setSpacing(6)
        self.api_key_edit = QLineEdit()
        self._named(self.api_key_edit, "api_key_edit", "API Key 输入框")
        self.api_key_edit.setPlaceholderText("粘贴 API Key（不会显示在日志或报告里）")
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setMinimumWidth(120)
        self.api_key_edit.setClearButtonEnabled(False)
        self.btn_toggle_api_key = self._button("btn_toggle_api_key", "显示")
        self.btn_toggle_api_key.setToolTip("显示或隐藏输入框中的 Key")
        self.btn_clear_api_key = self._button("btn_clear_api_key", "清除")
        self.btn_clear_api_key.setToolTip("只清空输入框，不删除已保存的 Key 或环境变量")
        self.btn_test_connection = self._button(
            "btn_test_connection", "测试连接"
        )
        self.btn_test_connection.setToolTip("向当前 API 地址发起真实连接测试")
        for button in (
            self.btn_toggle_api_key,
            self.btn_clear_api_key,
            self.btn_test_connection,
        ):
            button.setMinimumHeight(30)
        input_row.addWidget(self.api_key_edit, 1)
        input_row.addWidget(self.btn_toggle_api_key)
        input_row.addWidget(self.btn_clear_api_key)
        input_row.addWidget(self.btn_test_connection)
        layout.addLayout(input_row)

        hint_row = QHBoxLayout()
        self.api_key_test_hint_label = QLabel(API_TEST_REQUIRED_HINT)
        self.api_key_test_hint_label.setObjectName("mutedHint")
        self.api_key_test_hint_label.setWordWrap(True)
        hint_row.addWidget(self.api_key_test_hint_label)
        hint_row.addStretch(1)
        layout.addLayout(hint_row)

        self.api_key_test_status_label = QLabel("")
        self.api_key_test_status_label.setObjectName("apiKeyTestStatus")
        self.api_key_test_status_label.setWordWrap(True)
        self.api_key_test_status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.api_key_test_status_label.setVisible(False)
        layout.addWidget(self.api_key_test_status_label)

        # Usage scope appears as soon as a key is present; the default is
        # always session-only.  Without a key this whole box is hidden.
        self.api_key_scope_container = QWidget()
        self.api_key_scope_container.setObjectName("apiKeyScopeContainer")
        scope_layout = QVBoxLayout(self.api_key_scope_container)
        scope_layout.setContentsMargins(0, 2, 0, 0)
        scope_layout.setSpacing(2)
        scope_title = QLabel("使用范围")
        scope_title.setStyleSheet("font-weight: 600;")
        scope_layout.addWidget(scope_title)
        self.api_key_scope_group = QButtonGroup(self)
        self.api_key_scope_group.setExclusive(True)
        self.session_scope_radio = QRadioButton("仅本次使用（推荐）")
        self.permanent_scope_radio = QRadioButton("永久保存到本机")
        self._named(
            self.session_scope_radio, "session_scope_radio", "仅本次使用（推荐）"
        )
        self._named(
            self.permanent_scope_radio, "permanent_scope_radio", "永久保存到本机"
        )
        self.session_scope_radio.setChecked(True)
        self.api_key_scope_group.addButton(self.session_scope_radio)
        self.api_key_scope_group.addButton(self.permanent_scope_radio)
        scope_layout.addWidget(self.session_scope_radio)
        scope_layout.addWidget(self.permanent_scope_radio)
        scope_note = QLabel(
            "永久保存使用 Windows 凭据管理器（当前 Windows 用户），不会写入 config.json。"
        )
        scope_note.setObjectName("mutedHint")
        scope_note.setWordWrap(True)
        scope_layout.addWidget(scope_note)
        layout.addWidget(self.api_key_scope_container)

        self.permanent_unavailable_label = QLabel(CREDENTIAL_UNAVAILABLE_MESSAGE)
        self.permanent_unavailable_label.setObjectName("permanentUnavailableLabel")
        self.permanent_unavailable_label.setWordWrap(True)
        self.permanent_unavailable_label.setStyleSheet("color: #9A6700;")
        self.permanent_unavailable_label.setVisible(False)
        layout.addWidget(self.permanent_unavailable_label)

        status_row = QHBoxLayout()
        status_row.setSpacing(6)
        status_heading = QLabel("保存状态")
        status_heading.setObjectName("apiKeyStatusHeading")
        status_heading.setStyleSheet("font-weight: 600;")
        status_row.addWidget(status_heading)
        self.api_key_status_label = QLabel("当前未保存")
        self.api_key_status_label.setObjectName("api_key_status_label")
        self.api_key_status_label.setWordWrap(True)
        self.api_key_status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.btn_delete_saved_key = self._button(
            "btn_delete_saved_key", "删除已保存的 Key"
        )
        self.btn_delete_saved_key.setMinimumHeight(28)
        self.btn_delete_saved_key.setVisible(False)
        status_row.addWidget(self.api_key_status_label, 1)
        status_row.addWidget(self.btn_delete_saved_key)
        layout.addLayout(status_row)

        self.api_key_action_status_label = QLabel("")
        self.api_key_action_status_label.setObjectName("apiKeyActionStatus")
        self.api_key_action_status_label.setWordWrap(True)
        self.api_key_action_status_label.setVisible(False)
        layout.addWidget(self.api_key_action_status_label)

        self.first_run_hint_label = QLabel(
            "还没有 API Key？可以先使用演示模式熟悉扫描、翻译和打包流程。\n"
            + (
                "演示模式只用于验证流程，生成的是占位结果，不是真正翻译，不能用于游戏。"
                "要得到可用的中文资源包，必须填写 API Key 并进行真实翻译。"
            )
        )
        self._named(
            self.first_run_hint_label,
            "first_run_hint_label",
            "还没有 API Key 的首次使用提示",
        )
        self.first_run_hint_label.setWordWrap(True)
        self.first_run_hint_label.setStyleSheet(
            "background: #eef6f3; color: #234f45; border: 1px solid #b7d9cf; "
            "border-radius: 6px; padding: 6px 8px;"
        )
        layout.addWidget(self.first_run_hint_label)

        self.backend_warning_label = QLabel(DEMO_MODE_BANNER)
        self.backend_warning_label.setObjectName("backendWarningLabel")
        self.backend_warning_label.setWordWrap(True)
        self.backend_warning_label.setStyleSheet(
            "background: #fff3cd; color: #493b00; border: 1px solid #e3c76a; "
            "border-radius: 6px; padding: 6px 8px; font-weight: 600;"
        )
        layout.addWidget(self.backend_warning_label)

        from src.qa_content import DISCLAIMER_SHORT

        self.gentle_disclaimer_label = QLabel(DISCLAIMER_SHORT)
        self._named(
            self.gentle_disclaimer_label,
            "gentleDisclaimerLabel",
            "免责声明（简要）",
        )
        self.gentle_disclaimer_label.setObjectName("mutedHint")
        self.gentle_disclaimer_label.setWordWrap(True)
        layout.addWidget(self.gentle_disclaimer_label)
        return group

    def _build_step2(self) -> CollapsibleSection:
        section = CollapsibleSection(
            "② 翻译", expanded=True, object_name="step2Section"
        )
        self.step2_section = section

        section.add_widget(self._build_api_key_section())

        dir_grid = QGridLayout()
        dir_grid.setHorizontalSpacing(7)
        dir_grid.setVerticalSpacing(5)
        self.translate_output_edit = self._line_edit(
            "translate_output_edit", "选择或填写翻译结果目录"
        )
        self.btn_browse_translate_output = self._browse_button(
            "btn_browse_translate_output"
        )
        self.btn_open_translate_dir = self._button(
            "btn_open_translate_dir", "打开目录"
        )
        dir_grid.addWidget(QLabel("翻译结果目录"), 0, 0)
        dir_grid.addWidget(self.translate_output_edit, 0, 1)
        dir_grid.addWidget(self.btn_browse_translate_output, 0, 2)
        dir_grid.addWidget(self.btn_open_translate_dir, 0, 3)
        dir_grid.setColumnStretch(1, 1)
        section.add_layout(dir_grid)

        start_row = QHBoxLayout()
        start_row.setSpacing(7)
        self.btn_translate = self._button("btn_translate", "开始翻译")
        self.btn_translate.setMinimumHeight(32)
        start_row.addWidget(self.btn_translate)
        hint = QLabel("点击后自动扫描、识别模组 ID、翻译并生成可读 JSON。")
        hint.setObjectName("mutedHint")
        start_row.addWidget(hint)
        start_row.addStretch(1)
        section.add_layout(start_row)

        self.translation_list_section = CollapsibleSection(
            "翻译文件（0）", expanded=True, flat=True, object_name="translationListSection"
        )
        self.translation_list_toggle = self.translation_list_section.title_button
        self.translation_list_panel = self.translation_list_section.body
        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        self.translation_search_edit = self._line_edit(
            "translation_search_edit", "搜索中文名、英文名、文件名或模组 ID"
        )
        self.translation_sort_combo = QComboBox()
        self._named(self.translation_sort_combo, "translation_sort_combo", "排序方式")
        for label, value in (
            ("按名称", "name"),
            ("按模组 ID", "mod_id"),
            ("按状态", "status"),
            ("按修改时间", "mtime"),
            ("按键数", "key_count"),
        ):
            self.translation_sort_combo.addItem(label, value)
        self.translation_sort_reverse_button = self._button(
            "translation_sort_reverse_button", "降序"
        )
        self.translation_sort_reverse_button.setCheckable(True)
        self.btn_refresh_translations = self._button(
            "btn_refresh_translations", "刷新列表"
        )
        toolbar.addWidget(self.translation_search_edit, 1)
        toolbar.addWidget(self.translation_sort_combo)
        toolbar.addWidget(self.translation_sort_reverse_button)
        toolbar.addWidget(self.btn_refresh_translations)
        self.translation_list_section.add_layout(toolbar)
        self.translation_counts_label = QLabel("暂无翻译文件")
        self.translation_counts_label.setObjectName("mutedHint")
        self.translation_counts_label.setWordWrap(True)
        self.translation_list_section.add_widget(self.translation_counts_label)

        self.translation_scroll = QScrollArea()
        self._named(self.translation_scroll, "translation_scroll", "翻译文件列表")
        self.translation_scroll.setWidgetResizable(True)
        self.translation_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.translation_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.translation_scroll.setMinimumHeight(100)
        self.translation_scroll.setMaximumHeight(245)
        self.translation_rows_container = QWidget()
        self.translation_rows_container.setObjectName("translationRowsContainer")
        self.translation_rows_layout = QVBoxLayout(self.translation_rows_container)
        self.translation_rows_layout.setContentsMargins(0, 0, 8, 0)
        self.translation_rows_layout.setSpacing(5)
        self.translation_scroll.setWidget(self.translation_rows_container)
        self.translation_list_section.add_widget(self.translation_scroll)
        self.translation_empty_label = QLabel("暂无翻译文件")
        self.translation_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.translation_empty_label.setObjectName("mutedHint")
        self.translation_empty_label.setMinimumHeight(44)
        self.translation_list_section.add_widget(self.translation_empty_label)
        section.add_widget(self.translation_list_section)

        self.translation_advanced_toggle = QToolButton()
        self._named(self.translation_advanced_toggle, "translation_advanced_toggle", "翻译高级设置")
        self.translation_advanced_toggle.setText("翻译高级设置")
        section.add_widget(self.translation_advanced_toggle)
        self.translation_advanced_panel = self._build_translation_advanced_panel()
        section.add_widget(self.translation_advanced_panel)
        self._wire_toggle(self.translation_advanced_toggle, self.translation_advanced_panel)
        self.advanced_toggle = self.translation_advanced_toggle
        self.advanced_panel = self.translation_advanced_panel
        return section

    def _build_translation_advanced_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("translationAdvancedPanel")
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(0, 2, 0, 2)
        outer.setSpacing(6)

        api = QGroupBox("翻译后端与 API")
        grid = QGridLayout(api)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)
        self.backend_combo = QComboBox()
        self._named(self.backend_combo, "backend_combo", "翻译后端")
        self.backend_combo.addItem("本地演示（不联网）", "mock")
        self.backend_combo.addItem("DeepSeek 在线翻译", "deepseek")
        self.target_language_edit = self._line_edit(
            "target_language_edit", "默认 zh_cn", "zh_cn"
        )
        self.source_language_edit = self._line_edit(
            "source_language_edit", "留空则按扫描报告推荐"
        )
        self.model_edit = self._line_edit("model_edit", "留空使用默认模型")
        self.prompt_version_edit = self._line_edit(
            "prompt_version_edit", "留空使用默认提示词版本"
        )
        self.config_edit = self._line_edit(
            "config_edit", "可选：本机配置文件；不要在这里填写 API Key"
        )
        self.api_key_env_edit = self._line_edit(
            "api_key_env_edit", "留空使用 DEEPSEEK_API_KEY 环境变量"
        )
        self.base_url_edit = self._line_edit("base_url_edit", "留空使用默认接口地址")
        grid.addWidget(QLabel("翻译后端"), 0, 0)
        grid.addWidget(self.backend_combo, 0, 1)
        grid.addWidget(QLabel("目标语言"), 0, 2)
        grid.addWidget(self.target_language_edit, 0, 3)
        grid.addWidget(QLabel("源语言"), 1, 0)
        grid.addWidget(self.source_language_edit, 1, 1)
        grid.addWidget(QLabel("模型"), 1, 2)
        grid.addWidget(self.model_edit, 1, 3)
        grid.addWidget(QLabel("提示词版本"), 2, 0)
        grid.addWidget(self.prompt_version_edit, 2, 1)
        grid.addWidget(QLabel("API 环境变量名"), 2, 2)
        grid.addWidget(self.api_key_env_edit, 2, 3)
        grid.addWidget(QLabel("API 地址"), 3, 0)
        grid.addWidget(self.base_url_edit, 3, 1, 1, 3)
        grid.addWidget(QLabel("配置文件"), 4, 0)
        grid.addWidget(self.config_edit, 4, 1, 1, 2)
        self.btn_browse_config = self._browse_button("btn_browse_config")
        grid.addWidget(self.btn_browse_config, 4, 3)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        outer.addWidget(api)

        perf = QGroupBox("批次、并发与预算")
        pg = QGridLayout(perf)
        pg.setHorizontalSpacing(8)
        pg.setVerticalSpacing(5)
        self.batch_size_spin = self._spin("batch_size_spin", 1, 10000, 10)
        self.max_concurrency_spin = self._spin("max_concurrency_spin", 1, 128, 2)
        self.timeout_seconds_spin = self._double_spin(
            "timeout_seconds_spin", 0.1, 86400.0, 60.0, decimals=1, step=1.0
        )
        self.max_retries_spin = self._spin("max_retries_spin", 0, 100, 4)
        self.temperature_spin = self._double_spin(
            "temperature_spin", 0.0, 2.0, 0.3, decimals=2, step=0.05
        )
        self.max_tokens_spin = self._spin("max_tokens_spin", 1, 1_000_000, 4096)
        self.request_interval_spin = self._double_spin(
            "request_interval_spin", 0.0, 3600.0, 0.0, decimals=2, step=0.1
        )
        self.max_total_tokens_spin = self._spin(
            "max_total_tokens_spin", 0, 2_147_483_647, 0, special="不限制"
        )
        self.max_estimated_cost_spin = self._double_spin(
            "max_estimated_cost_spin", 0.0, 1_000_000_000.0, 0.0,
            decimals=2, step=0.1, special="不限制",
        )
        self.limit_spin = self._spin(
            "limit_spin", 0, 2_147_483_647, 0, special="不限制"
        )
        perf_items = (
            ("批次大小", self.batch_size_spin),
            ("翻译并发数（仅 DeepSeek）", self.max_concurrency_spin),
            ("超时秒数", self.timeout_seconds_spin),
            ("重试次数", self.max_retries_spin),
            ("温度（0–2）", self.temperature_spin),
            ("最大输出 Token", self.max_tokens_spin),
            ("请求间隔秒数", self.request_interval_spin),
            ("总 Token 上限", self.max_total_tokens_spin),
            ("费用上限（元）", self.max_estimated_cost_spin),
            ("本次最多翻译条数", self.limit_spin),
        )
        for index, (label, widget) in enumerate(perf_items):
            pg.addWidget(QLabel(label), index // 2, (index % 2) * 2)
            pg.addWidget(widget, index // 2, (index % 2) * 2 + 1)
        pg.setColumnStretch(1, 1)
        pg.setColumnStretch(3, 1)
        outer.addWidget(perf)

        files = QGroupBox("扫描、缓存与可读文件名")
        fg = QGridLayout(files)
        fg.setHorizontalSpacing(8)
        fg.setVerticalSpacing(5)
        self.scan_output_edit = self._line_edit(
            "scan_output_edit", "默认：翻译结果目录/.mc-lang-packer/scan-output"
        )
        self.btn_browse_scan_output = self._browse_button("btn_browse_scan_output")
        self.cache_file_edit = self._line_edit(
            "cache_file_edit", "留空使用翻译结果目录下的默认缓存"
        )
        self.btn_browse_cache_file = self._browse_button("btn_browse_cache_file")
        self.include_status_edit = self._line_edit(
            "include_status_edit", "可选：用逗号分隔，例如 missing_source, invalid"
        )
        self.readable_naming_combo = QComboBox()
        self.readable_naming_combo.addItem("<显示名>__<语言>.json（推荐）", "display_language")
        self.translate_dry_run_check = self._check(
            "translate_dry_run_check", "仅预览（不写文件、不调用真实 API）"
        )
        self.force_translate_check = self._check(
            "force_translate_check", "强制重新翻译（忽略缓存与已有目标）"
        )
        self.overwrite_target_check = self._check(
            "overwrite_target_check", "覆盖已有目标文件"
        )
        self.rescan_check = self._check("rescan_check", "重新扫描模组文件后再翻译")
        self.strict_placeholders_check = self._check(
            "strict_placeholders_check", "严格检查占位符顺序"
        )
        fg.addWidget(QLabel("扫描输出目录"), 0, 0)
        fg.addWidget(self.scan_output_edit, 0, 1)
        fg.addWidget(self.btn_browse_scan_output, 0, 2)
        fg.addWidget(QLabel("翻译缓存文件"), 1, 0)
        fg.addWidget(self.cache_file_edit, 1, 1)
        fg.addWidget(self.btn_browse_cache_file, 1, 2)
        fg.addWidget(QLabel("额外包含状态"), 2, 0)
        fg.addWidget(self.include_status_edit, 2, 1, 1, 2)
        fg.addWidget(QLabel("可读文件命名规则"), 3, 0)
        fg.addWidget(self.readable_naming_combo, 3, 1, 1, 2)
        fg.addWidget(self.translate_dry_run_check, 4, 0, 1, 3)
        fg.addWidget(self.force_translate_check, 5, 0)
        fg.addWidget(self.overwrite_target_check, 5, 1)
        fg.addWidget(self.rescan_check, 6, 0)
        fg.addWidget(self.strict_placeholders_check, 6, 1)
        fg.setColumnStretch(1, 1)
        outer.addWidget(files)

        names = QGroupBox("显示名与模组 ID 修正")
        ng = QGridLayout(names)
        ng.setHorizontalSpacing(8)
        ng.setVerticalSpacing(5)
        names_hint = QLabel(
            "显示名来源优先级：本地元数据 1.00 → Modrinth 0.95 → 翻译结果提取 0.80 → 英文兜底。"
            "模型不会凭空生成中文显示名。"
        )
        names_hint.setWordWrap(True)
        names_hint.setObjectName("mutedHint")
        self.btn_edit_display_name = self._button(
            "btn_edit_display_name", "修改所选条目显示名…"
        )
        self.btn_edit_modid = self._button(
            "btn_edit_modid", "手动修正模组 ID…"
        )
        ng.addWidget(names_hint, 0, 0, 1, 2)
        ng.addWidget(self.btn_edit_display_name, 1, 0)
        ng.addWidget(self.btn_edit_modid, 1, 1)
        outer.addWidget(names)
        return panel

    def _build_step3(self) -> CollapsibleSection:
        section = CollapsibleSection(
            "③ 打包资源包", expanded=False, object_name="step3Section"
        )
        self.step3_section = section

        form = QGridLayout()
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(5)
        self.pack_name_edit = self._line_edit(
            "pack_name_edit", "默认 mc-lang-pack", "mc-lang-pack"
        )
        self.pack_output_edit = self._line_edit(
            "pack_output_edit", "选择或填写资源包输出目录"
        )
        self.btn_browse_pack_output = self._browse_button(
            "btn_browse_pack_output"
        )
        form.addWidget(QLabel("资源包名称"), 0, 0)
        form.addWidget(self.pack_name_edit, 0, 1, 1, 2)
        form.addWidget(QLabel("资源包输出目录"), 1, 0)
        form.addWidget(self.pack_output_edit, 1, 1)
        form.addWidget(self.btn_browse_pack_output, 1, 2)
        form.setColumnStretch(1, 1)
        section.add_layout(form)

        action_row = QHBoxLayout()
        action_row.setSpacing(7)
        self.btn_pack = self._button("btn_pack", "打包资源包（已选 0 个）", primary=True)
        self.btn_pack.setMinimumHeight(34)
        self.pack_selection_label = QLabel("已选 0 个 · 可打包 0 个")
        self.pack_selection_label.setObjectName("mutedHint")
        action_row.addWidget(self.btn_pack)
        action_row.addWidget(self.pack_selection_label)
        action_row.addStretch(1)
        section.add_layout(action_row)

        select_row = QHBoxLayout()
        select_row.setSpacing(6)
        self.btn_select_all = self._button("btn_select_all", "全选")
        self.btn_select_none = self._button("btn_select_none", "全不选")
        self.btn_invert_selection = self._button("btn_invert_selection", "反选")
        self.pack_count_label = QLabel("可打包 0 个 · 已选 0 个")
        self.pack_count_label.setObjectName("mutedHint")
        select_row.addWidget(self.btn_select_all)
        select_row.addWidget(self.btn_select_none)
        select_row.addWidget(self.btn_invert_selection)
        select_row.addWidget(self.pack_count_label)
        select_row.addStretch(1)
        section.add_layout(select_row)

        self.pack_table = QTableWidget(0, 5)
        self._named(self.pack_table, "pack_table", "可勾选的翻译文件")
        self.pack_table.setHorizontalHeaderLabels(
            ["选择", "名称（英文名 · 版本）", "可读文件 / 模组 ID", "语言 / 键数", "状态"]
        )
        self.pack_table.verticalHeader().setVisible(False)
        self.pack_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.pack_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.pack_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.pack_table.setAlternatingRowColors(True)
        ph = self.pack_table.horizontalHeader()
        for column in (0, 2, 3, 4):
            ph.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        ph.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.pack_table.setColumnWidth(0, 44)
        self.pack_table.setMinimumHeight(140)
        self.pack_table.setMaximumHeight(230)
        section.add_widget(self.pack_table)

        self.pack_advanced_toggle = QToolButton()
        self._named(self.pack_advanced_toggle, "pack_advanced_toggle", "打包高级设置")
        self.pack_advanced_toggle.setText("打包高级设置")
        section.add_widget(self.pack_advanced_toggle)
        self.pack_advanced_panel = self._build_pack_advanced_panel()
        section.add_widget(self.pack_advanced_panel)
        self._wire_toggle(self.pack_advanced_toggle, self.pack_advanced_panel)
        return section

    def _build_pack_advanced_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("packAdvancedPanel")
        grid = QGridLayout(panel)
        grid.setContentsMargins(0, 2, 0, 2)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)
        self.mc_version_edit = self._line_edit("mc_version_edit", "例如 1.20.1")
        self.mc_version_edit.setAccessibleName("Minecraft 版本")
        hint = QLabel("请填写目标游戏版本，例如 1.20.1。")
        hint.setObjectName("mutedHint")
        hint.setWordWrap(True)
        mc_box = QVBoxLayout()
        mc_box.setContentsMargins(0, 0, 0, 0)
        mc_box.setSpacing(1)
        mc_box.addWidget(self.mc_version_edit)
        mc_box.addWidget(hint)
        self.pack_target_language_edit = self._line_edit(
            "pack_target_language_edit", "默认 zh_cn", "zh_cn"
        )
        self.pack_dry_run_check = self._check(
            "pack_dry_run_check", "仅预览（不写文件、不生成 ZIP）"
        )
        self.keep_resource_pack_check = self._check(
            "keep_resource_pack_check", "保留解压后的资源包目录", checked=True
        )
        self.generate_pack_report_check = self._check(
            "generate_pack_report_check", "生成打包报告", checked=True
        )
        self.check_pack_keys_check = self._check(
            "check_pack_keys_check", "检查占位符、缺失键和多余键", checked=True
        )
        self.pack_conflict_policy_combo = QComboBox()
        self._named(self.pack_conflict_policy_combo, "pack_conflict_policy_combo")
        self.pack_conflict_policy_combo.addItem("阻止并提示（推荐）", "block")
        self.pack_conflict_policy_combo.addItem("只保留第一个条目", "keep_first")
        self.pack_conflict_policy_combo.addItem("只保留最后一个条目", "keep_last")
        grid.addWidget(QLabel("Minecraft 版本"), 0, 0)
        grid.addLayout(mc_box, 0, 1, 1, 2)
        grid.addWidget(QLabel("目标语言"), 1, 0)
        grid.addWidget(self.pack_target_language_edit, 1, 1, 1, 2)
        grid.addWidget(self.pack_dry_run_check, 2, 0, 1, 3)
        grid.addWidget(self.keep_resource_pack_check, 3, 0)
        grid.addWidget(self.generate_pack_report_check, 3, 1)
        grid.addWidget(self.check_pack_keys_check, 4, 0)
        grid.addWidget(QLabel("重复模组 ID 冲突处理"), 5, 0)
        grid.addWidget(self.pack_conflict_policy_combo, 5, 1, 1, 2)
        grid.setColumnStretch(1, 1)
        return panel

    def _build_status_card(self) -> QFrame:
        card, layout = self._card("当前状态")
        self.stage_label = QLabel("当前状态：等待开始")
        self.stage_label.setObjectName("statusStage")
        self.stage_label.setWordWrap(True)
        layout.addWidget(self.stage_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("progressBar")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setMaximumHeight(9)
        layout.addWidget(self.progress_bar)
        self.metrics_label = QLabel("已处理：—")
        self.metrics_label.setObjectName("statusMetrics")
        self.metrics_label.setWordWrap(True)
        self.metrics_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.metrics_label)
        self.recognition_label = QLabel("模组 ID：尚未识别")
        self.recognition_label.setObjectName("recognitionStatus")
        self.recognition_label.setWordWrap(True)
        self.recognition_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.recognition_label)
        self.status_label = self.stage_label
        return card

    def _build_output_card(self) -> QFrame:
        card, layout = self._card("输出目录")
        self.output_summary = QLabel("尚未执行任务。")
        self.output_summary.setObjectName("outputSummary")
        self.output_summary.setWordWrap(True)
        self.output_summary.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        self.output_summary.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        self.output_summary.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        scroll = QScrollArea()
        scroll.setObjectName("outputScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.setWidget(self.output_summary)
        scroll.setMinimumHeight(78)
        layout.addWidget(scroll, 1)
        return card

    def _build_log_card(self) -> QFrame:
        card, layout = self._card("运行日志")
        row = QHBoxLayout()
        row.setSpacing(6)
        self.btn_clear_log = self._button("btn_clear_log", "清空日志")
        self.btn_copy_log = self._button("btn_copy_log", "复制日志")
        self.btn_save_log = self._button("btn_save_log", "保存日志…")
        row.addStretch(1)
        row.addWidget(self.btn_clear_log)
        row.addWidget(self.btn_copy_log)
        row.addWidget(self.btn_save_log)
        layout.addLayout(row)
        self.log_edit = QPlainTextEdit()
        self._named(self.log_edit, "log_edit", "运行日志")
        self.log_edit.setReadOnly(True)
        self.log_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.log_edit.setMinimumHeight(120)
        self.log_edit.setPlaceholderText("任务开始后，扫描、翻译、打包与清单导出的实时输出会显示在这里。")
        layout.addWidget(self.log_edit, 1)
        return card

    def _build_error_card(self) -> QFrame:
        card, layout = self._card("错误信息")
        self.error_box = QPlainTextEdit()
        self._named(self.error_box, "error_box", "错误信息")
        self.error_box.setReadOnly(True)
        self.error_box.setMaximumHeight(86)
        self.error_box.setPlaceholderText("暂无错误")
        self.error_box.setStyleSheet(
            "QPlainTextEdit { color: #8E2119; background: #FFF4F2; "
            "border: 1px solid #EAC3BD; border-radius: 8px; padding: 5px; "
            "font-family: Consolas, 'Microsoft YaHei UI', monospace; font-size: 9pt; }"
        )
        layout.addWidget(self.error_box)
        return card

    # ------------------------------------------------------------------
    # Signals / small UI helpers
    # ------------------------------------------------------------------
    def _connect_signals(self) -> None:
        self.btn_help_guide.clicked.connect(self.show_guide)
        self.btn_help_security.clicked.connect(self.show_security_info)
        self.btn_help_disclaimer.clicked.connect(self.show_disclaimer)
        self.api_key_edit.textChanged.connect(self._on_api_key_text_changed)
        self.api_key_edit.textEdited.connect(self._on_api_key_text_edited)
        self.btn_toggle_api_key.clicked.connect(self._toggle_api_key_visibility)
        self.btn_clear_api_key.clicked.connect(self._clear_api_key_input)
        self.btn_test_connection.clicked.connect(self.test_connection)
        # ``toggled`` (not only ``clicked``) keeps the same safety flow when a
        # radio is activated via keyboard, accessibility tools or setChecked
        # in a test.  Programmatic UI updates use blockSignals().
        self.session_scope_radio.toggled.connect(self._on_session_scope_toggled)
        self.permanent_scope_radio.toggled.connect(self._on_permanent_scope_toggled)
        self.btn_delete_saved_key.clicked.connect(self._on_delete_saved_key_clicked)
        self.backend_combo.currentIndexChanged.connect(self._on_backend_changed)

        self.drop_zone.paths_dropped.connect(self.import_paths)
        self.btn_select_files.clicked.connect(self.browse_select_files)
        self.btn_select_folder.clicked.connect(self.browse_select_folder)
        self.btn_clear_inputs.clicked.connect(self.clear_inputs)

        self.btn_browse_translate_output.clicked.connect(self.browse_translate_output)
        self.btn_open_translate_dir.clicked.connect(self.open_translation_directory)
        self.translate_output_edit.editingFinished.connect(self._on_translation_dir_edited)
        self.btn_translate.clicked.connect(lambda: self.start_translation(False))
        self.btn_run_all.clicked.connect(lambda: self.start_translation(True))
        self.translation_search_edit.textChanged.connect(self._on_search_changed)
        self.translation_sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        self.translation_sort_reverse_button.toggled.connect(self._on_sort_changed)
        self.btn_refresh_translations.clicked.connect(
            lambda: self.reload_translation_directory(user_initiated=True)
        )
        self.btn_edit_display_name.clicked.connect(self._edit_active_display_name)
        self.btn_edit_modid.clicked.connect(self._edit_active_modid)
        self.btn_browse_scan_output.clicked.connect(
            lambda: self._browse_dir_into(self.scan_output_edit, "选择扫描输出目录")
        )
        self.btn_browse_cache_file.clicked.connect(self._browse_cache_file)
        self.btn_browse_config.clicked.connect(self._browse_config)

        self.btn_browse_pack_output.clicked.connect(
            lambda: self._browse_dir_into(self.pack_output_edit, "选择资源包输出目录")
        )
        self.pack_output_edit.textEdited.connect(lambda _text: self._refresh_output_summary())
        self.pack_name_edit.textChanged.connect(self._on_pack_name_changed)
        self.btn_pack.clicked.connect(self.start_pack)
        self.btn_select_all.clicked.connect(self.select_all_pack_entries)
        self.btn_select_none.clicked.connect(self.clear_pack_selection)
        self.btn_invert_selection.clicked.connect(self.invert_pack_selection)
        self.pack_table.itemChanged.connect(self._on_pack_item_changed)
        self.btn_cancel.clicked.connect(self.cancel_task)
        self.btn_open_output.clicked.connect(self.open_output_directory)
        self.btn_clear_log.clicked.connect(self.clear_log)
        self.btn_copy_log.clicked.connect(self.copy_log)
        self.btn_save_log.clicked.connect(self.save_log)

    def _on_search_changed(self, _text: str = "") -> None:
        self._refresh_translation_rows()

    def _on_sort_changed(self, _index: int = 0) -> None:
        self._refresh_translation_rows()

    def _on_pack_name_changed(self, _text: str = "") -> None:
        self._refresh_output_summary()

    def _set_muted_message(self, label: QLabel, text: str, kind: str = "info") -> None:
        colors = {"error": "#B42318", "warning": "#9A6700", "info": "#2D6256"}
        label.setText(text)
        label.setStyleSheet(f"color: {colors.get(kind, colors['info'])};")

    # ------------------------------------------------------------------
    # Help / Q&A and API-key experience (v5)
    # ------------------------------------------------------------------
    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        if self._auto_open_guide and not self._guide_auto_open_attempted:
            self._guide_auto_open_attempted = True
            QTimer.singleShot(0, self.maybe_auto_open_guide)

    def maybe_auto_open_guide(self) -> bool:
        """Open the Q&A once on first/startup unless the player opted out."""

        if not bool(load_ui_state().get("qa_auto_open", True)):
            return False
        self.show_guide()
        return True

    def show_guide(self) -> Any:
        dialog = self.guide_dialog_factory(self)
        self._last_guide_dialog = dialog
        dialog.exec()
        return dialog

    def show_security_info(self) -> Any:
        dialog = self.security_dialog_factory(self)
        self._last_security_dialog = dialog
        dialog.exec()
        return dialog

    def show_disclaimer(self) -> Any:
        dialog = self.disclaimer_dialog_factory(self)
        self._last_disclaimer_dialog = dialog
        dialog.exec()
        return dialog

    def _set_api_key_text(self, text: str, *, loading: bool = True) -> None:
        self._loading_api_key = loading
        try:
            self.api_key_edit.setText(text)
        finally:
            self._loading_api_key = False

    def _effective_config_path(self) -> str:
        value = self.config_edit.text().strip()
        if not value and config_file().is_file():
            value = str(config_file())
        return value

    def _has_environment_api_key(self) -> bool:
        if os.environ.get("DEEPSEEK_API_KEY", "").strip():
            return True
        name = self.api_key_env_edit.text().strip()
        if not name:
            path = self._effective_config_path()
            if path:
                try:
                    name = load_api_config(path).api_key_env
                except (ApiConfigError, OSError, ValueError):
                    name = "DEEPSEEK_API_KEY"
        else:
            name = name
        if not name:
            name = "DEEPSEEK_API_KEY"
        return bool(os.environ.get(name, "").strip())

    def _init_api_key_state(self) -> None:
        """Load an optional saved key (masked UI only) and check availability."""

        self._saved_api_key = None
        self._api_key_scope = "session"
        self._api_key_loaded_from_store = False
        self._credential_available = False
        self._credential_unavailable_reason = CREDENTIAL_UNAVAILABLE_MESSAGE
        self._credential_technical_detail = ""
        try:
            available = bool(api_key_store.credential_store_available())
        except Exception as exc:  # noqa: BLE001 - platform/ctypes defensive
            available = False
            self._credential_technical_detail = type(exc).__name__
        if not available:
            self.append_log(
                "[API Key] 当前系统无法使用 Windows 凭据管理器；已禁用“永久保存到本机”，"
                "仅本次使用模式仍可使用。"
            )
            return
        self._credential_available = True
        try:
            saved = api_key_store.load_saved_api_key()
        except api_key_store.CredentialError as exc:
            self._credential_available = False
            self._credential_technical_detail = f"{type(exc).__name__}"
            self.append_log(
                "[API Key] 读取本机保存的 Key 失败；已禁用永久保存并提示玩家，"
                "不会假装 Key 存在。"
            )
            self._set_scope_radio_safely("session")
            return
        if saved:
            saved = saved.strip()
            self._saved_api_key = saved
            self._api_key_loaded_from_store = True
            self._api_key_scope = "permanent"
            self._set_api_key_text(saved, loading=True)
            self._set_scope_radio_safely("permanent")
            self.append_log(
                "[API Key] 已读取本机保存的 Key（界面只显示掩码，不记录 Key 内容）。"
            )
        else:
            self._set_scope_radio_safely("session")

    def _set_scope_radio_safely(self, scope: str) -> None:
        self._api_key_scope = "permanent" if scope == "permanent" else "session"
        for radio, value in (
            (self.session_scope_radio, "session"),
            (self.permanent_scope_radio, "permanent"),
        ):
            radio.blockSignals(True)
            radio.setChecked(value == self._api_key_scope)
            radio.blockSignals(False)

    def _is_saved_key_locked(self) -> bool:
        saved = self._saved_api_key
        key = self.api_key_edit.text().strip()
        return bool(saved and key and key == saved.strip())

    def _show_api_test_message(
        self, text: str, kind: str = "info", *, visible: bool = True
    ) -> None:
        colors = {"error": "#B42318", "warning": "#9A6700", "success": "#1D6B4F", "info": "#2D6256"}
        self.api_key_test_status_label.setText(text)
        self.api_key_test_status_label.setStyleSheet(
            f"color: {colors.get(kind, colors['info'])};"
        )
        self.api_key_test_status_label.setVisible(bool(visible and text))

    def _show_api_action_message(
        self, text: str, kind: str = "info", *, visible: bool = True
    ) -> None:
        colors = {"error": "#B42318", "warning": "#9A6700", "success": "#1D6B4F", "info": "#2D6256"}
        self.api_key_action_status_label.setText(text)
        self.api_key_action_status_label.setStyleSheet(
            f"color: {colors.get(kind, colors['info'])};"
        )
        self.api_key_action_status_label.setVisible(bool(visible and text))

    def _refresh_api_key_controls(self) -> None:
        busy = bool(self.task_running or self._connection_test_running)
        key = self.api_key_edit.text().strip()
        locked = self._is_saved_key_locked()
        for widget in (
            self.api_key_edit,
            self.btn_clear_api_key,
            self.session_scope_radio,
            self.permanent_scope_radio,
        ):
            widget.setEnabled(not busy)
        self.btn_test_connection.setEnabled(not busy)
        self.btn_toggle_api_key.setEnabled(not busy and bool(key) and not locked)
        self.api_key_edit.setEchoMode(
            QLineEdit.EchoMode.Normal
            if (self._api_key_echo_visible and not locked)
            else QLineEdit.EchoMode.Password
        )
        if locked:
            self._api_key_echo_visible = False
        self.btn_toggle_api_key.setText(
            "隐藏" if (self._api_key_echo_visible and not locked) else "显示"
        )
        self.permanent_scope_radio.setEnabled(not busy and self._credential_available)
        self.session_scope_radio.setEnabled(not busy)
        self.btn_delete_saved_key.setEnabled(not busy and bool(self._saved_api_key))

    def _update_api_key_ui(self) -> None:
        key = self.api_key_edit.text().strip()
        saved = self._saved_api_key
        if self._api_key_scope == "permanent" and not saved:
            self._api_key_scope = "session"
            self._set_scope_radio_safely("session")
        if self._api_key_scope == "permanent" and saved and key and key != saved.strip():
            # Defensive: never imply a changed, unsaved key is already stored.
            self._set_scope_radio_safely("session")

        # Scope options appear as soon as a key is present.  After the player
        # clears the input (even if a saved key remains) they are hidden.
        self.api_key_scope_container.setVisible(bool(key))
        self.permanent_unavailable_label.setVisible(not self._credential_available)
        self.permanent_unavailable_label.setText(
            self._credential_unavailable_reason or CREDENTIAL_UNAVAILABLE_MESSAGE
        )
        if not self._credential_available:
            self.permanent_unavailable_label.setToolTip(
                f"系统安全存储不可用（{self._credential_technical_detail or 'Credential Manager'}）。"
                "可改用仅本次使用或系统环境变量。"
            )
        else:
            self.permanent_unavailable_label.setToolTip("")

        if saved:
            mask = api_key_store.mask_api_key(saved)
            if self._api_key_scope == "session" and key:
                status = f"当前仅本次使用。当前已保存到本机：{mask}"
            else:
                status = f"当前已保存到本机：{mask}"
        elif key:
            status = "当前仅本次使用"
        else:
            status = "当前未保存"
        self.api_key_status_label.setText(status)
        self.btn_delete_saved_key.setVisible(bool(saved))
        self.btn_delete_saved_key.setEnabled(
            bool(saved) and not self.task_running and not self._connection_test_running
        )

        if self._is_saved_key_locked():
            self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self._api_key_echo_visible = False
            self.btn_toggle_api_key.setToolTip(
                "已保存的 Key 只显示掩码；要显示/隐藏新粘贴的 Key，请先修改或清除输入。"
            )
        else:
            self.btn_toggle_api_key.setToolTip("显示或隐藏输入框中的 Key")
        self._refresh_api_key_controls()

        available = bool(key) or bool(saved) or self._has_environment_api_key()
        self.first_run_hint_label.setVisible(not available)
        self._refresh_backend_warning()

    def _refresh_backend_warning(self) -> None:
        if not hasattr(self, "backend_warning_label"):
            return
        backend = self.backend_combo.currentData() or "mock"
        if backend == "mock":
            self.backend_warning_label.setText(DEMO_MODE_BANNER)
            self.backend_warning_label.setVisible(True)
            return
        translate_dir = self.translate_output_edit.text().strip()
        if translate_dir and demo_marker_active(translate_dir):
            self.backend_warning_label.setText(DEMO_RESULTS_NEED_REAL)
            self.backend_warning_label.setVisible(True)
        else:
            self.backend_warning_label.setVisible(False)

    def _mark_demo_results_pending(self) -> None:
        """Switch to real translation: the demo outputs are not "done"."""

        self.last_result = None
        self.last_metrics = {}
        self.last_paths = {}
        self.stage_label.setText("当前状态：等待开始（演示结果需重新翻译）")
        self.metrics_label.setText("已处理：—")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.clear_error()
        self.append_log(
            "[演示隔离] 已切换到 DeepSeek 在线翻译；当前仍有演示模式占位结果，"
            "不能用于游戏。请重新点击“开始翻译”，不要直接打包。"
        )
        self._refresh_pack_table()
        self._refresh_backend_warning()

    def _is_demo_workspace(self) -> bool:
        current = self.translate_output_edit.text().strip()
        if not current:
            return False
        try:
            return Path(current).resolve() == demo_translations_dir().resolve()
        except OSError:
            return current == str(demo_translations_dir())

    def _enter_demo_workspace(self, reason: str) -> None:
        if self._real_workspace_paths is None:
            self._real_workspace_paths = {
                "translate_output": self.translate_output_edit.text().strip(),
                "pack_output": self.pack_output_edit.text().strip(),
                "scan_output": self.scan_output_edit.text().strip(),
                "auto_translation": self._auto_translation,
                "auto_pack": self._auto_pack,
                "auto_scan": self._auto_scan,
            }
        demo_translate = str(demo_translations_dir())
        demo_pack = str(demo_output_dir())
        demo_scan = self._default_scan_output_for(demo_translate)
        self.translate_output_edit.setText(demo_translate)
        self.pack_output_edit.setText(demo_pack)
        self.scan_output_edit.setText(demo_scan)
        self._auto_translation = demo_translate
        self._auto_pack = demo_pack
        self._auto_scan = demo_scan
        self.append_log(f"[演示隔离] {reason}：{demo_translate}")
        self.reload_translation_directory(user_initiated=False)
        self._refresh_output_summary()

    def _restore_real_workspace(self) -> bool:
        saved = self._real_workspace_paths
        if not saved:
            return False
        self.translate_output_edit.setText(saved.get("translate_output", ""))
        self.pack_output_edit.setText(saved.get("pack_output", ""))
        self.scan_output_edit.setText(saved.get("scan_output", ""))
        self._auto_translation = saved.get("auto_translation", "")
        self._auto_pack = saved.get("auto_pack", "")
        self._auto_scan = saved.get("auto_scan", "")
        self._real_workspace_paths = None
        self.append_log("[演示隔离] 已恢复真实翻译目录/输出目录。")
        self.reload_translation_directory(user_initiated=False)
        self._refresh_output_summary()
        return True

    def _initialize_backend_workspace(self) -> None:
        if (self.backend_combo.currentData() or "mock") != "mock":
            return
        current = self.translate_output_edit.text().strip()
        if current and real_marker_active(current) and not self._is_demo_workspace():
            self._enter_demo_workspace(
                "启动时为演示模式且检测到真实翻译结果，使用独立演示目录，避免覆盖真实结果"
            )

    def _ensure_backend_workspace_for_start(self) -> None:
        backend = self.backend_combo.currentData() or "mock"
        current = self.translate_output_edit.text().strip()
        if backend == "mock":
            if current and real_marker_active(current) and not self._is_demo_workspace():
                self._enter_demo_workspace(
                    "演示模式检测到真实翻译结果，改用独立演示目录，真实结果不会被覆盖"
                )
        elif self._is_demo_workspace():
            self._restore_real_workspace()
        self._refresh_backend_warning()

    def _on_backend_changed(self, _index: int = 0) -> None:
        new_backend = self.backend_combo.currentData() or "mock"
        old_backend = self._last_backend
        self._last_backend = new_backend
        if new_backend == old_backend:
            return
        if new_backend == "mock":
            current = self.translate_output_edit.text().strip()
            if current and real_marker_active(current) and not self._is_demo_workspace():
                self._enter_demo_workspace(
                    "切换到演示模式时检测到真实翻译结果，改用独立演示目录，避免覆盖"
                )
        else:
            if self._is_demo_workspace():
                self._restore_real_workspace()
            current = self.translate_output_edit.text().strip()
            if current and demo_marker_active(current):
                self._mark_demo_results_pending()
            else:
                self.append_log(
                    "[API Key] 已切换到 DeepSeek 在线翻译；请点击“开始翻译”继续。"
                )
        self._refresh_backend_warning()
        self._update_api_key_ui()

    # ------------------------------------------------------------------
    # API-key input, scope/save/delete interactions
    # ------------------------------------------------------------------
    def _on_api_key_text_changed(self, text: str) -> None:
        if self._loading_api_key:
            return
        key = text.strip()
        saved = self._saved_api_key
        if not key:
            self._api_key_loaded_from_store = False
            self._api_key_echo_visible = False
            if self._api_key_scope != "session":
                self._set_scope_radio_safely("session")
        elif saved and self._api_key_scope == "permanent" and key != saved.strip():
            # The player edited the saved key (or pasted a new one).  It is
            # now session-only; the stored credential is deliberately kept.
            self._set_scope_radio_safely("session")
            self._api_key_loaded_from_store = False
            self._api_key_echo_visible = False
            self.append_log(
                "[API Key] 输入内容已修改，使用范围切换为仅本次使用；"
                "本机已保存的 Key 仍保留，可在状态旁删除。"
            )
        elif saved and key == saved.strip():
            # Never expose the stored key via the show/hide button, even if
            # it was retyped.  The status line shows the mask only.
            self._api_key_echo_visible = False
        elif not saved:
            self._api_key_echo_visible = False
        self._update_api_key_ui()

    def _on_api_key_text_edited(self, _text: str) -> None:
        # textChanged already handles the state; this slot exists so user vs
        # programmatic changes stay distinguishable for future extensions.
        return

    def _toggle_api_key_visibility(self) -> None:
        if self._is_saved_key_locked():
            self._show_api_action_message(
                "已保存的 Key 只显示掩码。要显示或隐藏新粘贴的 Key，请先修改或清除输入。",
                "info",
            )
            self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self._api_key_echo_visible = False
            self._refresh_api_key_controls()
            return
        if not self.api_key_edit.text().strip():
            return
        self._api_key_echo_visible = not self._api_key_echo_visible
        self.api_key_edit.setEchoMode(
            QLineEdit.EchoMode.Normal
            if self._api_key_echo_visible
            else QLineEdit.EchoMode.Password
        )
        self.btn_toggle_api_key.setText("隐藏" if self._api_key_echo_visible else "显示")
        self._refresh_api_key_controls()

    def _clear_api_key_input(self) -> None:
        """Clear only the input; never delete a saved key or touch os.environ."""

        self._set_api_key_text("", loading=True)
        self._api_key_loaded_from_store = False
        self._api_key_echo_visible = False
        self._set_scope_radio_safely("session")
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.append_log(
            "[API Key] 已清空当前输入框；没有删除本机保存的 Key，也没有修改系统环境变量或已启动的任务。"
        )
        self._update_api_key_ui()

    def _on_permanent_scope_clicked(self) -> None:
        key = self.api_key_edit.text().strip()
        if not key:
            self._set_scope_radio_safely("session")
            self._update_api_key_ui()
            return
        if not self._credential_available:
            self._show_api_action_message(
                self._credential_unavailable_reason or CREDENTIAL_UNAVAILABLE_MESSAGE,
                "warning",
            )
            self._set_scope_radio_safely("session")
            self._update_api_key_ui()
            return
        if self.save_key_risk_confirmer is not None:
            confirmed = bool(self.save_key_risk_confirmer())
        else:
            dialog = SaveKeyRiskDialog(self)
            confirmed = dialog.exec() == QDialog.DialogCode.Accepted
        if not confirmed:
            # Cancel / Esc / window X: keep the input key and safe scope.
            self._set_scope_radio_safely("session")
            self._update_api_key_ui()
            return
        try:
            api_key_store.save_api_key(key)
        except api_key_store.CredentialError as exc:
            self._show_api_action_message(CREDENTIAL_SAVE_ERROR_MESSAGE, "error")
            self.append_log(
                f"[API Key] 永久保存失败（{type(exc).__name__}）；未保存任何内容，"
                "已恢复仅本次使用。"
            )
            self._set_scope_radio_safely("session")
            self._api_key_loaded_from_store = False
            self._update_api_key_ui()
            return
        except (ValueError, TypeError) as exc:
            self._show_api_action_message(
                f"无法保存这个 Key：{exc}。请检查后重试，或继续使用仅本次使用。",
                "error",
            )
            self._set_scope_radio_safely("session")
            self._update_api_key_ui()
            return
        self._saved_api_key = key
        self._api_key_loaded_from_store = True
        self._saved_api_key = key
        self._set_scope_radio_safely("permanent")
        self._api_key_echo_visible = False
        self._show_api_action_message(
            f"已永久保存到本机：{api_key_store.mask_api_key(key)}", "success"
        )
        self.append_log(
            "[API Key] 已永久保存到本机，使用 Windows 凭据管理器；"
            "界面只显示掩码，不记录 Key 内容。"
        )
        self._update_api_key_ui()

    def _on_permanent_scope_toggled(self, checked: bool) -> None:
        if checked:
            self._on_permanent_scope_clicked()

    def _on_session_scope_toggled(self, checked: bool) -> None:
        if checked:
            self._on_session_scope_clicked()

    def _on_session_scope_clicked(self) -> None:
        if self._api_key_scope == "session":
            return
        saved = self._saved_api_key
        if not saved:
            self._set_scope_radio_safely("session")
            self._update_api_key_ui()
            return
        if self.switch_scope_confirmer is not None:
            choice = str(self.switch_scope_confirmer())
        else:
            dialog = SwitchToSessionDialog(self)
            dialog.exec()
            choice = dialog.choice()
        if choice == "delete":
            if self._delete_saved_key_internal(
                clear_input=True, context="switch"
            ):
                self._api_key_loaded_from_store = False
                self._set_scope_radio_safely("session")
                self._update_api_key_ui()
            else:
                # Deletion failed: the credential still exists; do not claim
                # the stored key is gone.  Keep a safe, accurate UI.
                self._set_scope_radio_safely("permanent")
                self._update_api_key_ui()
            return
        self._set_scope_radio_safely("session")
        self._api_key_loaded_from_store = bool(
            self._saved_api_key
            and self.api_key_edit.text().strip() == self._saved_api_key.strip()
        )
        self._show_api_action_message(
            "已切换为仅本次使用，本机保存的 Key 仍保留。", "info"
        )
        self.append_log(
            "[API Key] 已切换为仅本次使用，保留本机保存的 Key；本次任务使用输入框中的 Key。"
        )
        self._update_api_key_ui()

    def _on_delete_saved_key_clicked(self) -> None:
        if not self._saved_api_key:
            self._update_api_key_ui()
            return
        if self.delete_saved_key_confirmer is not None:
            confirmed = bool(self.delete_saved_key_confirmer())
        else:
            dialog = DeleteSavedKeyDialog(self)
            confirmed = dialog.exec() == QDialog.DialogCode.Accepted
        if not confirmed:
            return
        current = self.api_key_edit.text().strip()
        saved_clean = self._saved_api_key.strip()
        clear_input = (not current) or current == saved_clean
        if self._delete_saved_key_internal(
            clear_input=clear_input, context="delete_button"
        ):
            self._api_key_loaded_from_store = False
            self._set_scope_radio_safely("session")
            self._update_api_key_ui()

    def _delete_saved_key_internal(
        self, *, clear_input: bool, context: str
    ) -> bool:
        try:
            api_key_store.delete_saved_api_key()
        except api_key_store.CredentialError as exc:
            self._show_api_action_message(CREDENTIAL_DELETE_ERROR_MESSAGE, "error")
            self.append_log(
                f"[API Key] 删除本机保存的 Key 失败（{type(exc).__name__}）；"
                "状态保持不变，不会假装已删除。"
            )
            return False
        self._saved_api_key = None
        self._api_key_loaded_from_store = False
        self._api_key_echo_visible = False
        self._set_scope_radio_safely("session")
        if clear_input:
            self._set_api_key_text("", loading=True)
            self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._show_api_action_message(
            "已删除本机保存的 Key。DeepSeek 平台上的 Key 仍然存在；"
            "如需作废，请在平台后台重置或删除。系统级 DEEPSEEK_API_KEY 不受影响。",
            "success",
        )
        self.append_log(
            "[API Key] 已删除本机保存的 Key（未删除 DeepSeek 平台 Key，也未修改系统环境变量）。"
        )
        self._update_api_key_ui()
        return True

    # ------------------------------------------------------------------
    # Real connection test
    # ------------------------------------------------------------------
    def _build_connection_test_kwargs(self) -> tuple[dict[str, Any] | None, str | None]:
        backend = self.backend_combo.currentData() or "mock"
        if backend != "deepseek":
            return None, MOCK_MESSAGE
        config_path = self._effective_config_path()
        if config_path and not Path(config_path).is_file():
            return (
                None,
                f"配置文件不存在：{config_path}。请检查“翻译高级设置”的配置文件路径，"
                "或清空它后重试。",
            )
        try:
            config = load_api_config(config_path or None)
            overrides: dict[str, Any] = {}
            model = self.model_edit.text().strip()
            base_url = self.base_url_edit.text().strip()
            api_key_env = self.api_key_env_edit.text().strip()
            if model:
                overrides["model"] = model
            if base_url:
                overrides["base_url"] = base_url
            if api_key_env:
                overrides["api_key_env"] = api_key_env
            # Formal translation always sends the GUI timeout spin value.
            overrides["timeout_seconds"] = float(self.timeout_seconds_spin.value())
            config = apply_api_overrides(config, overrides)
        except (ApiConfigError, OSError, ValueError, TypeError) as exc:
            return (
                None,
                f"API 配置不正确：{exc}\n请检查 API 地址（通常只填写 https://api.deepseek.com）、"
                "模型和配置文件，或恢复默认设置后再试。",
            )

        input_key = self.api_key_edit.text().strip()
        saved_live: str | None = None
        if not input_key:
            # Explicitly live-read; never rely only on the startup cache.
            try:
                saved_live = api_key_store.load_saved_api_key()
            except api_key_store.CredentialError as exc:
                return (
                    None,
                    "无法读取已保存的本机 Key。请重新保存 Key，"
                    "或改用仅本次使用模式/系统环境变量后再试。"
                    f"（{type(exc).__name__}）",
                )
            if saved_live:
                self._saved_api_key = saved_live.strip()
                self.permanent_unavailable_label.setVisible(False)
                self._refresh_api_key_controls()
        if not input_key and not saved_live and not self._has_environment_api_key():
            return None, TEST_NO_KEY_MESSAGE
        try:
            key, source = resolve_test_key(
                config,
                input_key=input_key,
                saved_key=saved_live,
                environ=os.environ,
                allow_interactive=False,
            )
        except NoApiKeyError:
            return None, TEST_NO_KEY_MESSAGE
        return (
            {
                "backend": backend,
                "base_url": config.base_url,
                "model": config.model,
                "api_key": key,
                "key_source": source,
                "timeout_seconds": float(config.timeout_seconds),
            },
            None,
        )

    def test_connection(self) -> bool:
        """Button handler: mock/no-key feedback or a real background request."""

        if self.task_running or self._connection_test_running:
            return False
        kwargs, error = self._build_connection_test_kwargs()
        if error is not None or kwargs is None:
            self.last_connection_test_result = None
            self._show_api_test_message(error or TEST_NO_KEY_MESSAGE, "warning")
            if error == MOCK_MESSAGE:
                self.append_log("[API 测试] 未发送请求：当前是演示模式。")
            elif error == TEST_NO_KEY_MESSAGE:
                self.append_log("[API 测试] 未发送请求：输入框、本机保存和环境配置中都没有可用 Key。")
            else:
                self.append_log("[API 测试] 未发送请求：配置或已保存 Key 读取失败。")
            return False
        self._show_api_test_message("正在测试连接…", "info")
        self._connection_test_running = True
        self._refresh_api_key_controls()
        # Disable all task starts while a real request is in flight.
        for button in (self.btn_run_all, self.btn_translate, self.btn_pack):
            button.setEnabled(False)
        self.btn_cancel.setEnabled(False)
        self.append_log(
            f"[API 测试] 开始：Key 来源={kwargs['key_source']}；"
            "请求=GET /models（不支持时回退 POST /chat/completions）。"
        )
        try:
            thread = self.connection_test_thread_factory(kwargs, parent=self)
            thread.finished_result.connect(self._on_connection_test_finished)
            self._connection_test_thread = thread
            thread.start()
        except Exception as exc:  # noqa: BLE001 - thread startup failure
            self._connection_test_running = False
            self._connection_test_thread = None
            self._show_api_test_message(
                "无法启动连接测试。请稍后重试，并查看运行日志。", "error"
            )
            self.append_log(
                f"[API 测试] 启动失败（{type(exc).__name__}）；未发送请求。"
            )
            self._refresh_api_key_controls()
            self._refresh_action_state()
            return False
        return True

    def _on_connection_test_finished(self, result: object) -> None:
        thread = self._connection_test_thread
        if thread is not None:
            thread.wait(3000)
            thread.deleteLater()
        self._connection_test_thread = None
        self._connection_test_running = False
        if not isinstance(result, ConnectionTestResult):
            result = ConnectionTestResult(
                ok=False,
                code="internal_error",
                message="测试连接没有返回有效结果。请查看运行日志后重试。",
            )
        self.last_connection_test_result = result
        self._last_connection_test_result = result
        message = result.message
        if result.key_source and result.code not in {"mock", "no_key"}:
            message += f"\nKey 来源：{result.key_source}"
        kind = "success" if result.ok else ("warning" if result.code in {"mock", "no_key"} else "error")
        self._show_api_test_message(message, kind)
        status = result.http_status if result.http_status is not None else "-"
        outcome = "成功" if result.ok else "失败"
        error_type = result.code or "-"
        request = result.request_path or result.method or "无"
        self.append_log(
            f"[API 测试] 结束：Key 来源={result.key_source or '-'}；"
            f"请求={request}；结果={outcome}；HTTP={status}；错误类型={error_type}。"
        )
        self._refresh_api_key_controls()
        if not self._connection_test_running:
            self._update_api_key_ui()
        if not self.task_running:
            self._refresh_action_state()

    # ------------------------------------------------------------------
    # Drag/drop and import list
    # ------------------------------------------------------------------
    def browse_select_files(self) -> None:
        paths, _selected = QFileDialog.getOpenFileNames(
            self,
            "选择模组文件",
            "",
            "模组与压缩包 (*.jar *.zip);;JAR 文件 (*.jar);;ZIP 文件 (*.zip);;所有文件 (*)",
        )
        if paths:
            self.import_paths(paths)

    def browse_select_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择模组文件夹")
        if path:
            self.import_paths([path])

    def browse_add_jars(self) -> None:
        self.browse_select_files()

    def browse_add_folder(self) -> None:
        self.browse_select_folder()

    def import_paths(self, paths: Iterable[str | Path]) -> list[InputItem]:
        added: list[InputItem] = []
        existing = {str(Path(item.path).resolve()).casefold() for item in self._input_items}
        for raw in paths:
            text = str(raw).strip().strip('"')
            if not text:
                continue
            path = Path(text)
            try:
                resolved = str(path.resolve())
            except OSError:
                resolved = str(path)
            if resolved.casefold() in existing:
                continue
            existing.add(resolved.casefold())
            if path.is_dir():
                kind, supported = "文件夹", True
            elif path.is_file():
                suffix = path.suffix.lower()
                if suffix == ".jar":
                    kind, supported = "JAR", True
                elif suffix == ".zip":
                    kind, supported = "ZIP", True
                else:
                    kind, supported = "不支持", False
            else:
                kind, supported = "不支持", False
            item = InputItem(
                item_id=self._next_item_id,
                path=resolved,
                name=path.name or resolved,
                kind=kind,
                supported=supported,
                status="待扫描",
                reason="" if path.exists() else "路径不存在",
            )
            self._next_item_id += 1
            self._input_items.append(item)
            added.append(item)
        if added:
            if not self._auto_translation or self.translate_output_edit.text().strip() in ("", self._auto_translation):
                self._update_default_outputs_for_inputs()
            self.append_log(
                "[导入] 已添加 "
                + "、".join(f"{item.name}（{item.kind}）" for item in added[:5])
                + (" 等" if len(added) > 5 else "")
            )
            self._refresh_input_table()
            self._refresh_output_summary()
            self._refresh_action_state()
        return added

    def add_inputs(self, paths: Iterable[str | Path]) -> list[InputItem]:
        return self.import_paths(paths)

    def remove_input_item(self, item_id: int) -> bool:
        if self.task_running:
            return False
        before = len(self._input_items)
        self._input_items = [item for item in self._input_items if item.item_id != item_id]
        if len(self._input_items) == before:
            return False
        self._refresh_input_table()
        self.append_log("[列表] 已从待处理列表移除项目（未删除磁盘文件）。")
        return True

    def clear_inputs(self) -> None:
        if self.task_running:
            return
        self._input_items.clear()
        self._archive_refs.clear()
        self._refresh_input_table()
        self._refresh_output_summary()
        self._refresh_action_state()

    def input_items(self) -> list[InputItem]:
        return list(self._input_items)

    def input_paths(self) -> list[str]:
        return [item.path for item in self._input_items if item.supported]

    def _refresh_input_table(self) -> None:
        table = self.input_table
        table.setRowCount(len(self._input_items))
        style = self.style()
        for row, item in enumerate(self._input_items):
            if item.kind == "文件夹":
                icon = style.standardIcon(QStyle.StandardPixmap.SP_DirIcon)
            elif item.supported:
                icon = style.standardIcon(QStyle.StandardPixmap.SP_FileIcon)
            else:
                icon = style.standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning)
            name_item = QTableWidgetItem(icon, item.name)
            name_item.setToolTip(item.path + (f"\n{item.reason}" if item.reason else ""))
            type_item = QTableWidgetItem(item.kind)
            status_text = item.status + (f"：{item.reason}" if item.reason and item.status == "失败" else "")
            status_item = QTableWidgetItem(status_text)
            status_item.setToolTip(item.reason or status_text)
            table.setItem(row, 0, name_item)
            table.setItem(row, 1, type_item)
            table.setItem(row, 2, status_item)
            remove_button = QPushButton("移除")
            remove_button.setObjectName("inputRemoveButton")
            remove_button.setStyleSheet(
                "QPushButton { padding: 2px 6px; min-height: 18px; font-size: 8.5pt; }"
            )
            remove_button.clicked.connect(
                lambda _checked=False, item_id=item.item_id: self.remove_input_item(item_id)
            )
            table.setCellWidget(row, 3, remove_button)
            table.setRowHeight(row, 30)
        table.setVisible(bool(self._input_items))
        supported = sum(1 for item in self._input_items if item.supported)
        unsupported = len(self._input_items) - supported
        if not self._input_items:
            self.input_summary.setText("尚未添加任何模组。")
        else:
            self.input_summary.setText(
                f"已添加 {len(self._input_items)} 个项目 · 可处理 {supported} 个"
                + (f" · 不支持 {unsupported} 个" if unsupported else "")
            )

    # ------------------------------------------------------------------
    # Paths / form collection
    # ------------------------------------------------------------------
    def _default_scan_output_for(self, translation_dir: str) -> str:
        if not translation_dir:
            return ""
        return str(Path(translation_dir) / ".mc-lang-packer" / "scan-output")

    def _default_pack_output_for(self, translation_dir: str) -> str:
        # Portable default: resources packs live under mc-lang-packer-data/output.
        return str(output_dir())

    def _update_default_outputs_for_inputs(self) -> None:
        paths = self.input_paths()
        if not paths:
            return
        defaults = default_outputs(paths)
        current = self.translate_output_edit.text().strip()
        if not current or (self._auto_translation and current == self._auto_translation):
            self.translate_output_edit.setText(defaults["translate_output"])
            self._auto_translation = defaults["translate_output"]
        current_pack = self.pack_output_edit.text().strip()
        if not current_pack or (self._auto_pack and current_pack == self._auto_pack):
            self.pack_output_edit.setText(defaults["pack_output"])
            self._auto_pack = defaults["pack_output"]
        current_scan = self.scan_output_edit.text().strip()
        default_scan = self._default_scan_output_for(self.translate_output_edit.text().strip())
        if not current_scan or (self._auto_scan and current_scan == self._auto_scan):
            self.scan_output_edit.setText(default_scan)
            self._auto_scan = default_scan

    def _browse_dir_into(self, edit: QLineEdit, title: str) -> None:
        start = edit.text().strip() or str(Path.cwd())
        path = QFileDialog.getExistingDirectory(self, title, start)
        if path:
            edit.setText(path)
            self._refresh_output_summary()

    def _browse_config(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择本机配置文件", "", "JSON 文件 (*.json);;所有文件 (*)"
        )
        if path:
            self.config_edit.setText(path)

    def _browse_cache_file(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "选择缓存文件路径", "", "JSON 文件 (*.json);;所有文件 (*)"
        )
        if path:
            self.cache_file_edit.setText(path)

    def _browse_translate_output(self) -> None:
        start = self.translate_output_edit.text().strip() or str(Path.cwd())
        path = QFileDialog.getExistingDirectory(
            self, "选择翻译结果目录", start
        )
        if path:
            self.set_translation_directory(path)
            self._refresh_output_summary()

    def browse_translate_output(self) -> None:
        self._browse_translate_output()

    def _on_translation_dir_edited(self) -> None:
        text = self.translate_output_edit.text().strip()
        if text == self._loaded_root:
            return
        if text:
            self._auto_translation = "" if text != self._auto_translation else self._auto_translation
            if not self.pack_output_edit.text().strip() or (
                self._auto_pack and self.pack_output_edit.text().strip() == self._auto_pack
            ):
                new_pack = self._default_pack_output_for(text)
                self.pack_output_edit.setText(new_pack)
                self._auto_pack = new_pack
            if not self.scan_output_edit.text().strip() or (
                self._auto_scan and self.scan_output_edit.text().strip() == self._auto_scan
            ):
                new_scan = self._default_scan_output_for(text)
                self.scan_output_edit.setText(new_scan)
                self._auto_scan = new_scan
        self.reload_translation_directory(user_initiated=False)
        self._refresh_output_summary()

    def _refresh_output_summary(self) -> None:
        values = self.collect_form_values()
        self.output_summary.setText(self._format_output_summary(values, {}))

    def collect_form_values(self) -> dict[str, Any]:
        translation_dir = self.translate_output_edit.text().strip()
        pack_output = self.pack_output_edit.text().strip()
        scan_output = self.scan_output_edit.text().strip() or self._default_scan_output_for(translation_dir)
        scan_report = (
            str(Path(scan_output) / "scan_report.json") if scan_output else ""
        )
        pack_name = self.pack_name_edit.text()
        identity = pack_identity(pack_name)
        backend = self.backend_combo.currentData() or self.backend_combo.currentText()
        config_value = self.config_edit.text().strip()
        if not config_value and config_file().is_file():
            config_value = str(config_file())
        cache_value = self.cache_file_edit.text().strip() or str(
            cache_dir() / "translation_cache.json"
        )
        return {
            "input_paths": [item.path for item in self._input_items if item.supported],
            "scan_input_paths": [],
            "is_folder_input": any(item.kind == "文件夹" for item in self._input_items),
            "max_depth": 0,
            "scan_output": scan_output,
            "scan_report": scan_report,
            "translate_output": translation_dir,
            "pack_output": pack_output,
            "pack_input_dir": "",
            "pack_name": pack_name,
            "pack_description": identity["pack_description"],
            "zip_filename": identity["zip_filename"],
            "source_language": self.source_language_edit.text().strip(),
            "target_language": self.target_language_edit.text().strip().lower(),
            "backend": backend,
            "model": self.model_edit.text().strip(),
            "prompt_version": self.prompt_version_edit.text().strip(),
            "config_file": config_value,
            "api_key_env": self.api_key_env_edit.text().strip(),
            "base_url": self.base_url_edit.text().strip(),
            "batch_size": int(self.batch_size_spin.value()),
            "max_concurrency": int(self.max_concurrency_spin.value()),
            "timeout_seconds": float(self.timeout_seconds_spin.value()),
            "max_retries": int(self.max_retries_spin.value()),
            "temperature": float(self.temperature_spin.value()),
            "max_tokens": int(self.max_tokens_spin.value()),
            "request_interval_seconds": float(self.request_interval_spin.value()),
            "max_total_tokens": int(self.max_total_tokens_spin.value()),
            "max_estimated_cost_cny": float(self.max_estimated_cost_spin.value()),
            "translate_dry_run": bool(self.translate_dry_run_check.isChecked()),
            "force_translate": bool(self.force_translate_check.isChecked()),
            "overwrite_target": bool(self.overwrite_target_check.isChecked()),
            "rescan": bool(self.rescan_check.isChecked()),
            "limit": int(self.limit_spin.value()),
            "translate_modid": "",
            "language": "",
            "include_status": self.include_status_edit.text().strip(),
            "cache_file": cache_value,
            "strict_placeholders": bool(self.strict_placeholders_check.isChecked()),
            "pack_target_language": self.pack_target_language_edit.text().strip().lower(),
            "mc_version": self.mc_version_edit.text().strip(),
            "include_failed": False,
            "overwrite_output": True,
            "overwrite_zip": True,
            "clean_output": True,
            "no_zip": False,
            "pack_dry_run": bool(self.pack_dry_run_check.isChecked()),
            "keep_resource_pack": bool(self.keep_resource_pack_check.isChecked()),
            "generate_pack_report": bool(self.generate_pack_report_check.isChecked()),
            "check_pack_keys": bool(self.check_pack_keys_check.isChecked()),
            "pack_conflict_policy": self.pack_conflict_policy_combo.currentData() or "block",
            "auto_modid": True,
            "local_metadata_enabled": True,
            "modrinth_fallback_enabled": bool(self.modrinth_fallback_check.isChecked()),
            "nested_jar_policy": "record_only",
            "non_jar_policy": "retain_unsupported",
            "keep_modid_downloads": bool(self.keep_modid_downloads_check.isChecked()),
            "modid_selection_file": "",
            "modid_download_dir": "",
            "readable_naming": "display_language",
        }

    # ------------------------------------------------------------------
    # Loading existing translation directories
    # ------------------------------------------------------------------
    def set_translation_directory(self, path: str | os.PathLike[str]) -> None:
        text = str(path)
        self.translate_output_edit.setText(text)
        self._auto_translation = ""
        old_pack = self.pack_output_edit.text().strip()
        if not old_pack or (self._auto_pack and old_pack == self._auto_pack):
            new_pack = self._default_pack_output_for(text)
            self.pack_output_edit.setText(new_pack)
            self._auto_pack = new_pack
        old_scan = self.scan_output_edit.text().strip()
        if not old_scan or (self._auto_scan and old_scan == self._auto_scan):
            new_scan = self._default_scan_output_for(text)
            self.scan_output_edit.setText(new_scan)
            self._auto_scan = new_scan
        self.reload_translation_directory(user_initiated=False)
        self._refresh_output_summary()

    def _load_source_map(self, root: Path) -> dict[str, str]:
        path = root / ".mc-lang-packer" / "source_map.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        if isinstance(payload, dict):
            return {str(k): str(v) for k, v in payload.items()}
        return {}

    def reload_translation_directory(
        self,
        user_initiated: bool = False,
        *,
        archive_check_method: str = "refresh",
    ) -> dict[str, Any] | None:
        text = self.translate_output_edit.text().strip()
        root = Path(text) if text else None
        self._loaded_root = text
        self._last_pack_report = None
        if root is None or not root.is_dir():
            self._manifest = None
            self._selected_file_ids.clear()
            self._active_file_id = None
            self._refresh_translation_views()
            return None
        source_map = self._load_source_map(root) or dict(self._source_map)
        scan_candidate = None
        scan_output_text = self.scan_output_edit.text().strip()
        for candidate in (
            Path(scan_output_text) / "scan_report.json" if scan_output_text else None,
            root / ".mc-lang-packer" / "scan-output" / "scan_report.json",
            root / ".mc-lang-packer" / "scan_report.json",
        ):
            if candidate is not None and candidate.is_file():
                scan_candidate = candidate
                break
        try:
            manifest = load_or_recover_manifest(
                root,
                scan_report_path=scan_candidate,
                source_map=source_map,
                archive_check_method=archive_check_method,
            )
        except (ManifestError, OSError) as exc:
            self.show_error(f"无法读取翻译目录：{exc}")
            self.append_log("[错误] " + str(exc))
            self._manifest = None
            self._refresh_translation_views()
            return None
        self._manifest = manifest
        self._refresh_translation_views()
        if manifest is not None:
            counts = summarize_entries(manifest["entries"])
            self.recognition_label.setText(
                f"翻译清单：共 {counts['total']} 个条目 · 成功 {counts['completed']} · "
                f"失败 {counts['failed']} · 未确认 {counts['mod_id_unconfirmed']}"
            )
            if user_initiated:
                self.append_log(
                    f"[刷新] 已加载翻译目录：{root}（{counts['total']} 个条目）"
                )
        elif user_initiated:
            self.append_log("[刷新] 翻译目录中没有可恢复的翻译文件。")
        self._refresh_output_summary()
        return manifest

    def refresh_translation_manifest(
        self, *, archive_check_method: str = "refresh"
    ) -> dict[str, Any] | None:
        text = self.translate_output_edit.text().strip()
        if not text or not Path(text).is_dir():
            return None
        try:
            manifest = load_manifest(text, archive_check_method=archive_check_method)
        except ManifestError as exc:
            self.show_error(f"无法刷新翻译清单：{exc}")
            return None
        self._manifest = manifest
        self._refresh_translation_views()
        return manifest

    def _sync_manifest_for_task(
        self, root: Path | None = None
    ) -> dict[str, Any] | None:
        """Re-check entry files (including archived old files) at task start."""

        target = root or self._translation_root()
        if not target or not (target / MANIFEST_FILENAME).is_file():
            return self._manifest
        try:
            manifest = load_manifest(
                target, sync=True, archive_check_method="task_start"
            )
        except (ManifestError, OSError) as exc:
            self.append_log("[警告] 任务开始前刷新翻译清单失败：" + str(exc))
            return self._manifest
        if manifest is not None:
            self._manifest = manifest
            self._loaded_root = str(target)
            self._refresh_translation_views()
        return manifest

    # ------------------------------------------------------------------
    # Translation list / pack selection
    # ------------------------------------------------------------------
    def _manifest_entries(self) -> list[dict[str, Any]]:
        if not self._manifest:
            return []
        return [dict(item) for item in self._manifest.get("entries", [])]

    def _translation_root(self) -> Path:
        return Path(self.translate_output_edit.text().strip())

    def set_translation_search(self, text: str) -> None:
        self.translation_search_edit.blockSignals(True)
        self.translation_search_edit.setText(text)
        self.translation_search_edit.blockSignals(False)
        self._refresh_translation_rows()

    def set_translation_sort(self, sort_by: str, *, reverse: bool = False) -> None:
        index = self.translation_sort_combo.findData(sort_by)
        if index >= 0:
            self.translation_sort_combo.blockSignals(True)
            self.translation_sort_combo.setCurrentIndex(index)
            self.translation_sort_combo.blockSignals(False)
        self.translation_sort_reverse_button.blockSignals(True)
        self.translation_sort_reverse_button.setChecked(bool(reverse))
        self.translation_sort_reverse_button.blockSignals(False)
        self._refresh_translation_rows()

    def visible_translation_entries(self) -> list[dict[str, Any]]:
        entries = self._manifest_entries()
        return filter_and_sort_entries(
            entries,
            self.translation_search_edit.text(),
            str(self.translation_sort_combo.currentData() or "name"),
            reverse=self.translation_sort_reverse_button.isChecked(),
        )

    def _refresh_translation_views(self) -> None:
        entries = self._manifest_entries()
        counts = summarize_entries(entries)
        self.translation_list_section.set_title(f"翻译文件（{len(entries)}）")
        parts = [
            f"共 {counts['total']} 个",
            f"成功 {counts['completed']}",
            f"失败 {counts['failed']}",
            f"未确认 {counts['mod_id_unconfirmed']}",
        ]
        if counts["deleted"]:
            parts.append(f"已删除 {counts['deleted']}")
        self.translation_counts_label.setText(" · ".join(parts) if entries else "暂无翻译文件")
        self._refresh_translation_rows()
        self._refresh_pack_table()
        if self._active_file_id and not any(
            item["file_id"] == self._active_file_id for item in entries
        ):
            self._active_file_id = None

    def _clear_translation_rows(self) -> None:
        while self.translation_rows_layout.count():
            item = self.translation_rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._translation_rows = {}

    def _refresh_translation_rows(self) -> None:
        if not hasattr(self, "translation_rows_layout"):
            return
        self._clear_translation_rows()
        entries = self.visible_translation_entries()
        base_entries = self._manifest_entries()
        self.translation_empty_label.setVisible(not entries)
        if not entries:
            self.translation_empty_label.setText(
                "暂无翻译文件" if not base_entries else "没有匹配的翻译文件"
            )
        for entry in entries:
            row = TranslationRow(entry)
            row.activated.connect(self._on_translation_row_activated)
            row.info_requested.connect(self.show_entry_info)
            row.open_folder_requested.connect(self.open_entry_folder)
            row.open_file_requested.connect(self.open_entry_file)
            row.delete_requested.connect(
                lambda fid: self.delete_entry(fid, confirm=True)
            )
            if entry.get("file_id") == self._active_file_id:
                row.setProperty("activeRow", True)
            self._translation_rows[str(entry.get("file_id"))] = row
            self.translation_rows_layout.addWidget(row)
        self.translation_rows_layout.addStretch(1)
        self.translation_scroll.setVisible(bool(entries))
        if entries:
            sample = next(iter(self._translation_rows.values()))
            row_height = max(
                94, sample.minimumHeight(), sample.sizeHint().height()
            )
            visible_rows = min(len(entries), 3)
            desired = min(330, visible_rows * row_height + max(0, visible_rows - 1) * 5 + 8)
            self.translation_scroll.setMinimumHeight(max(96, desired))
            self.translation_scroll.setMaximumHeight(min(340, max(104, desired + 4)))
        else:
            self.translation_scroll.setMinimumHeight(100)
            self.translation_scroll.setMaximumHeight(120)

    def _on_translation_row_activated(self, file_id: str) -> None:
        self._active_file_id = file_id
        for fid, row in self._translation_rows.items():
            row.setProperty("activeRow", fid == file_id)
            style = row.style()
            if style is not None:
                style.unpolish(row)
                style.polish(row)
            row.update()

    def _eligible_entries(self) -> list[dict[str, Any]]:
        root = self._translation_root()
        result: list[dict[str, Any]] = []
        for entry in self._manifest_entries():
            ok, _reason = entry_packability(root, entry)
            if ok:
                result.append(entry)
        return result

    def selected_file_ids(self) -> list[str]:
        return [
            entry["file_id"]
            for entry in self._manifest_entries()
            if entry.get("file_id") in self._selected_file_ids
        ]

    def selected_pack_file_ids(self) -> list[str]:
        return self.selected_file_ids()

    def _refresh_pack_table(self) -> None:
        if not hasattr(self, "pack_table"):
            return
        root = self._translation_root()
        entries = self._manifest_entries()
        eligible_ids = {
            entry["file_id"] for entry in self._eligible_entries()
        }
        # Prune selections that are no longer eligible (deleted/corrupt/failed).
        self._selected_file_ids &= eligible_ids
        self._updating_pack_table = True
        self.pack_table.blockSignals(True)
        try:
            self.pack_table.setRowCount(len(entries))
            self._pack_rows = {}
            style = self.style()
            for row, entry in enumerate(entries):
                fid = str(entry.get("file_id"))
                self._pack_rows[fid] = row
                ok, reason = entry_packability(root, entry)
                check_item = QTableWidgetItem()
                check_item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | (
                        Qt.ItemFlag.ItemIsUserCheckable
                        if ok
                        else Qt.ItemFlag.NoItemFlags
                    )
                )
                if ok:
                    check_item.setCheckState(
                        Qt.CheckState.Checked
                        if fid in self._selected_file_ids
                        else Qt.CheckState.Unchecked
                    )
                self.pack_table.setItem(row, 0, check_item)
                icon = (
                    style.standardIcon(QStyle.StandardPixmap.SP_FileIcon)
                    if entry.get("status") == "completed"
                    else style.standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning)
                )
                name_item = QTableWidgetItem(
                    icon,
                    f"{entry.get('display_name') or '未命名模组'}\n"
                    f"{entry.get('english_name') or ''} · {entry.get('version') or '—'}",
                )
                name_item.setToolTip(
                    f"可读文件：{entry.get('readable_file') or '—'}\n"
                    f"显示名来源：{entry.get('display_name_source')}"
                )
                self.pack_table.setItem(row, 1, name_item)
                file_item = QTableWidgetItem(
                    f"{entry.get('readable_file') or '—'}\n"
                    f"{entry.get('mod_id') or '未确认'}"
                )
                file_item.setToolTip(
                    f"可读文件：{entry.get('readable_file') or '—'}\n"
                    f"模组 ID：{entry.get('mod_id') or '未确认'}"
                )
                self.pack_table.setItem(row, 2, file_item)
                self.pack_table.setItem(
                    row,
                    3,
                    QTableWidgetItem(
                        f"{entry.get('language') or '—'} · {entry.get('key_count') or 0} 键"
                    ),
                )
                status_label = STATUS_LABELS.get(str(entry.get("status")), str(entry.get("status")))
                if not ok:
                    if entry.get("status") == "failed":
                        status_label = "翻译失败 · 需重新翻译"
                    elif entry.get("status") == "deleted":
                        status_label = "已删除 · 文件缺失"
                    elif entry.get("status") == "mod_id_unconfirmed":
                        status_label = "未确认 · 禁止打包"
                    elif entry.get("status") == "historical":
                        status_label = "历史翻译 · 需手动恢复"
                    elif reason and "JSON" in reason:
                        status_label = "JSON 损坏 · 不可打包"
                    elif reason and "缺失" in reason:
                        status_label = "文件缺失 · 不可打包"
                    elif reason:
                        status_label = f"{status_label} · {reason}"
                status_item = QTableWidgetItem(status_label)
                status_item.setToolTip(
                    (reason or STATUS_LABELS.get(str(entry.get("status")), "")) or status_label
                )
                if not ok:
                    status_item.setForeground(Qt.GlobalColor.darkRed)
                self.pack_table.setItem(row, 4, status_item)
                self.pack_table.setRowHeight(row, 44)
        finally:
            self.pack_table.blockSignals(False)
            self._updating_pack_table = False
        self._update_pack_counts()

    def _update_pack_counts(self) -> None:
        eligible = len(self._eligible_entries())
        selected = len(self._selected_file_ids)
        self.pack_selection_label.setText(f"已选 {selected} 个 · 可打包 {eligible} 个")
        self.pack_count_label.setText(f"可打包 {eligible} 个 · 已选 {selected} 个")
        self.btn_pack.setText(f"打包资源包（已选 {selected} 个）")
        selected_languages = {
            str(entry.get("language"))
            for entry in self._eligible_entries()
            if entry.get("file_id") in self._selected_file_ids
        }
        if len(selected_languages) == 1:
            language = next(iter(selected_languages))
            if self.pack_target_language_edit.text().strip() != language:
                self.pack_target_language_edit.blockSignals(True)
                self.pack_target_language_edit.setText(language)
                self.pack_target_language_edit.blockSignals(False)

    def _on_pack_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_pack_table or item.column() != 0:
            return
        row = item.row()
        file_id = next(
            (fid for fid, row_index in self._pack_rows.items() if row_index == row),
            None,
        )
        if file_id is None:
            return
        if not (
            item.flags() & Qt.ItemFlag.ItemIsUserCheckable
        ):
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._selected_file_ids.add(file_id)
        else:
            self._selected_file_ids.discard(file_id)
        self._update_pack_counts()

    def set_pack_entry_checked(self, file_id: str, checked: bool) -> bool:
        entry = next(
            (item for item in self._manifest_entries() if item.get("file_id") == file_id),
            None,
        )
        if entry is None:
            return False
        if checked:
            ok, _reason = entry_packability(self._translation_root(), entry)
            if not ok:
                return False
            self._selected_file_ids.add(file_id)
        else:
            self._selected_file_ids.discard(file_id)
        self._refresh_pack_table()
        return True

    def select_all_pack_entries(self) -> None:
        self._selected_file_ids = {entry["file_id"] for entry in self._eligible_entries()}
        self._refresh_pack_table()

    def clear_pack_selection(self) -> None:
        self._selected_file_ids.clear()
        self._refresh_pack_table()

    def invert_pack_selection(self) -> None:
        eligible = {entry["file_id"] for entry in self._eligible_entries()}
        self._selected_file_ids = eligible - self._selected_file_ids
        self._refresh_pack_table()

    # ------------------------------------------------------------------
    # Entry actions
    # ------------------------------------------------------------------
    def _entry_by_id(self, file_id: str) -> dict[str, Any] | None:
        return next(
            (item for item in self._manifest_entries() if item.get("file_id") == file_id),
            None,
        )

    def _active_or_fallback_entry(self) -> dict[str, Any] | None:
        if self._active_file_id:
            entry = self._entry_by_id(self._active_file_id)
            if entry is not None:
                return entry
        entries = self.visible_translation_entries()
        return entries[0] if entries else None

    def show_entry_info(self, file_id: str) -> bool:
        entry = self._entry_by_id(file_id)
        if entry is None:
            return False
        root = self._translation_root()
        details = entry_details(root, entry)
        self._active_file_id = file_id
        dialog = EntryInfoDialog(details, parent=self)
        dialog.edit_display_requested.connect(self._edit_display_name_for)
        dialog.edit_modid_requested.connect(self._edit_modid_for)
        dialog.archive_display_requested.connect(self._archive_display_for)
        dialog.confirm_filename_requested.connect(self._confirm_filename_for)
        dialog.use_filename_requested.connect(self._use_filename_for)
        dialog.archive_filename_requested.connect(self._archive_filename_for)
        dialog.keep_old_filename_requested.connect(self._keep_old_filename_for)
        dialog.mark_archived_deleted_requested.connect(
            self._mark_archived_deleted_for
        )
        if self.entry_info_factory is not None:
            self.entry_info_factory(details)
            return True
        dialog.exec()
        return True

    def open_entry_folder(self, file_id: str) -> bool:
        entry = self._entry_by_id(file_id)
        if entry is None:
            return False
        path = readable_path(self._translation_root(), entry)
        if path is None or not path.is_file():
            self.show_error("可读翻译文件不存在，无法定位。")
            return False
        directory = path.parent
        try:
            if self.folder_opener is not None:
                ok = bool(self.folder_opener(directory, path))
            elif os.name == "nt":
                ok = bool(
                    QProcess.startDetached(
                        "explorer.exe", ["/select,", str(path)]
                    )
                )
            else:
                ok = bool(
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))
                )
        except Exception as exc:
            self.show_error(f"无法打开所在文件夹：{exc}")
            return False
        if not ok:
            ok = bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))))
        if ok:
            self.append_log(f"[打开] 翻译文件所在目录：{directory}")
        return ok

    def open_entry_file(self, file_id: str) -> bool:
        entry = self._entry_by_id(file_id)
        if entry is None:
            return False
        path = readable_path(self._translation_root(), entry)
        if path is None or not path.is_file():
            self.show_error("可读翻译文件不存在，无法打开。")
            return False
        try:
            if self.file_opener is not None:
                ok = bool(self.file_opener(path))
            else:
                ok = bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))))
        except Exception as exc:
            self.show_error(f"无法打开翻译文件：{exc}")
            return False
        if ok:
            self.append_log(f"[打开] 翻译文件：{path}")
        return ok

    def _confirm_delete(self, entry: Mapping[str, Any]) -> bool:
        if self.delete_confirmer is not None:
            return bool(self.delete_confirmer(str(entry.get("file_id")), entry))
        result = QMessageBox.question(
            self,
            "删除翻译结果",
            "删除的是翻译结果文件，不会删除原始模组。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return result == QMessageBox.StandardButton.Yes

    def delete_entry(self, file_id: str, confirm: bool = True) -> bool:
        entry = self._entry_by_id(file_id)
        if entry is None:
            return False
        if confirm and not self._confirm_delete(entry):
            return False
        try:
            deleted = delete_readable_entry(
                self._translation_root(), file_id
            )
        except (ManifestError, OSError) as exc:
            self.show_error(f"删除翻译结果失败：{exc}")
            self.append_log("[错误] " + str(exc))
            return False
        self._selected_file_ids.discard(file_id)
        self.append_log(
            f"[删除] 已删除可读翻译文件：{deleted.get('readable_file')}（原始模组未删除）"
        )
        self.reload_translation_directory(user_initiated=False)
        self._refresh_output_summary()
        return True

    def _edit_display_name_for(self, file_id: str) -> bool:
        entry = self._entry_by_id(file_id)
        if entry is None:
            return False
        new_name: str | None
        if self.display_name_editor is not None:
            new_name = self.display_name_editor(dict(entry))
        else:
            text, ok = QInputDialog.getText(
                self,
                "修改显示名",
                "新的显示名（仅影响可读文件名和界面展示，不改变模组 ID）：",
                QLineEdit.EchoMode.Normal,
                str(entry.get("display_name") or ""),
            )
            new_name = text if ok else None
        if new_name is None:
            return False
        return self.set_entry_display_name(file_id, new_name)

    def _edit_active_display_name(self) -> None:
        entry = self._active_or_fallback_entry()
        if entry is None:
            self.show_error("请先在翻译文件列表中选择一个条目。")
            return
        self._edit_display_name_for(str(entry["file_id"]))

    def _resolve_rename_conflict(
        self, entry: Mapping[str, Any], target_name: str
    ) -> str | None:
        if self.rename_conflict_resolver is not None:
            return self.rename_conflict_resolver(dict(entry), target_name)
        box = QMessageBox(self)
        box.setWindowTitle("可读文件名已存在")
        box.setText(
            f"目标可读文件已存在，不会覆盖：\n{target_name}\n\n请选择处理方式。"
        )
        cancel_button = box.addButton(
            "取消", QMessageBox.ButtonRole.RejectRole
        )
        auto_button = box.addButton(
            "自动追加序号", QMessageBox.ButtonRole.AcceptRole
        )
        manual_button = box.addButton(
            "手动指定新文件名…", QMessageBox.ButtonRole.ActionRole
        )
        box.exec()
        clicked = box.clickedButton()
        if clicked is auto_button:
            return "auto_suffix"
        if clicked is manual_button:
            text, ok = QInputDialog.getText(
                self,
                "手动指定可读文件名",
                "新的可读文件名（含 .json；不会覆盖已有文件）：",
                QLineEdit.EchoMode.Normal,
                target_name,
            )
            if ok and text.strip():
                return text.strip()
        _ = cancel_button
        return None

    def _run_rename_operation(
        self, file_id: str, operation: Callable[[str, str | None], dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Run a rename/archive operation, resolving target conflicts safely."""

        try:
            return operation("cancel", None)
        except ReadableFileTargetExistsError as exc:
            entry = self._entry_by_id(file_id) or {}
            choice = self._resolve_rename_conflict(entry, exc.target_name)
            if choice in (None, "", "cancel"):
                self.append_log("[重命名] 目标文件已存在，玩家取消；未覆盖任何文件。")
                return None
            if choice == "auto_suffix":
                try:
                    return operation("auto_suffix", None)
                except (ManifestError, OSError, ValueError) as exc2:
                    self.show_error(f"重命名失败：{exc2}")
                    self.append_log("[错误] " + str(exc2))
                    return None
            try:
                return operation("cancel", str(choice))
            except ReadableFileTargetExistsError as exc2:
                message = f"目标可读文件名仍存在，未覆盖：{exc2.target_name}"
                self.show_error(message)
                self.append_log("[错误] " + message)
                return None
            except (ManifestError, OSError, ValueError) as exc2:
                self.show_error(f"重命名失败：{exc2}")
                self.append_log("[错误] " + str(exc2))
                return None
        except (ManifestError, OSError, ValueError) as exc:
            self.show_error(f"重命名失败：{exc}")
            self.append_log("[错误] " + str(exc))
            return None

    def set_entry_display_name(
        self, file_id: str, new_name: str, *, archive_old: bool = False
    ) -> bool:
        root = self._translation_root()

        def operation(policy: str, manual: str | None) -> dict[str, Any]:
            return set_display_name(
                root,
                file_id,
                new_name,
                on_conflict=policy,
                new_readable_name=manual,
                archive_old=archive_old,
            )

        entry = self._run_rename_operation(file_id, operation)
        if entry is None:
            return False
        self._active_file_id = file_id
        if archive_old:
            self.append_log(
                f"[显示名] 已手动修改为“{entry['display_name']}”，来源 user_override（1.0）；"
                f"旧文件已归档：{entry.get('archived_readable_file')}，当前可读文件：{entry['readable_file']}"
            )
        else:
            self.append_log(
                f"[显示名] 已手动修改为“{entry['display_name']}”，来源 user_override（1.0），可读文件：{entry['readable_file']}"
            )
        self.reload_translation_directory(user_initiated=False)
        return True

    def archive_entry_with_display_name(
        self, file_id: str, new_name: str
    ) -> bool:
        return self.set_entry_display_name(file_id, new_name, archive_old=True)

    def _archive_display_for(self, file_id: str) -> bool:
        entry = self._entry_by_id(file_id)
        if entry is None:
            return False
        if self.display_name_editor is not None:
            new_name = self.display_name_editor(dict(entry))
        else:
            text, ok = QInputDialog.getText(
                self,
                "保留旧文件并另存新文件",
                "请输入新的显示名（旧可读文件会保留并记入 archived_*）：",
                QLineEdit.EchoMode.Normal,
                str(entry.get("display_name") or ""),
            )
            new_name = text if ok else None
        if new_name is None:
            return False
        return self.set_entry_display_name(
            file_id, str(new_name), archive_old=True
        )

    def _confirm_filename_for(self, file_id: str) -> bool:
        try:
            entry = confirm_filename_name(
                self._translation_root(), file_id, rename_readable=False
            )
        except (ManifestError, OSError, ValueError) as exc:
            self.show_error(f"确认文件名候选失败：{exc}")
            self.append_log("[错误] " + str(exc))
            return False
        self._active_file_id = file_id
        self.append_log(
            f"[文件名候选] 已确认使用“{entry['display_name']}”，来源仍为 filename_hint（0.55）；可读文件未自动改名：{entry['readable_file']}"
        )
        self.reload_translation_directory(user_initiated=False)
        return True

    def confirm_filename_candidate(self, file_id: str) -> bool:
        return self._confirm_filename_for(file_id)

    def _use_filename_for(self, file_id: str, archive_old: bool = False) -> bool:
        root = self._translation_root()

        def operation(policy: str, manual: str | None) -> dict[str, Any]:
            return use_filename_candidate(
                root,
                file_id,
                archive_old=archive_old,
                on_conflict=policy,
                new_readable_name=manual,
            )

        entry = self._run_rename_operation(file_id, operation)
        if entry is None:
            return False
        self._active_file_id = file_id
        if archive_old:
            self.append_log(
                f"[文件名候选] 已使用“{entry['display_name']}”并确认；旧可读文件归档为：{entry.get('archived_readable_file')}，当前：{entry['readable_file']}"
            )
        else:
            self.append_log(
                f"[文件名候选] 已使用“{entry['display_name']}”并确认；可读文件：{entry['readable_file']}"
            )
        self.reload_translation_directory(user_initiated=False)
        return True

    def use_filename_candidate_for(self, file_id: str) -> bool:
        return self._use_filename_for(file_id, archive_old=False)

    def use_filename_candidate(self, file_id: str, *, archive_old: bool = False) -> bool:
        return self._use_filename_for(file_id, archive_old=archive_old)

    def _archive_filename_for(self, file_id: str) -> bool:
        return self._use_filename_for(file_id, archive_old=True)

    def archive_filename_candidate(self, file_id: str) -> bool:
        return self._archive_filename_for(file_id)

    def _keep_old_filename_for(self, file_id: str) -> bool:
        try:
            entry = keep_old_filename_display(self._translation_root(), file_id)
        except (ManifestError, OSError, ValueError) as exc:
            self.show_error(f"保留旧名称失败：{exc}")
            self.append_log("[错误] " + str(exc))
            return False
        self._active_file_id = file_id
        self.append_log(
            f"[文件名候选] 已保留旧名称“{entry['display_name']}”并转为 user_override（1.0），后续扫描不会覆盖。"
        )
        self.reload_translation_directory(user_initiated=False)
        return True

    def keep_old_filename_display_for(self, file_id: str) -> bool:
        return self._keep_old_filename_for(file_id)

    def keep_old_filename_display(self, file_id: str) -> bool:
        return self._keep_old_filename_for(file_id)

    def _mark_archived_deleted_for(self, file_id: str) -> bool:
        try:
            entry = mark_archived_readable_deleted(
                self._translation_root(), file_id, method="manual"
            )
        except (ManifestError, OSError, ValueError) as exc:
            self.show_error(f"标记归档文件失败：{exc}")
            self.append_log("[错误] " + str(exc))
            return False
        self._active_file_id = file_id
        self.append_log(
            f"[归档] 已手动将归档文件标记为已删除：{entry.get('archived_readable_file')}（当前可读文件仍为 {entry.get('readable_file')}）"
        )
        self.reload_translation_directory(user_initiated=False)
        return True

    def mark_archived_entry_deleted(self, file_id: str) -> bool:
        return self._mark_archived_deleted_for(file_id)

    def mark_archived_readable_deleted(self, file_id: str) -> bool:
        return self._mark_archived_deleted_for(file_id)

    def _edit_modid_for(self, file_id: str) -> bool:
        entry = self._entry_by_id(file_id)
        if entry is None:
            return False
        new_modid: str | None
        if self.modid_editor is not None:
            new_modid = self.modid_editor(dict(entry))
        else:
            text, ok = QInputDialog.getText(
                self,
                "手动修正模组 ID",
                "新的模组 ID（会同步更新 manifest、阶段 2 内部路径和打包路径）：",
                QLineEdit.EchoMode.Normal,
                str(entry.get("mod_id") or ""),
            )
            new_modid = text if ok else None
        if new_modid is None:
            return False
        return self.set_entry_modid(file_id, new_modid)

    def _edit_active_modid(self) -> None:
        entry = self._active_or_fallback_entry()
        if entry is None:
            self.show_error("请先在翻译文件列表中选择一个条目。")
            return
        self._edit_modid_for(str(entry["file_id"]))

    def set_entry_modid(self, file_id: str, new_modid: str) -> bool:
        try:
            entry = set_entry_modid(
                self._translation_root(), file_id, new_modid
            )
        except (ManifestError, OSError, ValueError) as exc:
            self.show_error(f"修正模组 ID 失败：{exc}")
            self.append_log("[错误] " + str(exc))
            return False
        self._active_file_id = file_id
        self.append_log(
            f"[模组 ID] 已手动修正为 {entry['mod_id']}，并同步 manifest 与内部适配路径。"
        )
        self.reload_translation_directory(user_initiated=False)
        return True

    # ------------------------------------------------------------------
    # Archive preparation for auto scan
    # ------------------------------------------------------------------
    def _new_workspace(self) -> Path:
        self.download_root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="task-", dir=self.download_root))

    def _folder_archives(
        self,
        folder: Path,
        *,
        translation_dir: Path | None = None,
        pack_output: Path | None = None,
    ) -> list[Path]:
        archives: list[Path] = []
        excluded_roots: list[Path] = []
        for candidate in (translation_dir, pack_output):
            if candidate is not None:
                try:
                    excluded_roots.append(candidate.resolve())
                except OSError:
                    pass
        for current, dirs, files in os.walk(folder, topdown=True, followlinks=False):
            current_path = Path(current)
            kept_dirs = []
            for name in sorted(dirs):
                if name in _SKIP_DIR_NAMES:
                    continue
                candidate = current_path / name
                try:
                    resolved = candidate.resolve()
                except OSError:
                    resolved = candidate
                if any(
                    resolved == root or root in resolved.parents
                    for root in excluded_roots
                ):
                    continue
                if candidate.is_symlink():
                    continue
                kept_dirs.append(name)
            dirs[:] = kept_dirs
            for name in sorted(files):
                path = current_path / name
                if path.suffix.lower() in {".jar", ".zip"} and path.is_file():
                    try:
                        resolved = path.resolve()
                    except OSError:
                        resolved = path
                    if any(resolved == root or root in resolved.parents for root in excluded_roots):
                        continue
                    archives.append(path)
        return archives

    def _stage_zip(self, source: Path, workspace: Path, index: int) -> Path:
        stage_dir = workspace / "staged"
        stage_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(
            ch if ch.isalnum() or ch in "-_." else "_" for ch in source.stem
        )[:60]
        target = stage_dir / f"{index:03d}_{safe or 'archive'}.jar"
        shutil.copy2(source, target)
        return target

    def _prepare_archives(
        self,
        workspace: Path,
        translation_dir: Path,
        pack_output: Path,
    ) -> tuple[list[ArchiveRef], list[str]]:
        refs: list[ArchiveRef] = []
        errors: list[str] = []
        for item in self._input_items:
            path = Path(item.path)
            item.reason = ""
            if not item.supported:
                item.status = "失败"
                item.reason = "不支持的文件类型（仅支持 JAR、ZIP 和文件夹）"
                errors.append(f"{item.name}：{item.reason}")
                continue
            original_archives: list[Path] = []
            if item.kind == "文件夹":
                if not path.is_dir():
                    item.status = "失败"
                    item.reason = "文件夹不存在"
                    errors.append(f"{item.name}：{item.reason}")
                    continue
                original_archives = self._folder_archives(
                    path, translation_dir=translation_dir, pack_output=pack_output
                )
            elif path.is_file():
                original_archives = [path]
            else:
                item.status = "失败"
                item.reason = "文件不存在"
                errors.append(f"{item.name}：{item.reason}")
                continue
            item.archive_count = len(original_archives)
            if not original_archives:
                item.status = "失败"
                item.reason = "文件夹中没有找到 JAR 或 ZIP 文件"
                errors.append(f"{item.name}：{item.reason}")
                continue
            item.status = "扫描中"
            for original in original_archives:
                if original.suffix.lower() == ".zip":
                    try:
                        staged = self._stage_zip(original, workspace, len(refs) + 1)
                    except OSError as exc:
                        item.status = "失败"
                        item.reason = f"无法读取 ZIP：{exc}"
                        errors.append(f"{item.name}：{item.reason}")
                        continue
                    scan_path = staged
                else:
                    scan_path = original
                try:
                    scan_text = scan_path.resolve().as_posix()
                except OSError:
                    scan_text = scan_path.as_posix()
                refs.append(
                    ArchiveRef(
                        scan_path=scan_text,
                        original_path=str(original.resolve()),
                        item_id=item.item_id,
                        kind=original.suffix.lower().lstrip("."),
                    )
                )
        self._refresh_input_table()
        return refs, errors

    # ------------------------------------------------------------------
    # Busy state / starting tasks
    # ------------------------------------------------------------------
    def _set_busy(self, busy: bool) -> None:
        self.task_running = bool(busy)
        for button in (
            self.btn_run_all,
            self.btn_translate,
            self.btn_pack,
            self.btn_select_files,
            self.btn_select_folder,
            self.btn_clear_inputs,
            self.btn_open_output,
            self.btn_browse_translate_output,
            self.btn_open_translate_dir,
            self.btn_refresh_translations,
            self.btn_browse_pack_output,
            self.btn_select_all,
            self.btn_select_none,
            self.btn_invert_selection,
            self.btn_edit_display_name,
            self.btn_edit_modid,
        ):
            button.setEnabled(not busy)
        self.btn_cancel.setEnabled(bool(busy))
        self.drop_zone.setEnabled(not busy)
        self.translation_rows_container.setEnabled(not busy)
        self.pack_table.setEnabled(not busy)
        if hasattr(self, "input_table"):
            self.input_table.setEnabled(not busy)
        if busy:
            self.progress_bar.setRange(0, 0)
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
        if hasattr(self, "api_key_edit"):
            self._refresh_api_key_controls()
        if not busy:
            self._refresh_action_state()

    def _refresh_action_state(self) -> None:
        if self.task_running:
            return
        for button in (
            self.btn_run_all,
            self.btn_translate,
            self.btn_pack,
            self.btn_select_files,
            self.btn_select_folder,
            self.btn_clear_inputs,
            self.btn_open_output,
            self.btn_browse_translate_output,
            self.btn_open_translate_dir,
            self.btn_refresh_translations,
            self.btn_browse_pack_output,
            self.btn_select_all,
            self.btn_select_none,
            self.btn_invert_selection,
            self.btn_edit_display_name,
            self.btn_edit_modid,
        ):
            button.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        if self._connection_test_running:
            for button in (self.btn_run_all, self.btn_translate, self.btn_pack):
                button.setEnabled(False)
        if hasattr(self, "api_key_edit"):
            self._refresh_api_key_controls()

    def _launch_runner(
        self, stages: list[str], values: dict[str, Any], ctx: dict[str, Any]
    ) -> bool:
        try:
            specs = self._stage_specs(stages, values)
        except Exception as exc:
            ctx["errors"] = [f"无法构造命令：{exc}"]
            self._finalize_task(ctx, failed_stage=stages[0], error=str(exc))
            return False
        if not specs:
            self._finalize_task(ctx, error="没有可执行的阶段。")
            return False
        ctx["current_stages"] = list(stages)
        ctx["last_run"] = None
        runner = TaskRunner(specs, parent=self)
        runner.stage_started.connect(self._on_stage_started)
        runner.stage_output.connect(self._on_stage_output)
        runner.stage_warning.connect(self._on_stage_warning)
        runner.stage_completed.connect(self._on_stage_completed)
        runner.task_finished.connect(self._on_task_finished)
        self._runner = runner
        self._task_context = ctx
        runner.start()
        return True

    def cancel_task(self) -> bool:
        runner = self._runner
        if runner is None or not runner.isRunning():
            return False
        self.append_log("[取消] 已请求取消当前任务，正在终止子进程…")
        self.stage_label.setText("当前状态：正在取消…")
        self.btn_cancel.setEnabled(False)
        runner.cancel()
        return True

    def start_task(self, stages: Iterable[str]) -> bool:
        """Compatibility entry: pack-only goes to packing; others translate."""

        stages = list(stages)
        if stages == ["pack"]:
            return self.start_pack()
        return self.start_translation(one_click=("pack" in stages or len(stages) > 1))

    def _validate_translation_preflight(self, values: Mapping[str, Any]) -> str | None:
        if not self._input_items:
            return "请先拖入模组 JAR、ZIP 或文件夹。"
        if not any(item.supported for item in self._input_items):
            return "请至少添加一个可处理的 JAR、ZIP 或文件夹。"
        translation_dir = str(values.get("translate_output") or "").strip()
        if not translation_dir:
            return "请填写翻译结果目录。"
        if not is_valid_language(str(values.get("target_language") or "")):
            return "目标语言代码格式不正确，例如 zh_cn。"
        if str(values.get("backend") or "") not in ("mock", "deepseek"):
            return "翻译后端设置不受支持，请重新选择。"
        config = str(values.get("config_file") or "").strip()
        if config and not Path(config).is_file():
            return f"配置文件不存在：{config}。"
        return None

    def start_translation(self, one_click: bool = False) -> bool:
        if self.task_running or self._connection_test_running:
            return False
        self._ensure_backend_workspace_for_start()
        values = self.collect_form_values()
        error = self._validate_translation_preflight(values)
        if error:
            self.show_error(error)
            self.append_log("[校验未通过] " + error)
            return False
        if (
            values.get("backend") == "deepseek"
            and demo_marker_active(str(values.get("translate_output") or ""))
        ):
            values["force_translate"] = True
            self.append_log(
                "[演示隔离] 检测到演示模式结果；本次真实翻译将强制重新翻译，"
                "不复用占位内容或演示缓存。"
            )
        translation_dir = Path(values["translate_output"])
        if translation_dir.exists() and not translation_dir.is_dir():
            self.show_error("翻译结果目录必须是一个文件夹。")
            return False
        try:
            translation_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.show_error(f"无法创建翻译结果目录：{exc}")
            return False
        scan_output = Path(values["scan_output"] or self._default_scan_output_for(str(translation_dir)))
        try:
            scan_output.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.show_error(f"无法创建扫描输出目录：{exc}")
            return False
        self._sync_manifest_for_task(translation_dir)
        self.clear_error()
        self.last_result = None
        self.last_metrics = {}
        self.last_paths = {}
        self._last_pack_report = None
        workspace = self._new_workspace()
        self._archive_refs, prep_errors = self._prepare_archives(
            workspace, translation_dir, Path(values["pack_output"]) if values["pack_output"] else None
        )
        if not self._archive_refs:
            self._cleanup_workspace(workspace, failed=True, values=values)
            message = "请至少添加一个可处理的 JAR、ZIP 或文件夹。"
            if prep_errors:
                message += "\n" + "\n".join(prep_errors[:8])
            self.show_error(message)
            self.append_log("[校验未通过] " + message)
            self._refresh_input_table()
            return False
        scan_values = dict(values)
        scan_values["scan_input_paths"] = [ref.scan_path for ref in self._archive_refs]
        scan_values["scan_report"] = str(scan_output / "scan_report.json")
        scan_values["modid_download_dir"] = str(workspace)
        scan_values["modid_selection_file"] = ""
        self._source_map = {ref.scan_path: ref.original_path for ref in self._archive_refs}
        try:
            (translation_dir / ".mc-lang-packer").mkdir(parents=True, exist_ok=True)
            (translation_dir / ".mc-lang-packer" / "source_map.json").write_text(
                json.dumps(self._source_map, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        self._active_values = scan_values
        self._active_stages = ["scan", "translate"] + (["pack"] if one_click else [])
        self.stage_label.setText("当前状态：准备中…")
        self.metrics_label.setText("已处理：—")
        self.recognition_label.setText("模组 ID：尚未识别")
        self.append_log("")
        self.append_log(
            "===== 开始任务："
            + ("扫描 → 翻译 → 打包" if one_click else "扫描 → 翻译")
            + " ====="
        )
        for message in prep_errors:
            self.append_log("[导入] " + message)
        ctx: dict[str, Any] = {
            "mode": "one_click" if one_click else "translate",
            "values": scan_values,
            "accumulated_stages": [],
            "pids": [],
            "warnings": list(prep_errors),
            "workspace": workspace,
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "started_monotonic": time.monotonic(),
            "current_stages": [],
            "last_run": None,
            "selection_round": 0,
            "pack_adapter": None,
            "pack_identity": None,
            "pack_zip_path": None,
            "pack_report_path": None,
            "resource_pack_dir": None,
            "manifest_path": None,
            "entries": [],
            "cancelled": False,
        }
        self._task_context = ctx
        self._set_busy(True)
        return self._launch_runner(["scan"], scan_values, ctx)

    # ------------------------------------------------------------------
    # Stage runners / output handlers
    # ------------------------------------------------------------------
    def _stage_specs(
        self, stages: Iterable[str], values: Mapping[str, Any]
    ) -> list[StageSpec]:
        translation_dir = str(values.get("translate_output") or "").strip()
        pack_output = str(values.get("pack_output") or "").strip()
        scan_report = resolved_scan_report(values)
        specs: list[StageSpec] = []
        for stage in stages:
            stage_values: Mapping[str, Any] = values
            if stage == "translate" and str(values.get("backend") or "mock") == "mock":
                # Demo results use a dedicated cache file so placeholders can
                # never enter the real translation cache.
                stage_values = dict(values)
                stage_values["cache_file"] = str(demo_cache_file())
            argv = list(self.cli_builder(stage, stage_values))
            if stage == "scan":
                specs.append(
                    StageSpec(
                        stage="scan",
                        argv=argv,
                        output_dir=str(values.get("scan_output") or "").strip(),
                        report_path=scan_report,
                        dry_run=False,
                    )
                )
            elif stage == "translate":
                gui_key = self.api_key_edit.text().strip()
                env_overrides = (
                    {"DEEPSEEK_API_KEY": gui_key}
                    if gui_key
                    else {}
                )
                specs.append(
                    StageSpec(
                        stage="translate",
                        argv=argv,
                        output_dir=translation_dir,
                        report_path=str(
                            Path(translation_dir) / TRANSLATION_RESULTS_FILENAME
                        ),
                        dry_run=bool(values.get("translate_dry_run")),
                        env_overrides=env_overrides,
                    )
                )
            elif stage == "pack":
                identity = pack_identity(str(values.get("pack_name") or ""))
                zip_name = str(values.get("zip_filename") or identity["zip_filename"])
                specs.append(
                    StageSpec(
                        stage="pack",
                        argv=argv,
                        output_dir=pack_output,
                        report_path=str(Path(pack_output) / PACK_REPORT_FILENAME),
                        zip_path=str(Path(pack_output) / zip_name),
                        dry_run=bool(values.get("pack_dry_run")),
                    )
                )
        return specs

    def _on_stage_started(self, stage: str) -> None:
        labels = {"scan": "扫描中", "translate": "翻译中", "pack": "打包中"}
        self.stage_label.setText(f"当前状态：{labels.get(stage, '处理中')}…")
        self.metrics_label.setText("已处理：正在处理…")
        self.append_log(
            f"[阶段] { {'scan': '扫描', 'translate': '翻译', 'pack': '打包'}.get(stage, stage) }开始"
        )
        if stage in ("scan", "translate"):
            active_status = "扫描中" if stage == "scan" else "翻译中"
            for item in self._input_items:
                refs = [ref for ref in self._archive_refs if ref.item_id == item.item_id]
                if refs or (item.kind == "文件夹" and item.status not in ("失败",)):
                    if item.supported:
                        item.status = active_status
                        item.reason = ""
            self._refresh_input_table()

    def _on_stage_output(self, stage: str, stream: str, text: str) -> None:
        clean = redact_sensitive(text)
        if stage == "scan" and any(phrase in clean for phrase in _RECOGNITION_PHRASES):
            self.recognition_label.setText(clean)
        label = {"scan": "扫描", "translate": "翻译", "pack": "打包"}.get(stage, stage)
        if stream == "meta":
            self.append_log(clean)
        elif stream == "stderr":
            self.append_log(f"[{label}] [stderr] {clean}")
        else:
            self.append_log(f"[{label}] {clean}")

    def _on_stage_warning(self, text: str) -> None:
        self.append_log("[警告] " + redact_sensitive(text))

    def _on_stage_completed(self, stage: str, exit_code: int, info: object) -> None:
        info_dict = info if isinstance(info, dict) else {}
        label = {"scan": "扫描", "translate": "翻译", "pack": "打包"}.get(stage, stage)
        if info_dict.get("cancelled"):
            self.append_log(f"[取消] {label}已终止（退出码 {exit_code}）。")
            self.stage_label.setText(f"当前状态：已取消（{label}）")
            return
        if exit_code == 0:
            if info_dict.get("dry_run"):
                self.metrics_label.setText(f"{label}预览已完成（未写入文件）")
                self.append_log(f"[完成] {label}预览完成。")
            else:
                metrics = info_dict.get("metrics") or {}
                if metrics:
                    self.last_metrics = dict(metrics)
                    self.metrics_label.setText(self._format_metrics(stage, metrics))
                self.append_log(f"[完成] {label}完成。")
        elif exit_code == MODID_CONFIRMATION_EXIT and stage == "scan":
            self.stage_label.setText("当前状态：等待确认模组 ID…")
            self.append_log("[待确认] 发现多个候选模组 ID，等待用户选择。")
        else:
            self.append_log(f"[错误] {label}退出码 {exit_code}。")

    # ------------------------------------------------------------------
    # Task orchestration
    # ------------------------------------------------------------------
    def _stage_result(
        self, result: Mapping[str, Any], stage: str
    ) -> dict[str, Any]:
        for item in reversed(result.get("stages", [])):
            if isinstance(item, dict) and item.get("stage") == stage:
                return item
        return {}

    def _on_task_finished(self, result: object) -> None:
        result_dict = result if isinstance(result, dict) else {}
        runner = self._runner
        if runner is not None:
            runner.wait(5000)
            runner.deleteLater()
        self._runner = None
        ctx = self._task_context
        if ctx is None:
            return
        ctx["last_run"] = result_dict
        ctx["accumulated_stages"].extend(result_dict.get("stages", []))
        ctx["pids"].extend(result_dict.get("pids", []))
        ctx["warnings"].extend(result_dict.get("warnings", []))
        if result_dict.get("cancelled"):
            ctx["cancelled"] = True
            self._mark_active_rows_failed("已取消")
            self._finalize_task(ctx, cancelled=True)
            return
        current = list(ctx.get("current_stages") or [])
        if current == ["scan"]:
            self._handle_scan_finished(ctx, result_dict)
        elif current == ["translate"]:
            self._handle_translation_finished(ctx, result_dict)
        elif current == ["pack"]:
            self._handle_pack_finished(ctx, result_dict)
        else:
            self._finalize_task(ctx, failed_stage=current[0] if current else None, error=result_dict.get("error"))

    def _mark_active_rows_failed(self, reason: str) -> None:
        for item in self._input_items:
            if item.status in ("扫描中", "翻译中", "待扫描") and item.supported:
                item.status = "失败"
                item.reason = reason
        self._refresh_input_table()

    def _handle_scan_finished(self, ctx: dict[str, Any], result: dict[str, Any]) -> None:
        values = ctx["values"]
        stage_result = self._stage_result(result, "scan")
        exit_code = int(stage_result.get("exit_code") or 0)
        report_path = Path(resolved_scan_report(values))
        report = self._read_json(report_path)
        if report is None:
            error = self._failure_error_text(ctx, result, "scan")
            self._finalize_task(ctx, failed_stage="scan", error=error)
            return
        records = [item for item in report.get("jars", []) if isinstance(item, dict)]
        unresolved = [
            item
            for item in records
            if item.get("modid") is None and item.get("modid_candidates")
        ]
        if unresolved:
            if self._handle_scan_candidates(ctx):
                return
            self._mark_active_rows_failed("已取消模组 ID 确认")
            self._finalize_task(
                ctx, failed_stage="scan", error=UNABLE_TO_CONFIRM_MESSAGE
            )
            return
        confirmed = [
            item
            for item in records
            if isinstance(item.get("modid"), str) and item.get("modid")
        ]
        record_by_scan = {str(item.get("path")): item for item in records}
        for ref in self._archive_refs:
            record = record_by_scan.get(ref.scan_path) or record_by_scan.get(
                Path(ref.scan_path).as_posix()
            )
            item = next(i for i in self._input_items if i.item_id == ref.item_id)
            if record is None:
                item.status = "失败"
                item.reason = "扫描结果中没有该文件"
            elif record.get("status") == "ok" and record.get("modid"):
                item.status = "已识别"
                item.reason = ""
            else:
                item.status = "失败"
                item.reason = str(
                    record.get("error")
                    or (record.get("modid_resolution_warnings") or [{}])[-1].get("message")
                    or "无法识别模组 ID"
                )
        # Folder aggregate: resolved if any child resolved.
        for item in self._input_items:
            if item.kind == "文件夹":
                refs = [ref for ref in self._archive_refs if ref.item_id == item.item_id]
                if refs:
                    children = {
                        ref.scan_path: record_by_scan.get(ref.scan_path)
                        for ref in refs
                    }
                    if any(
                        rec and rec.get("status") == "ok" and rec.get("modid")
                        for rec in children.values()
                    ):
                        item.status = "已识别"
                        item.reason = ""
                    elif not any(
                        rec and rec.get("status") == "ok" and rec.get("modid")
                        for rec in children.values()
                    ):
                        item.status = "失败"
                        item.reason = "文件夹中的模组均未成功识别"
            elif item.kind == "不支持":
                item.status = "失败"
                item.reason = item.reason or "不支持的文件类型"
        self._refresh_input_table()
        if not confirmed:
            error = self._failure_error_text(ctx, result, "scan")
            self._finalize_task(ctx, failed_stage="scan", error=error)
            return
        if exit_code != 0:
            self.append_log("[警告] 部分项目扫描失败，将只翻译已确认模组 ID 的语言文件。")
        # Preflight translation now that scan_report exists.
        validation = validate_stage_plan(["translate"], values)
        if validation:
            self._finalize_task(ctx, failed_stage="translate", error=validation)
            return
        for item in self._input_items:
            if item.supported and item.status == "已识别":
                item.status = "翻译中"
        self._refresh_input_table()
        if not self._launch_runner(["translate"], values, ctx):
            return

    def _read_json(self, path: Path) -> dict[str, Any] | None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def _choose_candidate(
        self, candidates: list[dict[str, Any]], jar_path: str
    ) -> dict[str, Any] | None:
        selector = self.modid_selector
        if selector is not None:
            chosen = selector(candidates, jar_path)
            return dict(chosen) if isinstance(chosen, Mapping) else None
        dialog = ModidSelectionDialog(candidates, jar_path=jar_path, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.selected_candidate()

    def _handle_scan_candidates(self, ctx: dict[str, Any]) -> bool:
        values = ctx["values"]
        report = self._read_json(Path(resolved_scan_report(values)))
        if report is None:
            return False
        jars = [item for item in report.get("jars", []) if isinstance(item, dict)]
        unresolved = [
            item
            for item in jars
            if item.get("modid") is None and item.get("modid_candidates")
        ]
        if not unresolved:
            return False
        self.stage_label.setText("当前状态：等待确认模组 ID…")
        chosen_by_jar: dict[str, dict[str, Any]] = {}
        for jar in unresolved:
            candidates = [
                dict(item)
                for item in jar.get("modid_candidates", [])
                if isinstance(item, Mapping)
            ]
            chosen = self._choose_candidate(candidates, str(jar.get("path") or ""))
            if chosen is None:
                self.append_log("[提示] 用户取消了模组 ID 确认。")
                return False
            chosen_by_jar[str(jar.get("path") or "")] = chosen
        selections: list[dict[str, Any]] = []
        for jar in jars:
            jar_path = str(jar.get("path") or "")
            candidates = [
                dict(item)
                for item in jar.get("modid_candidates", [])
                if isinstance(item, Mapping)
            ]
            chosen = chosen_by_jar.get(jar_path)
            if chosen is None:
                chosen = next(
                    (item for item in candidates if item.get("selected")), None
                )
            if chosen is None and jar.get("modid"):
                chosen = {
                    "modid": jar.get("modid"),
                    "source": jar.get("modid_source"),
                    "confidence": jar.get("modid_confidence", 1.0),
                    "display_name": jar.get("modid") or "",
                    "selected": True,
                }
            selections.append(
                {
                    "jar": jar_path,
                    "chosen": chosen,
                    "candidates": candidates,
                    "modid_search_query": jar.get("modid_search_query"),
                    "modid_search_results": jar.get("modid_search_results", []),
                    "modid_download_path": jar.get("modid_download_path"),
                    "nested_jars": jar.get("nested_jars", []),
                    "modid_resolution_warnings": jar.get(
                        "modid_resolution_warnings", []
                    ),
                }
            )
        workspace: Path | None = ctx.get("workspace")
        if workspace is None:
            workspace = self._new_workspace()
            ctx["workspace"] = workspace
        selection_file = workspace / f"modid-selection-{ctx.get('selection_round', 0)}.json"
        selection_file.write_text(
            json.dumps(
                {"version": 1, "selections": selections},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        ctx["selection_round"] = int(ctx.get("selection_round", 0)) + 1
        updated_values = dict(values)
        updated_values["modid_selection_file"] = str(selection_file)
        ctx["values"] = updated_values
        self.append_log("[确认] 已记录所选模组 ID，正在重新生成扫描报告…")
        return self._launch_runner(["scan"], updated_values, ctx)

    def _handle_translation_finished(
        self, ctx: dict[str, Any], result: dict[str, Any]
    ) -> None:
        values = ctx["values"]
        stage_result = self._stage_result(result, "translate")
        exit_code = int(stage_result.get("exit_code") or 0)
        translation_failed = exit_code != 0
        dry_run = bool(values.get("translate_dry_run"))
        if dry_run:
            self.append_log("[预览] 翻译仅预览，不创建 manifest，也不继续打包。")
            self._mark_active_rows_failed("仅预览未生成翻译文件")
            self._finalize_task(
                ctx,
                success=exit_code == 0,
                failed_stage=None if exit_code == 0 else "translate",
                error=None if exit_code == 0 else self._failure_error_text(ctx, result, "translate"),
                extra={"dry_run": True},
            )
            return
        root = Path(values["translate_output"])
        scan_value = resolved_scan_report(values)
        results_value = str(root / TRANSLATION_RESULTS_FILENAME)
        manifest: dict[str, Any] | None = None
        try:
            manifest = export_translation_manifest(
                root,
                scan_report_path=scan_value,
                translation_results_path=results_value,
                target_language=values.get("target_language"),
                translation_failed=translation_failed,
                source_map=self._source_map,
            )
        except (ManifestError, OSError) as exc:
            self.append_log("[错误] 导出可读翻译文件/清单失败：" + str(exc))
            self._mark_active_rows_failed("可读文件导出失败")
            self._finalize_task(
                ctx,
                failed_stage="translate",
                error=f"可读翻译文件导出失败：{exc}",
            )
            return
        if manifest is not None:
            self._manifest = manifest
            self._loaded_root = str(root)
            ctx["manifest_path"] = manifest_file(root).as_posix()
            ctx["entries"] = [dict(item) for item in manifest.get("entries", [])]
            self._selected_file_ids.clear()
            self._refresh_translation_views()
            self._update_rows_from_manifest(manifest)
            counts = summarize_entries(manifest["entries"])
            self.append_log(
                f"[清单] 已导出可读翻译文件并更新 {MANIFEST_FILENAME}："
                f"成功 {counts['completed']}、失败 {counts['failed']}、未确认 {counts['mod_id_unconfirmed']}。"
            )
        else:
            self._mark_active_rows_failed("未生成翻译结果")
            if exit_code == 0:
                self._finalize_task(
                    ctx,
                    failed_stage="translate",
                    error="翻译未产生可导出的可读翻译文件（可能没有可翻译的语言文件）。",
                )
                return
        summary = {}
        results_payload = self._read_json(Path(results_value))
        if isinstance(results_payload, dict) and isinstance(results_payload.get("summary"), dict):
            summary = results_payload["summary"]
        failed_count = int(summary.get("failed") or 0)
        warning_text = None
        if failed_count > 0:
            warning_text = f"存在 {failed_count} 个失败项，建议检查 failed_translations.json"
        if manifest is not None:
            counts = summarize_entries(manifest["entries"])
            if counts["failed"]:
                extra_warning = (
                    f"已导出 {counts['failed']} 个失败条目（不可勾选打包），"
                    "请重新点击“开始翻译”成功后转为可打包。"
                )
                if warning_text:
                    warning_text += "；" + extra_warning
                else:
                    warning_text = extra_warning
            for entry in manifest["entries"]:
                if entry.get("status") == "failed":
                    self.append_log(
                        f"[警告] 翻译失败条目：{entry.get('display_name')}（{entry.get('mod_id')}）— {entry.get('error_message') or ''}"
                    )
        if warning_text:
            ctx["warnings"].append(warning_text)
            self.append_log("[警告] " + warning_text)
        if translation_failed:
            error = self._failure_error_text(ctx, result, "translate")
            if manifest is not None:
                error += "\n已保存可重新翻译的失败条目到翻译清单；请查看翻译列表并重新点击“开始翻译”。"
            self._finalize_task(ctx, failed_stage="translate", error=error)
            return
        completed_eligible = self._eligible_entries()
        if ctx.get("mode") == "one_click":
            if not completed_eligible:
                message = "翻译已完成，但没有可打包的完整翻译结果，请重新翻译失败项。"
                self.show_error(message)
                self._finalize_task(
                    ctx,
                    failed_stage="translate",
                    error=message,
                )
                return
            self._selected_file_ids = {
                entry["file_id"] for entry in completed_eligible
            }
            self._refresh_pack_table()
            self._start_pack_with_context(ctx, self.selected_file_ids())
            return
        self._finalize_task(
            ctx,
            success=True,
            extra={
                "manifest_path": ctx.get("manifest_path"),
                "entries": ctx.get("entries", []),
                "counts": summarize_entries(ctx.get("entries", [])),
            },
        )
        if completed_eligible:
            self.step3_section.set_expanded(True)

    def _update_rows_from_manifest(self, manifest: Mapping[str, Any]) -> None:
        entries = [item for item in manifest.get("entries", []) if isinstance(item, Mapping)]
        by_source = {
            Path(str(entry.get("source_mod_path"))).resolve().as_posix(): entry
            for entry in entries
            if entry.get("source_mod_path")
        }
        for item in self._input_items:
            refs = [ref for ref in self._archive_refs if ref.item_id == item.item_id]
            if not refs:
                if item.kind == "不支持" or not item.supported:
                    item.status = "失败"
                continue
            statuses = []
            reasons = []
            for ref in refs:
                entry = by_source.get(Path(ref.original_path).resolve().as_posix())
                if entry is None:
                    # fall back to modid match from scan report (for old reports)
                    statuses.append("failed")
                    reasons.append("未生成翻译结果")
                elif entry.get("status") == "completed":
                    statuses.append("completed")
                else:
                    statuses.append("failed")
                    reasons.append(str(entry.get("error_message") or entry.get("status")))
            if any(status == "completed" for status in statuses):
                item.status = "翻译完成"
                item.reason = ""
            elif statuses:
                item.status = "失败"
                item.reason = reasons[0] if reasons else "翻译失败"
        self._refresh_input_table()

    # ------------------------------------------------------------------
    # Packing
    # ------------------------------------------------------------------
    def _validate_pack_preflight(self, values: Mapping[str, Any]) -> str | None:
        translation_dir = str(values.get("translate_output") or "").strip()
        if (
            str(values.get("backend") or "mock") != "mock"
            and translation_dir
            and demo_marker_active(translation_dir)
        ):
            return DEMO_PACK_BLOCK_MESSAGE
        if not translation_dir or not Path(translation_dir).is_dir():
            return "翻译结果目录不存在，请先完成翻译或重新选择目录。"
        output = str(values.get("pack_output") or "").strip()
        if not output:
            return "请填写资源包输出目录。"
        version = str(values.get("mc_version") or "").strip()
        if not version:
            return "请填写 Minecraft 版本，例如 1.20.1。"
        if map_mc_version_to_pack_format(version) is None:
            return (
                f"无法识别 Minecraft 版本“{version}”对应的 pack_format。"
                "请填写受支持的版本，例如 1.20.1；本版本不提供手动 pack_format 覆盖。"
            )
        return None

    def start_pack(self) -> bool:
        if self.task_running or self._connection_test_running:
            return False
        guard_values = self.collect_form_values()
        if (
            str(guard_values.get("backend") or "mock") != "mock"
            and demo_marker_active(str(guard_values.get("translate_output") or ""))
        ):
            self.show_error(DEMO_PACK_BLOCK_MESSAGE)
            self.append_log("[校验未通过] " + DEMO_PACK_BLOCK_MESSAGE)
            return False
        self._sync_manifest_for_task()
        if not self._manifest:
            self.reload_translation_directory()
        selected = self.selected_file_ids()
        if not selected:
            self.show_error("请先勾选至少一个翻译文件。")
            self.append_log("[校验未通过] 请先勾选至少一个翻译文件。")
            return False
        return self._start_pack_with_context(None, selected)

    def _start_pack_with_context(
        self, parent_ctx: dict[str, Any] | None, selected_ids: list[str]
    ) -> bool:
        values_base = (
            dict(parent_ctx["values"])
            if parent_ctx is not None
            else self.collect_form_values()
        )
        values_base["translate_output"] = self.translate_output_edit.text().strip()
        values_base["pack_output"] = self.pack_output_edit.text().strip()
        values_base["pack_name"] = self.pack_name_edit.text()
        identity = pack_identity(values_base["pack_name"])
        values_base["pack_name"] = identity["display_name"]
        values_base["pack_description"] = identity["pack_description"]
        values_base["zip_filename"] = identity["zip_filename"]
        values_base["mc_version"] = self.mc_version_edit.text().strip()
        values_base["pack_dry_run"] = bool(self.pack_dry_run_check.isChecked())
        values_base["keep_resource_pack"] = bool(self.keep_resource_pack_check.isChecked())
        values_base["generate_pack_report"] = bool(self.generate_pack_report_check.isChecked())
        values_base["check_pack_keys"] = bool(self.check_pack_keys_check.isChecked())
        values_base["pack_conflict_policy"] = (
            self.pack_conflict_policy_combo.currentData() or "block"
        )
        error = self._validate_pack_preflight(values_base)
        if error:
            self.step3_section.set_expanded(True)
            if "Minecraft 版本" in error or "pack_format" in error:
                self.pack_advanced_toggle.setChecked(True)
            self.show_error(error)
            self.append_log("[校验未通过] " + error)
            return False
        root = Path(values_base["translate_output"])
        self._sync_manifest_for_task(root)
        entries = self._manifest_entries()
        if not entries:
            self.show_error("请先勾选至少一个翻译文件。")
            return False
        try:
            adapter = build_selection_adapter(
                root,
                entries,
                selected_ids,
                conflict_policy=values_base["pack_conflict_policy"],
                temp_parent=temp_dir(),
            )
        except PackSelectionError as exc:
            message = str(exc)
            if exc.code == "PACK_MODID_CONFLICT":
                message = (
                    CONFLICT_MESSAGE
                    + "\n可取消打包、只勾选其中一个条目，或在翻译高级设置中使用“手动修正模组 ID”。"
                )
                # Surface the pack area so the player can fix selection/conflicts.
                self.step3_section.set_expanded(True)
            self.show_error(message)
            self.append_log("[校验未通过] " + message)
            return False
        if len(adapter.languages) > 1:
            adapter.cleanup()
            message = (
                "当前所选翻译文件包含多个目标语言（"
                + "、".join(adapter.languages)
                + "）。请分批打包，或先在翻译高级设置中统一目标语言后重新翻译。"
            )
            self.show_error(message)
            self.append_log("[校验未通过] " + message)
            return False
        target_language = adapter.languages[0] if adapter.languages else values_base["target_language"]
        if target_language:
            self.pack_target_language_edit.blockSignals(True)
            self.pack_target_language_edit.setText(str(target_language))
            self.pack_target_language_edit.blockSignals(False)
        values = dict(values_base)
        values["pack_input_dir"] = str(adapter.adapter_dir)
        values["pack_target_language"] = target_language
        values["pack_target_language"] = target_language
        values["modid_selection_file"] = ""
        values["modid_download_dir"] = ""
        self.clear_error()
        if parent_ctx is not None:
            ctx = parent_ctx
            ctx["pack_adapter"] = adapter
            ctx["pack_identity"] = identity
            ctx["pack_zip_path"] = str(Path(values["pack_output"]) / identity["zip_filename"])
            ctx["pack_report_path"] = str(Path(values["pack_output"]) / PACK_REPORT_FILENAME)
            ctx["resource_pack_dir"] = str(Path(values["pack_output"]) / "resource_pack")
            ctx["values"] = values
            ctx["pack_selected_ids"] = list(adapter.selected_ids)
            ctx["pack_dropped_ids"] = list(adapter.dropped_ids)
            if adapter.conflicts:
                ctx["warnings"].append(
                    "存在重复模组 ID 冲突，已按高级设置策略只保留一个条目。"
                )
        else:
            ctx = {
                "mode": "pack",
                "values": values,
                "accumulated_stages": [],
                "pids": [],
                "warnings": (
                    ["存在重复模组 ID 冲突，已按高级设置策略只保留一个条目。"]
                    if adapter.conflicts
                    else []
                ),
                "workspace": None,
                "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "started_monotonic": time.monotonic(),
                "current_stages": [],
                "last_run": None,
                "selection_round": 0,
                "pack_adapter": adapter,
                "pack_identity": identity,
                "pack_zip_path": str(Path(values["pack_output"]) / identity["zip_filename"]),
                "pack_report_path": str(Path(values["pack_output"]) / PACK_REPORT_FILENAME),
                "resource_pack_dir": str(Path(values["pack_output"]) / "resource_pack"),
                "pack_selected_ids": list(adapter.selected_ids),
                "pack_dropped_ids": list(adapter.dropped_ids),
                "manifest_path": manifest_file(root).as_posix(),
                "entries": entries,
                "cancelled": False,
            }
            self._task_context = ctx
            self._active_values = values
            self._active_stages = ["pack"]
            self.last_result = None
            self.last_metrics = {}
            self.last_paths = {}
            self.append_log("")
            self.append_log(
                f"===== 开始打包：已选 {len(adapter.selected_ids)} 个翻译文件 ====="
            )
            self.metrics_label.setText("已处理：—")
            self.stage_label.setText("当前状态：准备打包…")
            self._set_busy(True)
        if adapter.conflicts:
            self.append_log(
                "[冲突] "
                + CONFLICT_MESSAGE
                + f" 已按策略保留：{', '.join(adapter.selected_ids)}"
            )
        self._refresh_pack_table()
        return self._launch_runner(["pack"], values, ctx)

    def _handle_pack_finished(self, ctx: dict[str, Any], result: dict[str, Any]) -> None:
        values = ctx["values"]
        stage_result = self._stage_result(result, "pack")
        exit_code = int(stage_result.get("exit_code") or 0)
        identity = ctx.get("pack_identity") or pack_identity(values.get("pack_name"))
        adapter: AdapterContext | None = ctx.get("pack_adapter")
        output = Path(values["pack_output"])
        zip_path = output / identity["zip_filename"]
        report_path = output / PACK_REPORT_FILENAME
        resource_pack_dir = output / "resource_pack"
        dry_run = bool(values.get("pack_dry_run"))
        extra: dict[str, Any] = {
            "pack_name": identity["display_name"],
            "zip_path": zip_path.as_posix() if not dry_run else None,
            "pack_report_path": report_path.as_posix(),
            "resource_pack_dir": resource_pack_dir.as_posix(),
            "selected_file_ids": list(ctx.get("pack_selected_ids") or []),
            "dropped_conflict_file_ids": list(ctx.get("pack_dropped_ids") or []),
            "dry_run": dry_run,
        }
        if dry_run:
            if adapter is not None:
                adapter.cleanup()
                ctx["pack_adapter"] = None
            self._finalize_task(
                ctx,
                success=exit_code == 0,
                failed_stage=None if exit_code == 0 else "pack",
                error=None if exit_code == 0 else self._failure_error_text(ctx, result, "pack"),
                extra=extra,
            )
            return
        core_report = self._read_json(report_path)
        if exit_code != 0 or core_report is None or not zip_path.is_file():
            error = self._failure_error_text(ctx, result, "pack")
            if adapter is not None:
                try:
                    failure_report = build_pack_failure_report(
                        adapter,
                        core_report,
                        pack_identity_info=identity,
                        error_message=error,
                        cancelled=False,
                        zip_path=zip_path,
                        resource_pack_dir=resource_pack_dir,
                    )
                    if values.get("generate_pack_report", True):
                        write_pack_report(output, failure_report)
                    self._last_pack_report = failure_report
                    extra["pack_report"] = failure_report
                except Exception:
                    pass
                adapter.cleanup()
                ctx["pack_adapter"] = None
            self._finalize_task(
                ctx,
                failed_stage="pack",
                error=error,
                extra=extra,
            )
            return
        try:
            report = build_pack_report(
                adapter,
                core_report,
                pack_identity_info=identity,
                enabled_checks=bool(values.get("check_pack_keys", True)),
                zip_path=zip_path,
                resource_pack_dir=resource_pack_dir,
            )
            report["resource_pack_retained"] = bool(
                values.get("keep_resource_pack", True)
            )
            report["pack_report_written"] = bool(
                values.get("generate_pack_report", True)
            )
            if values.get("generate_pack_report", True):
                write_pack_report(output, report)
            else:
                try:
                    report_path.unlink(missing_ok=True)
                    (output / "pack_summary.md").unlink(missing_ok=True)
                except OSError:
                    pass
            if not values.get("keep_resource_pack", True):
                shutil.rmtree(resource_pack_dir, ignore_errors=True)
            self._last_pack_report = report
            extra.update(
                {
                    "pack_report": report,
                    "pack_format": report.get("pack_format"),
                    "pack_sha256": report.get("zip_sha256"),
                    "all_source_files_preserved": report.get(
                        "all_source_files_preserved"
                    ),
                    "resource_pack_retained": report.get("resource_pack_retained"),
                    "pack_report_written": report.get("pack_report_written"),
                }
            )
            self.append_log(
                f"[清单] 打包报告已记录 {len(report.get('selected_entries', []))} 个适配条目、"
                f"临时适配路径与最终 ZIP 路径；原可读文件保留："
                f"{'是' if report.get('all_source_files_preserved') else '否'}。"
            )
        except Exception as exc:
            error = f"生成打包报告失败：{exc}"
            self._finalize_task(
                ctx, failed_stage="pack", error=error, extra=extra
            )
            return
        finally:
            if adapter is not None:
                adapter.cleanup()
                ctx["pack_adapter"] = None
        self._finalize_task(ctx, success=True, extra=extra)

    # ------------------------------------------------------------------
    # Finalization / errors / metrics
    # ------------------------------------------------------------------
    def _failure_error_text(
        self, ctx: Mapping[str, Any], result: Mapping[str, Any], failed_stage: str
    ) -> str:
        stage_result = self._stage_result(result, failed_stage)
        stderr_lines = [
            str(line).strip()
            for line in stage_result.get("stderr", [])
            if str(line).strip()
        ]
        stderr_text = "\n".join(stderr_lines[-12:])
        error = str(result.get("error") or "")
        combined = stderr_text + "\n" + error
        if "无法确认模组 ID" in combined:
            return UNABLE_TO_CONFIRM_MESSAGE
        if failed_stage == "translate":
            friendly = self._friendly_translate_error(ctx, combined)
            if friendly:
                return friendly
            if "API Key" in combined:
                return TRANSLATION_NO_KEY_MESSAGE
        if failed_stage == "pack":
            detail = stderr_text or error
            message = (
                "翻译已经完成，但打包没有成功。请检查 Minecraft 版本、输出目录、"
                "文件占用和写入权限，然后重新打包，不需要重新翻译。"
            )
            if detail:
                message += "\n\n详细信息：" + detail
            return message
        if stderr_text:
            return stderr_text
        return error or "请查看运行日志和报告。"

    def _friendly_translate_error(
        self, ctx: Mapping[str, Any], combined: str
    ) -> str | None:
        """Map API failure codes to messages with a concrete next step."""

        lower = combined.lower()
        if "api_key_missing" in lower or (
            "api key" in lower and "not set" in lower
        ):
            return TRANSLATION_NO_KEY_MESSAGE
        root = Path(str((ctx.get("values") or {}).get("translate_output") or ""))
        codes: set[str] = set()
        statuses: set[int] = set()
        for name, items_key in (
            ("failed_translations.json", "items"),
            ("translation_results.json", "results"),
        ):
            if not root:
                continue
            payload = self._read_json(root / name)
            if not isinstance(payload, dict):
                continue
            items = payload.get(items_key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                code = item.get("error_code")
                if code:
                    codes.add(str(code))
                status = item.get("http_status")
                if isinstance(status, int):
                    statuses.add(status)
                elif isinstance(status, str) and status.isdigit():
                    statuses.add(int(status))
        for match in re.finditer(r"http[_ ]?status\D{0,8}(40[0-9])", lower):
            statuses.add(int(match.group(1)))
        for match in re.finditer(r"(?<!\d)(401|402|403|429)(?!\d)", combined):
            statuses.add(int(match.group(1)))
        if "insufficient_balance" in codes or 402 in statuses:
            return MSG_402
        if "rate_limited" in codes or 429 in statuses:
            return MSG_429
        if "authentication_failed" in codes or 401 in statuses or 403 in statuses:
            if 403 in statuses or "forbidden" in lower:
                return MSG_403
            return MSG_401
        if codes & {"timeout", "connection_error", "network_error"} or any(
            token in lower
            for token in ("connection_error", "network_error", "timed out", "timeout")
        ):
            return MSG_NETWORK
        return None

    def _cleanup_workspace(
        self,
        workspace: Path | None,
        *,
        failed: bool,
        values: Mapping[str, Any],
        keep_retained: bool = False,
    ) -> None:
        if workspace is None or not workspace.exists():
            return
        keep = False
        if not failed and keep_retained:
            report_path = Path(resolved_scan_report(values))
            payload = self._read_json(report_path)
            if payload:
                for jar in payload.get("jars", []):
                    if not isinstance(jar, dict):
                        continue
                    path_text = jar.get("modid_download_path")
                    if not isinstance(path_text, str) or not path_text:
                        continue
                    try:
                        path = Path(path_text).resolve()
                        if path.is_file() and path.is_relative_to(workspace.resolve()):
                            keep = True
                            break
                    except (OSError, ValueError):
                        continue
        if not keep:
            shutil.rmtree(workspace, ignore_errors=True)
        if failed:
            self._null_download_paths(values)

    def _null_download_paths(self, values: Mapping[str, Any]) -> None:
        path = Path(resolved_scan_report(values))
        payload = self._read_json(path)
        if not payload:
            return
        changed = False
        for jar in payload.get("jars", []):
            if isinstance(jar, dict) and jar.get("modid_download_path") is not None:
                jar["modid_download_path"] = None
                changed = True
        if changed:
            try:
                path.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            except OSError:
                pass

    def _finalize_task(
        self,
        ctx: dict[str, Any],
        *,
        success: bool = False,
        cancelled: bool = False,
        failed_stage: str | None = None,
        error: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        values = ctx["values"]
        last = ctx.get("last_run") or {}
        stages = list(ctx["accumulated_stages"])
        combined: dict[str, Any] = dict(last)
        combined["success"] = bool(success)
        combined["cancelled"] = bool(cancelled)
        combined["failed_stage"] = failed_stage
        combined["error"] = error if not success else None
        combined["stages"] = stages
        combined["pids"] = list(ctx.get("pids", []))
        warnings: list[str] = []
        for warning in ctx.get("warnings", []):
            if warning not in warnings:
                warnings.append(str(warning))
        combined["warnings"] = warnings
        combined["started_at"] = ctx.get("started_at")
        combined["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        combined["elapsed_seconds"] = round(
            time.monotonic() - float(ctx.get("started_monotonic", time.monotonic())), 3
        )
        combined["manifest_path"] = (
            ctx.get("manifest_path")
            or (
                str(Path(values["translate_output"]) / MANIFEST_FILENAME)
                if values.get("translate_output")
                else None
            )
        )
        combined["translation_directory"] = values.get("translate_output")
        combined["entries"] = ctx.get("entries", [])
        combined["selected_file_ids"] = list(ctx.get("pack_selected_ids") or [])
        combined["pack_name"] = (
            (ctx.get("pack_identity") or {}).get("display_name")
            or values.get("pack_name")
        )
        combined["zip_path"] = ctx.get("pack_zip_path") or str(
            Path(values.get("pack_output") or "")
            / str(values.get("zip_filename") or "mc-lang-pack.zip")
        )
        combined["pack_report_path"] = ctx.get("pack_report_path") or str(
            Path(values.get("pack_output") or "") / PACK_REPORT_FILENAME
        )
        combined["resource_pack_dir"] = ctx.get("resource_pack_dir") or str(
            Path(values.get("pack_output") or "") / "resource_pack"
        )
        if extra:
            combined.update(dict(extra))
        adapter = ctx.get("pack_adapter")
        if adapter is not None:
            adapter.cleanup()
            ctx["pack_adapter"] = None
        keep_retained = bool(values.get("keep_modid_downloads"))
        workspace = ctx.get("workspace")
        self._cleanup_workspace(
            workspace,
            failed=(not success) or cancelled,
            values=values,
            keep_retained=keep_retained,
        )
        self._active_values = values
        self._active_stages = list(stages)
        self.last_result = combined
        self.last_paths = self._result_paths(values, combined)
        self.output_summary.setText(self._format_output_summary(values, combined))
        self._task_context = None
        self._set_busy(False)
        if success and not cancelled:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
        if cancelled:
            self.stage_label.setText("当前状态：已取消")
            message = "任务已取消，正在写入的文件可能不完整。"
            self.show_error(message)
            self.append_log("[已取消] " + message)
        elif success:
            self.stage_label.setText("当前状态：全部完成")
            self.append_log("[完成] 任务成功结束。")
            if warnings:
                self.show_error("任务完成，但有警告：\n" + "\n".join(warnings))
            else:
                self.clear_error()
        else:
            stage_name = {"scan": "扫描", "translate": "翻译", "pack": "打包"}.get(
                str(failed_stage or ""), "任务"
            )
            self.stage_label.setText(f"当前状态：失败（{stage_name}）")
            friendly = error or ""
            stage_result = self._stage_result(last, str(failed_stage or ""))
            stderr_lines = [
                str(line).strip()
                for line in stage_result.get("stderr", [])
                if str(line).strip()
            ]
            stderr_text = "\n".join(stderr_lines[-10:])
            if not friendly:
                friendly = stderr_text or "请查看运行日志和报告。"
            report_path = str(stage_result.get("report_path") or "")
            message = f"{stage_name}失败：{friendly}"
            if report_path and failed_stage == "pack":
                message += f"\n报告路径：{report_path}"
            self.show_error(message)
            self.append_log("[错误] 任务失败。")
            self.append_log("[错误] " + redact_sensitive(str(error or friendly)))
        self._refresh_pack_table()
        self._refresh_backend_warning()

    def _format_metrics(self, stage: str, metrics: Mapping[str, Any]) -> str:
        if stage == "scan":
            return (
                f"已处理文件数：{metrics.get('jars_total', '—')} · "
                f"成功：{metrics.get('jars_successful', '—')} · "
                f"失败：{metrics.get('failed', 0)} · 跳过：0"
            )
        if stage == "translate":
            return (
                f"已处理条目数：{metrics.get('total_items', '—')} · "
                f"成功：{metrics.get('translated', 0)} · "
                f"失败：{metrics.get('failed', 0)} · "
                f"跳过：{metrics.get('skipped', 0)} · "
                f"缓存命中：{metrics.get('cached', 0)}"
            )
        if stage == "pack":
            return (
                f"已处理键数：{metrics.get('successful_keys', 0) + metrics.get('failed_keys', 0) + metrics.get('skipped_keys', 0)} · "
                f"成功：{metrics.get('successful_keys', 0)} · "
                f"失败：{metrics.get('failed_keys', 0)} · "
                f"跳过：{metrics.get('skipped_keys', 0)} · "
                f"复核：{metrics.get('review_items', 0)}"
            )
        return "已处理：—"

    def _result_paths(
        self, values: Mapping[str, Any], result: Mapping[str, Any]
    ) -> dict[str, str]:
        translation_dir = str(values.get("translate_output") or "").strip()
        pack_output = str(values.get("pack_output") or "").strip()
        scan_output = str(values.get("scan_output") or "").strip()
        scan_report = resolved_scan_report(values)
        manifest_path = str(
            result.get("manifest_path")
            or (str(Path(translation_dir) / MANIFEST_FILENAME) if translation_dir else "")
        ).strip()
        translation_results = (
            str(Path(translation_dir) / TRANSLATION_RESULTS_FILENAME)
            if translation_dir
            else ""
        )
        identity = pack_identity(str(values.get("pack_name") or ""))
        zip_name = str(values.get("zip_filename") or identity["zip_filename"])
        zip_path = str(
            result.get("zip_path") or (str(Path(pack_output) / zip_name) if pack_output else "")
        ).strip()
        pack_report = str(
            result.get("pack_report_path")
            or (str(Path(pack_output) / PACK_REPORT_FILENAME) if pack_output else "")
        ).strip()
        resource_pack = str(
            result.get("resource_pack_dir")
            or (str(Path(pack_output) / "resource_pack") if pack_output else "")
        ).strip()
        if zip_path and Path(zip_path).is_file():
            preferred = pack_output
        elif manifest_path and Path(manifest_path).is_file():
            preferred = translation_dir
        else:
            preferred = pack_output or translation_dir
        return {
            "scan_output": scan_output,
            "translate_output": translation_dir,
            "pack_output": pack_output,
            "output_dir": preferred,
            "scan_report": scan_report,
            "translation_results": translation_results,
            "manifest_path": manifest_path,
            "pack_report": pack_report,
            "zip_path": zip_path,
            "resource_pack_dir": resource_pack,
            "translation_directory": translation_dir,
        }

    def _format_output_summary(
        self, values: Mapping[str, Any], result: Mapping[str, Any]
    ) -> str:
        paths = self._result_paths(values, result)
        zip_exists = bool(paths["zip_path"] and Path(paths["zip_path"]).is_file())
        manifest_exists = bool(
            paths["manifest_path"] and Path(paths["manifest_path"]).is_file()
        )
        pack_report_exists = bool(
            paths["pack_report"] and Path(paths["pack_report"]).is_file()
        )
        translation_exists = bool(
            paths["translation_results"]
            and Path(paths["translation_results"]).is_file()
        )
        lines = [
            "资源包 ZIP："
            + (paths["zip_path"] or "（未设置）")
            + ("  [已生成]" if zip_exists else "  [未生成]"),
            f"资源包输出：{paths['pack_output'] or '（未设置）'}",
            f"翻译结果：{paths['translate_output'] or '（未设置）'}",
            "翻译清单："
            + (paths["manifest_path"] or "（未设置）")
            + ("  [存在]" if manifest_exists else "  [未生成]"),
            "扫描输出："
            + (paths["scan_output"] or "（未设置）")
            + "  ·  "
            + (paths["scan_report"] or "（未设置）")
            + ("  [存在]" if paths["scan_report"] and Path(paths["scan_report"]).is_file() else "  [未生成]"),
            "翻译报告："
            + (paths["translation_results"] or "（未设置）")
            + ("  [存在]" if translation_exists else "  [未生成]"),
            "打包报告："
            + (paths["pack_report"] or "（未设置）")
            + ("  [存在]" if pack_report_exists else "  [未生成]"),
        ]
        if paths["resource_pack_dir"]:
            lines.append(
                "解压目录："
                + paths["resource_pack_dir"]
                + ("  [存在]" if Path(paths["resource_pack_dir"]).is_dir() else "  [未保留]")
            )
        return "\n".join(lines)

    def output_directory_to_open(self) -> str | None:
        for path_text in (
            self.last_paths.get("pack_output"),
            self.last_paths.get("translate_output"),
            self.pack_output_edit.text().strip(),
            self.translate_output_edit.text().strip(),
        ):
            if path_text and Path(path_text).is_dir():
                return path_text
        return None

    def open_output_directory(self) -> bool:
        directory = self.output_directory_to_open()
        if not directory:
            self.show_error("尚无可打开的输出目录；请先执行任务或检查输出目录设置。")
            return False
        self.append_log(f"[打开] 输出目录：{directory}")
        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(directory)))

    def open_translation_directory(self) -> bool:
        text = self.translate_output_edit.text().strip()
        if not text or not Path(text).is_dir():
            self.show_error("翻译结果目录尚不存在。")
            return False
        self.append_log(f"[打开] 翻译结果目录：{text}")
        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(text)))

    # ------------------------------------------------------------------
    # Log / error helpers
    # ------------------------------------------------------------------
    def append_log(self, text: str) -> None:
        clean = redact_sensitive(str(text))
        self.log_edit.appendPlainText(clean)
        self._append_log_file(clean)
        scrollbar = self.log_edit.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def clear_log(self) -> None:
        self.log_edit.clear()

    def copy_log(self) -> str:
        text = self.log_edit.toPlainText()
        QApplication.clipboard().setText(text)
        return text

    def save_log_to(self, path: str | os.PathLike[str]) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.log_edit.toPlainText(), encoding="utf-8")
        return target

    def save_log(self) -> str | None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            "保存运行日志",
            "mc-lang-packer-gui.log",
            "日志文件 (*.log);;文本文件 (*.txt);;所有文件 (*)",
        )
        if not path:
            return None
        saved = self.save_log_to(path)
        self.append_log(f"[保存] 运行日志已保存：{saved}")
        return str(saved)

    def show_error(self, message: str) -> None:
        clean = redact_sensitive(str(message or "").strip())
        self._last_error = clean
        self.error_box.setPlainText(clean)

    def clear_error(self) -> None:
        self._last_error = ""
        self.error_box.clear()

    def error_text(self) -> str:
        return self.error_box.toPlainText()

    def closeEvent(self, event: QCloseEvent) -> None:
        test_thread = self._connection_test_thread
        if test_thread is not None and test_thread.isRunning():
            self._closing = True
            # HTTP cannot be cancelled safely; wait briefly for the worker to
            # finish so QThread is not destroyed while running.
            test_thread.wait(3000)
        self._connection_test_thread = None
        runner = self._runner
        if runner is not None and runner.isRunning():
            self._closing = True
            runner.cancel()
            if not runner.wait(5000):
                runner.wait(1000)
        ctx = self._task_context
        if ctx is not None:
            adapter = ctx.get("pack_adapter")
            if adapter is not None:
                adapter.cleanup()
            workspace = ctx.get("workspace")
            if workspace is not None:
                self._cleanup_workspace(
                    workspace, failed=True, values=ctx["values"]
                )
            self._task_context = None
        self._runner = None
        super().closeEvent(event)
