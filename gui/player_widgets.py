"""Player-facing widgets: collapsible cards, drop zone, translation rows/dialogs."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from PySide6.QtCore import QEvent, QMimeData, QSize, Qt, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QFont,
    QPainter,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .input_validation import format_size
from .translation_manifest import STATUS_LABELS


def format_timestamp(value: Any) -> str:
    if not value:
        return "—"
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text)
        return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return text


class CollapsibleSection(QFrame):
    """Card whose header toggles an expanded body (default open/closed)."""

    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        *,
        expanded: bool = True,
        parent: QWidget | None = None,
        object_name: str | None = None,
        flat: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("card")
        if flat:
            self.setObjectName("flatSection")
            self.setStyleSheet(
                "QFrame#flatSection { background: transparent; border: none; }"
            )
        self.card_title = title
        self._expanded = bool(expanded)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 6, 10, 10) if flat else outer.setContentsMargins(14, 8, 14, 12)
        outer.setSpacing(6)
        self.title_button = QPushButton(title)
        self.title_button.setObjectName("sectionToggle")
        self.title_button.setProperty("sectionTitle", True)
        self.title_button.setCheckable(True)
        self.title_button.setChecked(self._expanded)
        self.title_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.title_button.setStyleSheet(
            "QPushButton { text-align: left; border: none; background: transparent; "
            "padding: 4px 2px; font-size: "
            + ("10.5pt" if flat else "12pt")
            + "; font-weight: 700; color: #214A41; }"
            "QPushButton:hover { color: #2F7D6B; }"
        )
        outer.addWidget(self.title_button)
        self.body = QWidget()
        self.body.setObjectName("sectionBody")
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(7)
        outer.addWidget(self.body)
        self.title_button.toggled.connect(self._on_toggled)
        self.body.setVisible(self._expanded)

    def _on_toggled(self, checked: bool) -> None:
        self._expanded = bool(checked)
        self.body.setVisible(self._expanded)
        self.toggled.emit(self._expanded)

    @property
    def expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        self.title_button.setChecked(bool(expanded))

    def set_title(self, title: str) -> None:
        self.card_title = title
        self.title_button.setText(title)

    def add_widget(self, widget: QWidget, stretch: int = 0) -> None:
        self.body_layout.addWidget(widget, stretch)

    def add_layout(self, layout: Any) -> None:
        self.body_layout.addLayout(layout)


class DropZone(QFrame):
    """Big visible drop target for mixed JAR/ZIP/folder content."""

    paths_dropped = Signal(list)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("dropZone")
        self.setAcceptDrops(True)
        self.setMinimumHeight(88)
        self.drag_active = False
        self.setProperty("dragActive", False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(3)
        layout.addStretch(1)
        self.title_label = QLabel("将模组 JAR、ZIP、文件夹或混合内容拖到这里")
        self.title_label.setObjectName("dropZoneTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.title_label)
        self.hint_label = QLabel(
            "支持一次拖入多个项目、嵌套文件夹与混合内容；非 JAR/ZIP 文件会保留并标记为不支持。"
        )
        self.hint_label.setObjectName("dropZoneHint")
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)
        layout.addStretch(1)

    def _set_active(self, active: bool) -> None:
        if self.drag_active == active and self.property("dragActive") == active:
            return
        self.drag_active = active
        self.setProperty("dragActive", active)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()

    @staticmethod
    def _local_paths(mime: QMimeData) -> list[str]:
        if not mime.hasUrls():
            return []
        paths: list[str] = []
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            local = url.toLocalFile()
            if local:
                paths.append(local)
        return paths

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self.isEnabled() and self._local_paths(event.mimeData()):
            self._set_active(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: Any) -> None:
        if self.isEnabled() and self._local_paths(event.mimeData()):
            self._set_active(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._set_active(False)
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self._set_active(False)
        paths = self._local_paths(event.mimeData())
        if not self.isEnabled() or not paths:
            event.ignore()
            return
        event.acceptProposedAction()
        self.paths_dropped.emit(paths)


class ElidedLabel(QLabel):
    """A single-line label that paints an ellipsis instead of forcing width.

    ``text()`` still returns the complete value for tests/information windows;
    only the painted representation is elided.  The label's minimum width is
    zero so long Chinese/English/file/modId strings can never push the action
    area out of a row.
    """

    def __init__(
        self,
        text: str = "",
        *,
        color: str | None = None,
        point_size: float | None = None,
        bold: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._full_text = ""
        self._text_color = QColor(color) if color else None
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        self.setWordWrap(False)
        self.setTextFormat(Qt.TextFormat.PlainText)
        if point_size is not None:
            font = QFont(self.font())
            font.setPointSizeF(float(point_size))
            font.setBold(bool(bold))
            self.setFont(font)
        elif bold:
            font = QFont(self.font())
            font.setBold(True)
            self.setFont(font)
        self.setText(text)

    def setText(self, text: Any) -> None:  # noqa: N802 - Qt API
        self._full_text = "" if text is None else str(text)
        self.setToolTip(self._full_text or None)
        self.updateGeometry()
        self.update()

    def text(self) -> str:
        return self._full_text

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        metrics = self.fontMetrics()
        width = min(420, metrics.horizontalAdvance(self._full_text) + 2)
        height = metrics.height() + 2
        return QSize(max(1, width), height)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(0, self.sizeHint().height())

    def paintEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setFont(self.font())
        color = self._text_color or self.palette().color(self.foregroundRole())
        painter.setPen(color)
        available = max(0, self.width() - 2)
        shown = self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, available
        )
        painter.drawText(
            self.rect(),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            shown,
        )
        painter.end()


class _RowActionButton(QPushButton):
    """Row action with a deterministic sizeHint independent of parent layout.

    QStyleSheetStyle can inflate QPushButton.sizeHint() based on the current
    container constraints; that made the two-state threshold unpredictable.
    Computing from the actual font metrics, icon and padding keeps both the
    threshold and the painted button width consistent at any DPI/font scale.
    """

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        metrics = self.fontMetrics()
        icon_width = 0
        if not self.icon().isNull():
            icon_width = self.iconSize().width() + 4
        width = metrics.horizontalAdvance(self.text()) + icon_width + 10
        height = max(22, metrics.height() + 6)
        return QSize(max(1, width), height)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return self.sizeHint()


class _RowToolButton(QToolButton):
    """The 更多 button: text width plus compact padding, no menu arrow width."""

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        metrics = self.fontMetrics()
        icon_width = 0
        if not self.icon().isNull():
            icon_width = self.iconSize().width() + 4
        return QSize(
            max(1, metrics.horizontalAdvance(self.text()) + icon_width + 10),
            max(22, metrics.height() + 6),
        )

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return self.sizeHint()


class TranslationRow(QFrame):
    """PCL-style responsive translation row with a two-state action area.

    Wide rows expose ``信息 | 打开所在文件夹 | 打开文件 | 删除`` on hover.
    Narrow rows expose ``信息 | 更多`` where 更多 is a QMenu holding all three
    secondary actions in their original order.  The threshold is computed from
    the row's actual width, button sizeHints, spacing and right layout margin;
    it is recalculated on every resize/show/DPI-font change.
    """

    activated = Signal(str)
    info_requested = Signal(str)
    open_folder_requested = Signal(str)
    open_file_requested = Signal(str)
    delete_requested = Signal(str)

    # Threshold-only readable content minimum (icon/spacing/margins added at
    # runtime).  The actual label widget is allowed to compress further; the
    # threshold describes how much info width is needed before all secondary
    # buttons should be shown instead of the 更多 menu.
    LEFT_INFO_CONTENT_MIN_WIDTH = 195

    def __init__(self, entry: Mapping[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.entry = dict(entry)
        self.file_id = str(entry.get("file_id") or "")
        self._hovered = False
        self.compact_actions = False
        self.actions_mode = "wide"
        self.setObjectName("translationRow")
        self.setProperty("activeRow", False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(
            "QFrame#translationRow { background: #FFFFFF; border: 1px solid #E2EBE8; "
            "border-radius: 9px; }"
            "QFrame#translationRow:hover { background: #F6FAF9; border-color: #B8D2CB; }"
            "QFrame#translationRow[activeRow=\"true\"] { background: #EEF7F4; border-color: #7FB6A8; }"
        )
        self.setMinimumHeight(94)
        self._outer = QHBoxLayout(self)
        self._outer.setContentsMargins(9, 6, 9, 6)
        self._outer.setSpacing(8)

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(32, 32)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon = QApplication.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
        self.icon_label.setPixmap(icon.pixmap(26, 26))
        self.icon_label.setToolTip("统一占位图标（不伪造模组图标）")
        self._outer.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignTop)

        self.content_widget = QWidget()
        self.content_widget.setObjectName("translationRowContent")
        self.content_widget.setMinimumWidth(56)
        self.content_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        content = QVBoxLayout(self.content_widget)
        content.setSpacing(2)
        content.setContentsMargins(0, 0, 0, 0)

        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        self.display_name_label = ElidedLabel(
            str(entry.get("display_name") or "未命名模组"),
            color="#1F3B35",
            point_size=11.0,
            bold=True,
        )
        tags = entry.get("tags") or []
        tag_text = (
            "标签：" + " / ".join(str(item) for item in tags)
            if tags
            else "标签：未分类"
        )
        self.tags_label = QLabel(tag_text)
        self.tags_label.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred
        )
        self.tags_label.setMaximumWidth(112)
        self.tags_label.setToolTip(tag_text)
        self.tags_label.setStyleSheet(
            "background: #EDF5F2; color: #42695F; border-radius: 6px; "
            "padding: 1px 6px; font-size: 8pt;"
        )
        title_row.addWidget(self.display_name_label, 1)
        title_row.addWidget(self.tags_label, 0)
        content.addLayout(title_row)

        subtitle = QHBoxLayout()
        subtitle.setSpacing(6)
        english_text = str(entry.get("english_name") or "")
        english_source = str(entry.get("english_name_source") or "")
        if english_text and english_source == "filename_candidate":
            english_text += "（文件名候选）"
        elif english_text and english_source == "modid_fallback":
            english_text += "（来自模组 ID）"
        self.english_name_label = ElidedLabel(
            english_text, color="#526964", point_size=9.0
        )
        self.version_label = ElidedLabel(
            f"v{entry.get('version')}" if entry.get("version") else "",
            color="#526964",
            point_size=9.0,
        )
        self.version_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
        )
        self.version_label.setMaximumWidth(140)
        subtitle.addWidget(self.english_name_label, 1)
        subtitle.addWidget(self.version_label, 0)
        content.addLayout(subtitle)

        detail_row = QHBoxLayout()
        detail_row.setSpacing(8)
        self.file_label = ElidedLabel(
            f"文件：{entry.get('readable_file') or '—'}",
            color="#2E4D46",
            point_size=8.5,
        )
        self.meta_secondary_label = ElidedLabel(
            f"大小：{format_size(int(entry.get('file_size') or 0))} · "
            f"修改：{format_timestamp(entry.get('updated_at'))}",
            color="#60756F",
            point_size=8.5,
        )
        detail_row.addWidget(self.file_label, 3)
        detail_row.addWidget(self.meta_secondary_label, 2)
        content.addLayout(detail_row)

        self.meta_primary_label = ElidedLabel(
            f"模组 ID：{entry.get('mod_id') or '未确认'} · "
            f"语言：{entry.get('language') or '—'} · "
            f"键数：{entry.get('key_count', 0)} · "
            f"状态：{STATUS_LABELS.get(str(entry.get('status')), str(entry.get('status')))}",
            color="#60756F",
            point_size=8.5,
        )
        content.addWidget(self.meta_primary_label)
        # Kept as a list for callers/tests that read all metadata text.
        self.meta_labels: list[QLabel] = [
            self.meta_primary_label,
            self.meta_secondary_label,
        ]
        self._outer.addWidget(self.content_widget, 1)

        self.actions = QWidget()
        self.actions.setObjectName("translationRowActions")
        self.actions.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred
        )
        self.actions_layout = QHBoxLayout(self.actions)
        self.actions_layout.setContentsMargins(0, 0, 0, 0)
        self.actions_layout.setSpacing(4)
        self.info_button = self._action_button("信息", self.info_requested)
        self.open_folder_button = self._action_button(
            "打开所在文件夹", self.open_folder_requested
        )
        self.open_file_button = self._action_button(
            "打开文件", self.open_file_requested
        )
        self.delete_button = self._action_button(
            "删除", self.delete_requested, danger=True
        )
        self.secondary_buttons = [
            self.open_folder_button,
            self.open_file_button,
            self.delete_button,
        ]
        self.more_button = _RowToolButton()
        self.more_button.setObjectName("rowActionButton")
        self.more_button.setText("更多")
        self.more_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more_button.setStyleSheet(
            "QToolButton { padding: 2px 4px; min-height: 16px; font-size: 8.5pt; "
            "border-radius: 6px; border: 1px solid #C6D9D3; background: #FFFFFF; }"
            "QToolButton:hover { background: #EAF5F1; }"
            "QToolButton::menu-indicator { image: none; width: 0px; }"
        )
        self.more_menu = QMenu(self)
        self.open_folder_action = self.more_menu.addAction(
            self.open_folder_button.icon(), self.open_folder_button.text()
        )
        self.open_file_action = self.more_menu.addAction(
            self.open_file_button.icon(), self.open_file_button.text()
        )
        self.delete_action = self.more_menu.addAction(
            self.delete_button.icon(), self.delete_button.text()
        )
        self.more_actions: list[QAction] = [
            self.open_folder_action,
            self.open_file_action,
            self.delete_action,
        ]
        for action, button in zip(self.more_actions, self.secondary_buttons):
            action.triggered.connect(
                lambda _checked=False, btn=button: btn.click()
            )
            button.installEventFilter(self)
        self.more_button.setMenu(self.more_menu)
        self.more_menu.aboutToShow.connect(self._sync_more_actions)
        self.more_menu.aboutToHide.connect(self._on_more_menu_hidden)
        self.actions_layout.addWidget(self.info_button)
        self.actions_layout.addWidget(self.open_folder_button)
        self.actions_layout.addWidget(self.open_file_button)
        self.actions_layout.addWidget(self.delete_button)
        self.actions_layout.addWidget(self.more_button)
        self._outer.addWidget(self.actions, 0, Qt.AlignmentFlag.AlignTop)
        self._sync_more_actions()
        self._update_actions_layout()

    def _action_button(
        self, text: str, signal: Signal, *, danger: bool = False
    ) -> QPushButton:
        button = _RowActionButton(text)
        button.setObjectName("rowActionButton")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setStyleSheet(
            "QPushButton { padding: 2px 4px; min-height: 16px; font-size: 8.5pt; "
            "border-radius: 6px; border: 1px solid #C6D9D3; background: #FFFFFF; }"
            "QPushButton:hover { background: #EAF5F1; }"
            + ("QPushButton { color: #A33A2E; border-color: #E4B9B3; }" if danger else "")
        )
        button.clicked.connect(lambda _checked=False, fid=self.file_id: signal.emit(fid))
        return button

    # -- responsive action area ------------------------------------------------
    def _left_info_min_width(self) -> int:
        margins = self._outer.contentsMargins()
        return (
            margins.left()
            + self.icon_label.width()
            + self._outer.spacing()
            + self.LEFT_INFO_CONTENT_MIN_WIDTH
        )

    def _secondary_required_width(self) -> int:
        spacing = self.actions_layout.spacing()
        margins = self.actions_layout.contentsMargins()
        outer = self._outer.contentsMargins()
        return (
            sum(button.sizeHint().width() for button in self.secondary_buttons)
            + spacing * max(0, len(self.secondary_buttons) - 1)
            + margins.left()
            + margins.right()
            + outer.right()
        )

    def needs_more_menu_for_width(self, width: int) -> bool:
        """The exact two-state threshold required by the player layout spec."""

        return int(width) - self._left_info_min_width() < self._secondary_required_width()

    def _needs_more_menu(self) -> bool:
        width = self.width()
        if width <= 0:
            width = self.sizeHint().width()
        return self.needs_more_menu_for_width(width)

    def _visible_action_width(self) -> int:
        spacing = self.actions_layout.spacing()
        buttons = [self.info_button]
        if self._hovered:
            if self.compact_actions:
                buttons.append(self.more_button)
            else:
                buttons.extend(self.secondary_buttons)
        return sum(button.sizeHint().width() for button in buttons) + spacing * max(
            0, len(buttons) - 1
        )

    def _sync_more_actions(self) -> None:
        for action, button in zip(self.more_actions, self.secondary_buttons):
            action.setText(button.text())
            action.setIcon(button.icon())
            action.setEnabled(button.isEnabled())
            action.setShortcut(button.shortcut())
            action.setToolTip(button.toolTip())

    def _update_action_visibility(self) -> None:
        show_secondary = self._hovered and not self.compact_actions
        for button in self.secondary_buttons:
            button.setVisible(show_secondary)
        self.more_button.setVisible(self._hovered and self.compact_actions)
        self.info_button.setVisible(True)
        self.actions.setFixedWidth(max(1, self._visible_action_width()))

    def _update_actions_layout(self) -> None:
        self.compact_actions = self._needs_more_menu()
        self.actions_mode = "compact" if self.compact_actions else "wide"
        self._sync_more_actions()
        self._update_action_visibility()

    def refresh_actions_layout(self) -> None:
        self._update_actions_layout()

    def _on_more_menu_hidden(self) -> None:
        if not self._hovered:
            self._update_action_visibility()

    def event(self, event: Any) -> bool:
        if hasattr(self, "more_button") and (
            event.type()
            in (
                QEvent.Type.FontChange,
                QEvent.Type.StyleChange,
            )
            or event.type() == getattr(QEvent.Type, "DPIChange", None)
        ):
            handled = super().event(event)
            self._update_actions_layout()
            return handled
        return super().event(event)

    def eventFilter(self, watched: Any, event: Any) -> bool:
        if event.type() == QEvent.Type.EnabledChange and watched in self.secondary_buttons:
            self._sync_more_actions()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self._update_actions_layout()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._update_actions_layout()

    def enterEvent(self, event: QEvent) -> None:
        self._hovered = True
        self._sync_more_actions()
        self._update_action_visibility()

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        if not self.more_menu.isVisible():
            self._update_action_visibility()

    def mousePressEvent(self, event: Any) -> None:
        self.activated.emit(self.file_id)
        super().mousePressEvent(event)


class EntryInfoDialog(QDialog):
    """Full provenance/status details and explicit filename-hint actions."""

    edit_display_requested = Signal(str)
    edit_modid_requested = Signal(str)
    archive_display_requested = Signal(str)
    confirm_filename_requested = Signal(str)
    use_filename_requested = Signal(str)
    archive_filename_requested = Signal(str)
    keep_old_filename_requested = Signal(str)
    mark_archived_deleted_requested = Signal(str)

    def __init__(
        self,
        details: Mapping[str, Any],
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.details = dict(details)
        self.file_id = str(details.get("file_id") or "")
        self.setWindowTitle("翻译文件信息")
        self.setModal(True)
        self.resize(840, 680)
        layout = QVBoxLayout(self)
        heading = QLabel(str(details.get("display_name") or "翻译文件"))
        heading.setStyleSheet("font-size: 14pt; font-weight: 700;")
        layout.addWidget(heading)
        browser = QPlainTextEdit()
        self.browser = browser
        browser.setReadOnly(True)
        browser.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        browser.setFont(QApplication.font())
        def source_line(label: str, field: str) -> str:
            value = details.get(field)
            if not value:
                return f"{label}：—"
            suffix = "" if details.get(f"{field}_available", True) else "（原始路径不可用）"
            return f"{label}：{value}{suffix}"

        raw_source = details.get("display_name_source_raw")
        source_raw_note = f"（原始来源：{raw_source}）" if raw_source else ""
        candidate = details.get("filename_name_candidate")
        raw_name = details.get("filename_name_raw")
        confirmed = bool(details.get("filename_name_confirmed"))
        warning = details.get("filename_warning") or ""
        needs_confirm = details.get("filename_needs_confirmation")
        if needs_confirm is None:
            needs_confirm = (
                "是"
                if details.get("display_name_source") == "filename_hint"
                and candidate
                and (not confirmed or details.get("display_name") != candidate)
                else "否"
            )
        archived_status = details.get("archived_readable_file_status")
        archived_status_text = {
            "completed": "仍存在 / completed",
            "deleted": "已删除 / deleted",
        }.get(str(archived_status), "—")
        lines = [
            f"可读文件：{details.get('readable_path') or '—'}",
            f"当前可读文件大小：{details.get('readable_file_size', details.get('file_size', 0))} 字节",
            f"当前可读文件 SHA256：{details.get('readable_file_sha256') or details.get('sha256') or '—'}",
            f"阶段 2 内部文件：{details.get('internal_path') or '—'}",
            f"模组 ID：{details.get('mod_id') or '未确认'}",
            f"模组 ID 来源：{details.get('modid_source') or '—'}",
            f"显示名：{details.get('display_name') or '—'}",
            f"原始文件名：{details.get('source_mod') or '—'}",
            f"英文名称：{details.get('english_name') or '—'}",
            f"英文名称来源：{details.get('english_name_source') or '—'}",
            f"display_name_source：{details.get('display_name_source')}{source_raw_note}",
            f"显示名置信度：{details.get('display_name_confidence')}",
            f"filename_name_candidate：{candidate or '—'}",
            f"filename_name_raw：{raw_name or '—'}",
            f"filename_name_confirmed：{'是（true）' if confirmed else '否（false）'}",
            f"是否需要用户确认：{needs_confirm}",
            f"文件名候选提示：{warning or '—'}",
            f"元数据文件：{details.get('metadata_file') or '—'}",
            f"版本：{details.get('version') or '—'}",
            f"语言：{details.get('language') or '—'}",
            f"键数：{details.get('key_count', 0)}",
            f"状态：{details.get('status_label') or details.get('status')}",
            f"JSON 合法：{'是' if details.get('json_valid') else '否'}",
            f"兼容字段 file_size / sha256：{details.get('file_size', 0)} / {details.get('sha256') or '—'}",
            f"修改时间：{format_timestamp(details.get('updated_at'))}",
            f"删除时间：{format_timestamp(details.get('deleted_at')) if details.get('deleted_at') else '—'}",
            f"最近一次重命名前文件：{details.get('previous_readable_file') or '—'}",
            f"重命名前大小 / SHA256：{details.get('previous_readable_file_size') if details.get('previous_readable_file_size') is not None else '—'} / {details.get('previous_readable_file_sha256') or '—'}",
            f"最近一次重命名时间：{format_timestamp(details.get('readable_file_renamed_at')) if details.get('readable_file_renamed_at') else '—'}",
            f"最近一次归档的旧文件：{details.get('archived_readable_file') or '—'}",
            f"归档文件大小 / SHA256：{details.get('archived_readable_file_size') if details.get('archived_readable_file_size') is not None else '—'} / {details.get('archived_readable_file_sha256') or '—'}",
            f"归档时间 / 原因：{format_timestamp(details.get('archived_at')) if details.get('archived_at') else '—'} / {details.get('archived_reason') or '—'}",
            f"归档记录状态：{archived_status_text}",
            f"归档文件位置：{details.get('archived_path') or '—'}（存在：{'是' if details.get('archived_exists') else '否'}）",
            f"归档文件删除时间 / 方式：{format_timestamp(details.get('archived_readable_file_deleted_at')) if details.get('archived_readable_file_deleted_at') else '—'} / {details.get('archived_readable_file_deletion_method') or '—'}",
            f"归档删除时记录的 SHA256：{details.get('archived_readable_file_deleted_sha256') or '—'}",
            f"原始模组：{details.get('source_mod') or '—'}",
            source_line("原始模组路径", "source_mod_path"),
            source_line("扫描报告", "scan_report_path"),
            source_line("翻译结果文件", "translation_results_path"),
            f"翻译来源：{details.get('translation_source') or '—'}",
            f"阶段 2 内部文件存在：{'是' if details.get('internal_exists') else '否（可由可读文件重建）'}",
            f"错误信息：{details.get('error_message') or '—'}",
        ]
        browser.setPlainText("\n".join(lines))
        layout.addWidget(browser, 1)
        buttons = QHBoxLayout()
        self.btn_edit_display = QPushButton("修改显示名…")
        self.btn_edit_modid = QPushButton("手动修正模组 ID…")
        self.btn_archive_display = QPushButton("保留旧文件并另存新文件…")
        self.btn_close = QPushButton("关闭")
        self.btn_close.setProperty("primary", True)
        buttons.addWidget(self.btn_edit_display)
        buttons.addWidget(self.btn_edit_modid)
        buttons.addWidget(self.btn_archive_display)
        buttons.addStretch(1)
        buttons.addWidget(self.btn_close)
        layout.addLayout(buttons)

        filename_row = QHBoxLayout()
        self.btn_confirm_filename = QPushButton("确认使用该名称")
        self.btn_use_filename = QPushButton("使用新名称生成/重命名可读文件")
        self.btn_archive_filename = QPushButton("保留旧文件并另存新文件")
        self.btn_keep_old = QPushButton("保留旧名称")
        self.btn_mark_archived_deleted = QPushButton("标记为已删除")
        for button in (
            self.btn_confirm_filename,
            self.btn_use_filename,
            self.btn_archive_filename,
            self.btn_keep_old,
            self.btn_mark_archived_deleted,
        ):
            filename_row.addWidget(button)
        filename_row.addStretch(1)
        layout.addLayout(filename_row)

        source = str(details.get("display_name_source") or "")
        target_differs = bool(details.get("readable_target_differs"))
        filename_target_differs = bool(
            details.get("filename_target_differs", target_differs)
        )
        is_filename_hint = source == "filename_hint" and bool(candidate)
        self.btn_confirm_filename.setVisible(
            bool(is_filename_hint and not confirmed and details.get("display_name") == candidate)
        )
        self.btn_use_filename.setVisible(
            bool(
                is_filename_hint
                and (details.get("display_name") != candidate or filename_target_differs)
            )
        )
        self.btn_keep_old.setVisible(
            bool(is_filename_hint and details.get("display_name") != candidate)
        )
        self.btn_archive_filename.setVisible(
            bool(is_filename_hint and filename_target_differs)
        )
        self.btn_mark_archived_deleted.setVisible(
            bool(
                details.get("archived_readable_file")
                and archived_status != "deleted"
            )
        )
        self.btn_archive_display.setVisible(bool(details.get("readable_exists", True)))
        self.btn_close.clicked.connect(self.accept)
        self.btn_edit_display.clicked.connect(self._edit_display)
        self.btn_edit_modid.clicked.connect(self._edit_modid)
        self.btn_archive_display.clicked.connect(self._archive_display)
        self.btn_confirm_filename.clicked.connect(self._confirm_filename)
        self.btn_use_filename.clicked.connect(self._use_filename)
        self.btn_archive_filename.clicked.connect(self._archive_filename)
        self.btn_keep_old.clicked.connect(self._keep_old)
        self.btn_mark_archived_deleted.clicked.connect(self._mark_archived_deleted)

    def _edit_display(self) -> None:
        self.accept()
        self.edit_display_requested.emit(self.file_id)

    def _edit_modid(self) -> None:
        self.accept()
        self.edit_modid_requested.emit(self.file_id)

    def _archive_display(self) -> None:
        self.accept()
        self.archive_display_requested.emit(self.file_id)

    def _confirm_filename(self) -> None:
        self.accept()
        self.confirm_filename_requested.emit(self.file_id)

    def _use_filename(self) -> None:
        self.accept()
        self.use_filename_requested.emit(self.file_id)

    def _archive_filename(self) -> None:
        self.accept()
        self.archive_filename_requested.emit(self.file_id)

    def _keep_old(self) -> None:
        self.accept()
        self.keep_old_filename_requested.emit(self.file_id)

    def _mark_archived_deleted(self) -> None:
        self.accept()
        self.mark_archived_deleted_requested.emit(self.file_id)


def format_entry_info_lines(details: Mapping[str, Any]) -> list[str]:
    """Pure helper used by tests and the info dialog."""

    return [
        f"readable={details.get('readable_path')}",
        f"internal={details.get('internal_path')}",
        f"mod_id={details.get('mod_id')}",
        f"display_name={details.get('display_name')}",
        f"display_name_source={details.get('display_name_source')}",
        f"display_name_confidence={details.get('display_name_confidence')}",
        f"display_name_source_raw={details.get('display_name_source_raw')}",
        f"english_name_source={details.get('english_name_source')}",
        f"filename_name_candidate={details.get('filename_name_candidate')}",
        f"filename_name_raw={details.get('filename_name_raw')}",
        f"filename_name_confirmed={details.get('filename_name_confirmed')}",
        f"filename_needs_confirmation={details.get('filename_needs_confirmation')}",
        f"filename_warning={details.get('filename_warning')}",
        f"readable_file_size={details.get('readable_file_size')}",
        f"readable_file_sha256={details.get('readable_file_sha256')}",
        f"previous_readable_file={details.get('previous_readable_file')}",
        f"archived_readable_file={details.get('archived_readable_file')}",
        f"archived_readable_file_status={details.get('archived_readable_file_status')}",
        f"archived_readable_file_deleted_at={details.get('archived_readable_file_deleted_at')}",
        f"archived_readable_file_deletion_method={details.get('archived_readable_file_deletion_method')}",
        f"metadata_file={details.get('metadata_file')}",
        f"version={details.get('version')}",
        f"language={details.get('language')}",
        f"key_count={details.get('key_count')}",
        f"status={details.get('status')}",
        f"size={details.get('file_size')}",
        f"updated_at={details.get('updated_at')}",
        f"deleted_at={details.get('deleted_at')}",
        f"sha256={details.get('sha256')}",
        f"source_mod={details.get('source_mod')}",
        f"error_message={details.get('error_message')}",
    ]
