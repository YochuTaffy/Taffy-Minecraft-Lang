"""Background worker for the GUI's real API connection test."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QThread, Signal

from src.connection_test import ConnectionTestResult, run_connection_test


class ConnectionTestThread(QThread):
    """Run one connection test off the GUI thread; emit only a safe result."""

    finished_result = Signal(object)

    def __init__(self, kwargs: dict[str, Any], parent: Any = None) -> None:
        super().__init__(parent)
        # kwargs includes the key only for the in-memory HTTP call.  It is
        # never logged or included in the emitted result.
        self._kwargs = dict(kwargs)
        self._kwargs.pop("transport", None)

    def run(self) -> None:  # noqa: D401 - QThread entry point
        try:
            result = run_connection_test(**self._kwargs)
        except Exception as exc:  # noqa: BLE001 - never crash the GUI thread
            result = ConnectionTestResult(
                ok=False,
                code="internal_error",
                message=(
                    "测试连接时出现内部错误。请查看运行日志，确认 API 地址和设置后重试。"
                    f"（{type(exc).__name__}）"
                ),
                key_source="",
            )
        self.finished_result.emit(result)


__all__ = ["ConnectionTestThread"]
