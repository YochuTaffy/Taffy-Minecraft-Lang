"""Player-facing dialogs for API-key choices, security and the Q&A guide."""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src import qa_content
from src.app_paths import load_ui_state, save_ui_state


def _button(text: str, object_name: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName(object_name)
    button.setMinimumHeight(32)
    return button


def _fit_to_screen(
    dialog: QDialog, preferred_width: int, preferred_height: int
) -> None:
    """Keep a dialog inside the current screen's logical work area."""

    available = QApplication.primaryScreen().availableGeometry()
    width = min(preferred_width, max(560, available.width() - 80))
    height = min(preferred_height, max(480, available.height() - 80))
    dialog.resize(width, height)


class SaveKeyRiskDialog(QDialog):
    """Risk confirmation shown immediately when permanent saving is chosen.

    The safe default button is ``取消``.  Clicking the window close button or
    pressing Esc routes through ``reject()`` exactly like the Cancel button;
    only the explicit confirmation button accepts.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("是否永久保存 API Key？")
        self.setObjectName("saveKeyRiskDialog")
        self.setModal(True)
        self.setMinimumWidth(560)
        self.setSizeGripEnabled(False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(14)

        title = QLabel("是否永久保存 API Key？")
        title.setObjectName("riskDialogTitle")
        title.setStyleSheet("font-size: 18px; font-weight: 600;")
        title.setWordWrap(True)
        layout.addWidget(title)

        body = QLabel(
            "永久保存后，下次打开程序会自动填入 Key，不需要重复粘贴。\n\n"
            "但能访问当前 Windows 用户账户的程序或恶意软件可能尝试读取该 Key。"
            "如果怀疑泄露，请立即在 DeepSeek 后台重置 Key，并在本工具中删除已保存的 Key。\n\n"
            "本工具不会主动把 Key 上传到作者服务器，真实请求只会发送到你填写的 API 服务地址。"
        )
        body.setObjectName("riskDialogBody")
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        layout.addWidget(body)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.confirm_button = _button("我已了解，继续保存", "btnRiskConfirm")
        self.cancel_button = _button("取消", "btnRiskCancel")
        # Default focus/Enter is deliberately the safe choice.
        self.confirm_button.setAutoDefault(False)
        self.confirm_button.setDefault(False)
        self.cancel_button.setAutoDefault(True)
        self.cancel_button.setDefault(True)
        self.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason)
        self.confirm_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.confirm_button)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        # Some window managers move initial focus to the first button; put it
        # back on Cancel just after the dialog becomes active.
        QTimer.singleShot(0, self._focus_cancel)

    def _focus_cancel(self) -> None:
        self.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason)


class SwitchToSessionDialog(QDialog):
    """Ask whether to delete a still-saved key when switching to session-only."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("切换为仅本次使用")
        self.setObjectName("switchToSessionDialog")
        self.setModal(True)
        self.setMinimumWidth(560)
        self._choice = "keep"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(14)
        text = QLabel(
            "已切换为仅本次使用。之前保存在本机的 Key 仍会保留。"
            "是否同时删除本机保存的 Key？"
        )
        text.setObjectName("switchDialogBody")
        text.setWordWrap(True)
        layout.addWidget(text)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.delete_button = _button("删除已保存的 Key", "btnSwitchDelete")
        self.keep_button = _button("保留，仅本次使用", "btnSwitchKeep")
        self.delete_button.setAutoDefault(False)
        self.delete_button.setDefault(False)
        self.keep_button.setAutoDefault(True)
        self.keep_button.setDefault(True)
        self.keep_button.setFocus(Qt.FocusReason.OtherFocusReason)
        self.delete_button.clicked.connect(self._choose_delete)
        self.keep_button.clicked.connect(self._choose_keep)
        buttons.addWidget(self.delete_button)
        buttons.addWidget(self.keep_button)
        layout.addLayout(buttons)

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        QTimer.singleShot(0, lambda: self.keep_button.setFocus(Qt.FocusReason.OtherFocusReason))

    def _choose_delete(self) -> None:
        self._choice = "delete"
        self.accept()

    def _choose_keep(self) -> None:
        self._choice = "keep"
        self.accept()

    def reject(self) -> None:  # Esc / X / close => keep, never silently delete
        self._choice = "keep"
        super().reject()

    def choice(self) -> str:
        return self._choice


class DeleteSavedKeyDialog(QDialog):
    """Confirmation for the visible “删除已保存的 Key” action."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("删除已保存的 Key？")
        self.setObjectName("deleteSavedKeyDialog")
        self.setModal(True)
        self.setMinimumWidth(600)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(14)
        body = QLabel(
            "删除后，这台电脑将不再自动保存和填入该 Key。DeepSeek 平台上的 Key 仍然存在；"
            "如需作废，请在服务商后台重置或删除。如果你电脑上配置过系统级 DEEPSEEK_API_KEY，"
            "删除本机保存值后程序仍可能使用该系统配置，需要另行检查环境变量。"
        )
        body.setObjectName("deleteDialogBody")
        body.setWordWrap(True)
        layout.addWidget(body)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.delete_button = _button("删除已保存的 Key", "btnDeleteConfirm")
        self.cancel_button = _button("取消", "btnDeleteCancel")
        self.delete_button.setAutoDefault(False)
        self.delete_button.setDefault(False)
        self.cancel_button.setAutoDefault(True)
        self.cancel_button.setDefault(True)
        self.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason)
        self.delete_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.delete_button)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        QTimer.singleShot(0, lambda: self.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason))


class SecurityInfoDialog(QDialog):
    """Full security notes; linked from the main API-key area / Q&A."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(qa_content.SECURITY_TITLE)
        self.setObjectName("securityInfoDialog")
        _fit_to_screen(self, 760, 620)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        title = QLabel(qa_content.SECURITY_TITLE)
        title.setStyleSheet("font-size: 18px; font-weight: 600;")
        layout.addWidget(title)
        self.content_browser = QTextBrowser()
        self.content_browser.setObjectName("securityContent")
        self.content_browser.setOpenExternalLinks(False)
        self.content_browser.setReadOnly(True)
        items = "".join(
            f"<li style='margin-bottom: 8px;'>{note}</li>"
            for note in qa_content.SECURITY_NOTES
        )
        self.content_browser.setHtml(f"<ol>{items}</ol>")
        layout.addWidget(self.content_browser, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        self.close_button = _button("关闭", "btnSecurityClose")
        self.close_button.clicked.connect(self.accept)
        row.addWidget(self.close_button)
        layout.addLayout(row)

    def plain_text(self) -> str:
        return self.content_browser.toPlainText()


class DisclaimerDialog(QDialog):
    """Short gentle disclaimer plus the full legal text."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("免责声明")
        self.setObjectName("disclaimerDialog")
        _fit_to_screen(self, 760, 620)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(12)
        title = QLabel("免责声明")
        title.setStyleSheet("font-size: 18px; font-weight: 600;")
        layout.addWidget(title)
        self.short_label = QLabel(qa_content.DISCLAIMER_SHORT)
        self.short_label.setObjectName("disclaimerShort")
        self.short_label.setWordWrap(True)
        layout.addWidget(self.short_label)
        more = QGroupBox("更多法律信息")
        more.setObjectName("moreLegalGroup")
        more_layout = QVBoxLayout(more)
        more_layout.setContentsMargins(12, 12, 12, 12)
        self.full_text = QTextBrowser()
        self.full_text.setObjectName("disclaimerFull")
        self.full_text.setReadOnly(True)
        self.full_text.setPlainText(qa_content.DISCLAIMER_FULL)
        more_layout.addWidget(self.full_text)
        layout.addWidget(more, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        self.close_button = _button("关闭", "btnDisclaimerClose")
        self.close_button.clicked.connect(self.accept)
        row.addWidget(self.close_button)
        layout.addLayout(row)

    def plain_text(self) -> str:
        return self.short_label.text() + "\n" + self.full_text.toPlainText()


class QAHelpDialog(QDialog):
    """Built-in first-run guide and 25-question Q&A / handbook window."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        auto_open_changed: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("首次使用向导（可关闭，之后可从“使用说明”重新打开）")
        self.setObjectName("qaHelpDialog")
        self.setModal(True)
        self.setMinimumSize(760, 540)
        _fit_to_screen(self, 1040, 780)
        self._auto_open_changed = auto_open_changed
        self._questions = qa_content.flattened_questions()
        self._loading_preference = True
        self.last_opened_security: QDialog | None = None
        self.last_opened_disclaimer: QDialog | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(9)

        title = QLabel("首次使用向导 · 使用说明")
        title.setObjectName("qaTitle")
        title.setStyleSheet("font-size: 19px; font-weight: 700;")
        layout.addWidget(title)

        intro = QLabel(qa_content.FIRST_RUN_INTRO)
        intro.setObjectName("qaIntro")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        # Two parallel paths: demo and real translation are alternatives, not
        # steps that must both be completed.
        paths_row = QHBoxLayout()
        paths_row.setSpacing(10)
        self.path_a_widget = self._path_box(qa_content.FIRST_RUN_PATHS[0], "qaPathA")
        self.path_b_widget = self._path_box(qa_content.FIRST_RUN_PATHS[1], "qaPathB")
        paths_row.addWidget(self.path_a_widget, 1)
        paths_row.addWidget(self.path_b_widget, 1)
        layout.addLayout(paths_row)

        warning = QLabel(qa_content.DEMO_WARNING_TEXT)
        warning.setObjectName("qaWarningLabel")
        warning.setWordWrap(True)
        warning.setStyleSheet(
            "background: #fff3cd; color: #493b00; border: 1px solid #e3c76a; "
            "border-radius: 6px; padding: 7px 10px; font-weight: 600;"
        )
        self.warning_label = warning
        layout.addWidget(warning)

        body = QHBoxLayout()
        body.setSpacing(10)
        left = QVBoxLayout()
        left.setSpacing(4)
        toc_label = QLabel(f"目录与问题（共 {qa_content.question_count()} 题）")
        toc_label.setObjectName("qaTocLabel")
        toc_label.setStyleSheet("font-weight: 600;")
        left.addWidget(toc_label)
        self.category_tree = QTreeWidget()
        self.category_tree.setObjectName("qaCategoryTree")
        self.category_tree.setHeaderHidden(True)
        self.category_tree.setMinimumWidth(290)
        self.category_tree.setMaximumWidth(380)
        self.category_tree.setIndentation(16)
        self.category_tree.setAnimated(False)
        left.addWidget(self.category_tree, 1)
        body.addLayout(left, 0)

        right = QVBoxLayout()
        right.setSpacing(4)
        answer_label = QLabel("答案")
        answer_label.setStyleSheet("font-weight: 600;")
        right.addWidget(answer_label)
        self.answer_browser = QTextBrowser()
        self.answer_browser.setObjectName("qaAnswerBrowser")
        self.answer_browser.setOpenExternalLinks(False)
        self.answer_browser.setReadOnly(True)
        self.answer_browser.setMinimumWidth(300)
        right.addWidget(self.answer_browser, 1)
        body.addLayout(right, 1)
        layout.addLayout(body, 1)

        footer = QHBoxLayout()
        self.no_auto_open_checkbox = QCheckBox("不再自动弹出")
        self.no_auto_open_checkbox.setObjectName("qaNoAutoOpenCheck")
        self.no_auto_open_checkbox.setToolTip(
            "只记住这个界面偏好（ui_state.json），不会保存 API Key。"
        )
        footer.addWidget(self.no_auto_open_checkbox)
        footer.addStretch(1)
        self.security_button = _button("安全说明", "btnQaSecurity")
        self.disclaimer_button = _button("免责声明", "btnQaDisclaimer")
        self.close_button = _button("关闭", "btnQaClose")
        self.security_button.clicked.connect(self.open_security)
        self.disclaimer_button.clicked.connect(self.open_disclaimer)
        self.close_button.clicked.connect(self.accept)
        footer.addWidget(self.security_button)
        footer.addWidget(self.disclaimer_button)
        footer.addWidget(self.close_button)
        layout.addLayout(footer)

        self._build_tree()

        state = load_ui_state()
        self.no_auto_open_checkbox.setChecked(not bool(state.get("qa_auto_open", True)))
        self._loading_preference = False
        self.no_auto_open_checkbox.stateChanged.connect(self._on_no_auto_open_changed)
        # Select the first actual question so the answer pane is never empty.
        first_item = self.category_tree.topLevelItem(0)
        if first_item is not None and first_item.childCount() > 0:
            self.category_tree.setCurrentItem(first_item.child(0))
            self._show_answer(first_item.child(0))

    def _path_box(self, path: dict[str, Any], object_name: str) -> QGroupBox:
        box = QGroupBox(path["title"])
        box.setObjectName(object_name)
        box.setStyleSheet("QGroupBox { font-weight: 600; }")
        vbox = QVBoxLayout(box)
        vbox.setContentsMargins(10, 8, 10, 8)
        vbox.setSpacing(3)
        subtitle = QLabel(path["subtitle"])
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet("color: #555; font-weight: 400;")
        vbox.addWidget(subtitle)
        for index, step in enumerate(path["steps"], 1):
            label = QLabel(f"{index}. {step}")
            label.setWordWrap(True)
            label.setStyleSheet("font-weight: 400;")
            vbox.addWidget(label)
        footer = QLabel(path["footer"])
        footer.setWordWrap(True)
        footer.setStyleSheet("color: #555; font-weight: 400;")
        vbox.addWidget(footer)
        return box

    def _build_tree(self) -> None:
        tree = self.category_tree
        for category in qa_content.QA_CATEGORIES:
            cat_item = QTreeWidgetItem([str(category["title"])])
            cat_item.setData(0, Qt.ItemDataRole.UserRole, None)
            font = cat_item.font(0)
            font.setBold(True)
            cat_item.setFont(0, font)
            tree.addTopLevelItem(cat_item)
            for row in self._questions:
                if row["category_key"] != category["key"]:
                    continue
                child = QTreeWidgetItem([f"Q{row['number']}. {row['question']}"])
                child.setData(0, Qt.ItemDataRole.UserRole, row["number"])
                child.setToolTip(0, row["question"])
                cat_item.addChild(child)
            cat_item.setExpanded(True)
        tree.itemClicked.connect(self._on_tree_clicked)
        tree.currentItemChanged.connect(self._on_current_item_changed)

    def _row_for_item(self, item: QTreeWidgetItem | None) -> dict[str, Any] | None:
        if item is None:
            return None
        number = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(number, int):
            return None
        for row in self._questions:
            if row["number"] == number:
                return row
        return None

    def _on_tree_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        row = self._row_for_item(item)
        if row is not None:
            self._show_answer(item)
            return
        # Clicking a category jumps to its first question.
        if item.childCount():
            self.category_tree.setCurrentItem(item.child(0))

    def _on_current_item_changed(
        self,
        current: QTreeWidgetItem | None,
        _previous: QTreeWidgetItem | None,
    ) -> None:
        if self._row_for_item(current) is not None:
            self._show_answer(current)

    def _show_answer(self, item: QTreeWidgetItem | None) -> None:
        row = self._row_for_item(item)
        if row is None:
            return
        answer_html = (
            f"<p style='color:#666; font-size:12px;'>{row['category']} · Q{row['number']}</p>"
            f"<h3 style='margin-top:4px;'>{row['question']}</h3>"
            f"<p style='font-size:15px; line-height:150%;'>{row['answer']}</p>"
        )
        self.answer_browser.setHtml(answer_html)

    def _on_no_auto_open_changed(self, _state: int) -> None:
        if self._loading_preference:
            return
        auto_open = not self.no_auto_open_checkbox.isChecked()
        try:
            save_ui_state({"qa_auto_open": auto_open})
        except OSError:
            # A read-only config dir must not break the help window.
            pass
        if self._auto_open_changed is not None:
            self._auto_open_changed(auto_open)

    def open_security(self) -> None:
        dialog = SecurityInfoDialog(self)
        self.last_opened_security = dialog
        dialog.exec()

    def open_disclaimer(self) -> None:
        dialog = DisclaimerDialog(self)
        self.last_opened_disclaimer = dialog
        dialog.exec()


__all__ = [
    "DeleteSavedKeyDialog",
    "DisclaimerDialog",
    "QAHelpDialog",
    "SaveKeyRiskDialog",
    "SecurityInfoDialog",
    "SwitchToSessionDialog",
]
