"""Read-only candidate chooser for ambiguous modId resolution.

There is intentionally no free-text modId field: the user can only select one
of the candidates produced by local metadata or hash-verified Modrinth files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


_COLUMNS = (
    "模组名称",
    "模组 ID",
    "来源",
    "置信度",
    "匹配度",
    "加载器",
    "游戏版本",
    "文件版本",
    "Modrinth 项目",
)


def _join(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "、".join(str(item) for item in value if str(item))
    return "" if value is None else str(value)


class ModidSelectionDialog(QDialog):
    """Modal candidate chooser; tests can drive it without calling exec()."""

    def __init__(
        self,
        candidates: Sequence[Mapping[str, Any]],
        *,
        jar_path: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("确认模组 ID")
        self.setModal(True)
        self.resize(980, 420)
        self.candidates = [dict(item) for item in candidates]
        self._selected: dict[str, Any] | None = None
        self._selected_row = -1

        layout = QVBoxLayout(self)
        heading = QLabel("检测到多个候选模组 ID")
        heading.setStyleSheet("font-size: 16px; font-weight: 700;")
        layout.addWidget(heading)
        filename = Path(jar_path).name if jar_path else ""
        hint = QLabel(
            f"文件：{filename}\n请选择正确的一项；不会使用任何猜测或手动输入的模组 ID。"
            if filename
            else "请选择正确的一项；不会使用任何猜测或手动输入的模组 ID。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #5b6b68;")
        layout.addWidget(hint)

        self.table = QTableWidget(len(self.candidates), len(_COLUMNS))
        self.table.setObjectName("modidCandidateTable")
        self.table.setHorizontalHeaderLabels(list(_COLUMNS))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        for row, candidate in enumerate(self.candidates):
            source = str(candidate.get("source") or "")
            if source == "modrinth_download":
                source = "Modrinth 下载解析"
            confidence = candidate.get("confidence")
            match_score = candidate.get("match_score")
            values = (
                str(candidate.get("display_name") or candidate.get("title") or "—"),
                str(candidate.get("modid") or ""),
                source or "—",
                f"{float(confidence):.2f}" if confidence is not None else "—",
                f"{float(match_score):.2f}" if match_score is not None else "—",
                _join(candidate.get("loaders")) or "—",
                _join(candidate.get("game_versions")) or "—",
                str(candidate.get("file_version") or "—"),
                str(candidate.get("project_url") or "—"),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        layout.addWidget(self.table, 1)

        self.selection_hint = QLabel("请先在上表选择一项。")
        self.selection_hint.setStyleSheet("color: #8a5a00;")
        layout.addWidget(self.selection_hint)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("modidCancelButton")
        self.btn_confirm = QPushButton("确认所选模组")
        self.btn_confirm.setObjectName("modidConfirmButton")
        self.btn_confirm.setProperty("primary", True)
        self.btn_confirm.setEnabled(False)
        buttons.addWidget(self.btn_cancel)
        buttons.addWidget(self.btn_confirm)
        layout.addLayout(buttons)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm.clicked.connect(self._confirm)

    def _on_selection_changed(self) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        if rows:
            row = rows[0]
            self._selected_row = row
            self._selected = dict(self.candidates[row])
            self.btn_confirm.setEnabled(True)
            self.selection_hint.setText(
                f"已选择：{self._selected.get('display_name') or self._selected.get('title') or '—'}"
                f"（{self._selected.get('modid')}）"
            )
        else:
            self._selected_row = -1
            self._selected = None
            self.btn_confirm.setEnabled(False)
            self.selection_hint.setText("请先在上表选择一项。")

    def select_row(self, row: int) -> None:
        if row < 0 or row >= len(self.candidates):
            return
        self.table.selectRow(row)
        self._selected_row = row
        self._selected = dict(self.candidates[row])
        self.btn_confirm.setEnabled(True)
        self.selection_hint.setText(
            f"已选择：{self._selected.get('display_name') or self._selected.get('title') or '—'}"
            f"（{self._selected.get('modid')}）"
        )

    def selected_candidate(self) -> dict[str, Any] | None:
        return dict(self._selected) if self._selected is not None else None

    def _confirm(self) -> None:
        if self._selected is not None:
            self.accept()

    def accept_selected(self) -> dict[str, Any] | None:
        if self._selected is not None:
            self.accept()
            return self.selected_candidate()
        return None
