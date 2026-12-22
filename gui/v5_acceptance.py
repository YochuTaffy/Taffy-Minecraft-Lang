"""Automated in-EXE UI acceptance for the v5 API-Key / Q&A experience.

This module is only imported when the frozen GUI is started with
``--v5-ui-acceptance-dir <dir>``.  It exercises the real MainWindow, the real
credential store (with a disposable self-test key that is always removed), a
loopback ``GET /models`` server and real Qt widgets, captures screenshots and
writes a JSON evidence record.  It never contacts an external API and never
uses a real user API Key.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication, QDialog

from src import api_key_store, app_paths, connection_test, qa_content
from src.task_isolation import demo_marker_active, real_marker_active

from .api_key_dialogs import (
    DeleteSavedKeyDialog,
    DisclaimerDialog,
    QAHelpDialog,
    SaveKeyRiskDialog,
    SecurityInfoDialog,
    SwitchToSessionDialog,
)
from .main_window import (
    CREDENTIAL_UNAVAILABLE_MESSAGE,
    DEMO_MODE_BANNER,
    MainWindow,
)


# Built at runtime from harmless fragments so the shipped executable does not
# contain a literal that looks like a real API key.  It is never a real key.
SELF_TEST_KEY = "-".join(
    ["sk", "v5", "frozen", "selftest", "1234567890ef3a"]
)


def _pump(ms: int = 80) -> None:
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.015)
    QApplication.processEvents()


class _LoopbackModelsServer:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.auth_headers: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - stdlib callback name
                owner.paths.append(self.path)
                owner.auth_headers.append(self.headers.get("Authorization", ""))
                if self.path == "/models":
                    raw = json.dumps(
                        {"object": "list", "data": [{"id": "deepseek-flash"}]}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, fmt, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _checks(results: dict[str, Any]) -> dict[str, bool]:
    return {str(key): bool(value) for key, value in results.items()}


def run_v5_ui_acceptance(
    app: Any,
    bootstrap: dict[str, Any],
    out_dir: str | os.PathLike[str],
) -> int:
    """Drive the frozen GUI UI end-to-end, save screenshots + evidence JSON."""

    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    screenshot_paths: list[dict[str, str]] = []
    evidence: dict[str, Any] = {
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "v5-ui-acceptance",
        "data_root": str(app_paths.data_root()),
        "platform": sys_platform(),
        "qt_platform": QApplication.platformName(),
        "handbook_path": str(app_paths.data_root() / "使用说明.txt"),
        "credential_store_available": api_key_store.credential_store_available(),
        "screenshots": screenshot_paths,
        "simulated_unavailable_ui": True,
    }

    def shot(widget: Any, filename: str, label: str) -> str:
        path = out / filename
        ok = bool(widget.grab().save(str(path), "PNG"))
        screenshot_paths.append(
            {"file": filename, "label": label, "saved": ok, "bytes": path.stat().st_size if path.is_file() else 0}
        )
        return str(path)

    server = _LoopbackModelsServer()
    window: MainWindow | None = None
    saved_by_this_run = False
    checks: dict[str, Any] = {}
    try:
        existing = api_key_store.load_saved_api_key()
        evidence["existing_saved_key_present"] = bool(existing)
        if existing:
            evidence["error"] = "a saved credential already exists; refusing to overwrite it"
            (out / "v5-ui-acceptance.json").write_text(
                json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return 1

        guide_capture: dict[str, Any] = {}

        class CaptureGuide:
            """Real Q&A dialog; grab it during the auto-open call then close."""

            def __init__(self, parent: Any) -> None:
                self.parent = parent

            def exec(self) -> int:
                dialog = QAHelpDialog(self.parent)
                dialog.show()
                _pump(200)
                guide_capture.update(
                    {
                        "title": dialog.windowTitle(),
                        "category_count": dialog.category_tree.topLevelItemCount(),
                        "question_count": sum(
                            dialog.category_tree.topLevelItem(i).childCount()
                            for i in range(dialog.category_tree.topLevelItemCount())
                        ),
                        "warning": dialog.warning_label.text(),
                        "answer_text": dialog.answer_browser.toPlainText(),
                        "path_a": dialog.path_a_widget.title(),
                        "path_b": dialog.path_b_widget.title(),
                        "screenshot": shot(dialog, "01-qa-first-run-guide.png", "首次启动自动打开的 Q&A 向导"),
                        "no_auto_open_default": dialog.no_auto_open_checkbox.isChecked(),
                    }
                )
                dialog.close()
                _pump(60)
                return 0

        window = MainWindow(
            startup_notices=bootstrap.get("notices", []),
            auto_open_guide=True,
        )
        window.guide_dialog_factory = lambda parent: CaptureGuide(parent)
        window.show()
        _pump(450)  # let showEvent's singleShot auto-open the Q&A
        shot(window, "02-main-initial.png", "首次启动主界面（无 Key 提示与 API Key 区）")
        checks["qa_auto_opened"] = bool(guide_capture.get("title"))
        checks["qa_title_ok"] = guide_capture.get("title") == (
            "首次使用向导（可关闭，之后可从“使用说明”重新打开）"
        )
        checks["qa_question_count_25"] = guide_capture.get("question_count") == 25
        checks["qa_paths_parallel"] = (
            guide_capture.get("path_a") == "路径 A：先试试演示"
            and guide_capture.get("path_b") == "路径 B：直接真实翻译"
        )
        checks["qa_demo_warning"] = guide_capture.get("warning") == qa_content.DEMO_WARNING_TEXT
        checks["qa_default_auto_open_unchecked"] = guide_capture.get("no_auto_open_default") is False
        checks["main_first_run_hint"] = window.first_run_hint_label.isVisible()
        checks["main_demo_banner"] = window.backend_warning_label.text() == DEMO_MODE_BANNER
        checks["main_api_key_visible"] = window.api_key_edit.isVisible()
        checks["main_api_key_outside_advanced"] = not window.translation_advanced_panel.isAncestorOf(
            window.api_key_edit
        )

        # --- Input key => immediate usage-scope options ---------------------
        window.api_key_edit.setText(SELF_TEST_KEY)
        _pump(120)
        checks["scope_visible_after_key"] = window.api_key_scope_container.isVisible()
        checks["default_scope_session"] = window.session_scope_radio.isChecked()
        checks["key_echo_password"] = (
            window.api_key_edit.echoMode() == window.api_key_edit.EchoMode.Password
        )
        shot(window, "03-key-options.png", "填写 API Key 后出现仅本次/永久保存选项")

        # --- Real risk dialog: screenshot + default focus + confirm ----------
        risk_record: dict[str, Any] = {}

        def confirm_risk() -> bool:
            dialog = SaveKeyRiskDialog(window)
            dialog.show()
            _pump(220)
            risk_record.update(
                {
                    "title": dialog.windowTitle(),
                    "body": "\n".join(
                        w.text()
                        for w in dialog.findChildren(type(window.api_key_status_label))
                    ),
                    "cancel_default": dialog.cancel_button.isDefault(),
                    "confirm_default": dialog.confirm_button.isDefault(),
                    "cancel_has_focus": dialog.cancel_button.hasFocus()
                    or QApplication.focusWidget() is dialog.cancel_button,
                    "screenshot": shot(dialog, "04-risk-confirmation.png", "永久保存前的风险确认窗口（默认焦点：取消）"),
                }
            )

            def click_confirm() -> None:
                dialog.confirm_button.click()

            QTimer.singleShot(120, click_confirm)
            result = dialog.exec() == QDialog.DialogCode.Accepted
            _pump(100)
            return result

        window.save_key_risk_confirmer = confirm_risk
        window.permanent_scope_radio.click()
        _pump(350)
        saved_by_this_run = bool(window._saved_api_key)
        evidence["risk_dialog"] = risk_record
        checks["risk_cancel_default"] = bool(risk_record.get("cancel_default"))
        checks["risk_cancel_default_not_confirm"] = risk_record.get("confirm_default") is False
        checks["risk_cancel_focus"] = bool(risk_record.get("cancel_has_focus"))
        checks["risk_body_has_benefit_risk_leak_no_upload"] = all(
            fragment in str(risk_record.get("body", ""))
            for fragment in (
                "下次打开程序会自动填入 Key",
                "Windows 用户账户",
                "如果怀疑泄露",
                "不会主动把 Key 上传到作者服务器",
                "真实请求只会发送到你填写的 API 服务地址",
            )
        )
        saved_readback = api_key_store.load_saved_api_key()
        evidence["saved_readback_matches"] = saved_readback == SELF_TEST_KEY
        evidence["saved_status_text"] = window.api_key_status_label.text()
        evidence["saved_mask_contains_only_last4"] = (
            SELF_TEST_KEY not in window.api_key_status_label.text()
            and "sk-****ef3a" in window.api_key_status_label.text()
        )
        evidence["saved_input_len"] = len(window.api_key_edit.text())
        evidence["delete_button_visible"] = window.btn_delete_saved_key.isVisible()
        evidence["toggle_locked_for_saved"] = window.btn_toggle_api_key.isEnabled() is False
        shot(window, "05-saved-status.png", "永久保存后的主界面：掩码状态 + 删除已保存的 Key 按钮")
        checks["saved_write_readback"] = saved_readback == SELF_TEST_KEY
        checks["saved_mask_only"] = bool(evidence["saved_mask_contains_only_last4"])
        checks["saved_permanent_selected"] = window.permanent_scope_radio.isChecked()
        checks["saved_delete_button_visible"] = window.btn_delete_saved_key.isVisible()

        # --- Real connection test: frozen GUI -> loopback GET /models --------
        window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
        window.base_url_edit.setText(server.base_url)
        _pump(100)
        assert window.test_connection() is True
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
            if not window._connection_test_running and window._connection_test_thread is None:
                break
        _pump(120)
        result_label = window.api_key_test_status_label.text()
        evidence["connection_test"] = {
            "paths": list(server.paths),
            "auth_present": bool(server.auth_headers and server.auth_headers[0].startswith("Bearer ")),
            "auth_bearer_key_matched": bool(
                server.auth_headers
                and server.auth_headers[0] == f"Bearer {SELF_TEST_KEY}"
            ),
            "label": result_label,
            "log_has_key": SELF_TEST_KEY in window.log_edit.toPlainText(),
            "log_has_mask": "****" in window.log_edit.toPlainText(),
            "log_has_authorization": "Authorization" in window.log_edit.toPlainText(),
            "screenshot": shot(window, "06-connection-success.png", "测试连接成功（真实 loopback GET /models）"),
        }
        checks["connection_real_models_request"] = server.paths == ["/models"]
        checks["connection_success_label"] = (
            connection_test.SUCCESS_MESSAGE in result_label
            and "Key 来源：输入框中的 Key" in result_label
        )
        checks["connection_auth_sent_but_not_logged"] = bool(
            server.auth_headers
            and f"Bearer {SELF_TEST_KEY}" == server.auth_headers[0]
            and SELF_TEST_KEY not in window.log_edit.toPlainText()
            and "****" not in window.log_edit.toPlainText()
            and "Authorization" not in window.log_edit.toPlainText()
        )

        # --- Switch-to-session dialog (default focus keep) -------------------
        switch = SwitchToSessionDialog(window)
        switch.show()
        _pump(220)
        switch_record = {
            "default_keep": switch.keep_button.isDefault(),
            "default_not_delete": switch.delete_button.isDefault() is False,
            "keep_has_focus": switch.keep_button.hasFocus()
            or QApplication.focusWidget() is switch.keep_button,
            "screenshot": shot(switch, "07-switch-to-session.png", "从永久保存切换为仅本次使用：默认保留已保存 Key"),
        }
        switch.close()
        _pump(80)
        evidence["switch_dialog"] = switch_record
        checks["switch_keep_default"] = bool(switch_record["default_keep"])
        checks["switch_keep_focus"] = bool(switch_record["keep_has_focus"])
        checks["switch_close_choice_keep"] = switch.choice() == "keep"

        window.switch_scope_confirmer = lambda: "keep"
        window.session_scope_radio.click()
        _pump(160)
        evidence["switch_keep_status"] = window.api_key_status_label.text()
        checks["switch_keep_retains_saved"] = (
            api_key_store.load_saved_api_key() == SELF_TEST_KEY
            and "当前仅本次使用" in window.api_key_status_label.text()
            and "sk-****ef3a" in window.api_key_status_label.text()
        )

        # --- Delete confirmation dialog + real delete button -----------------
        delete_dialog = DeleteSavedKeyDialog(window)
        delete_dialog.show()
        _pump(220)
        delete_record = {
            "cancel_default": delete_dialog.cancel_button.isDefault(),
            "cancel_has_focus": delete_dialog.cancel_button.hasFocus()
            or QApplication.focusWidget() is delete_dialog.cancel_button,
            "body": "\n".join(
                w.text()
                for w in delete_dialog.findChildren(type(window.api_key_status_label))
            ),
            "screenshot": shot(delete_dialog, "08-delete-confirmation.png", "删除已保存 Key 的确认文案"),
        }
        delete_dialog.close()
        _pump(80)
        evidence["delete_dialog"] = delete_record
        checks["delete_dialog_cancel_default"] = bool(delete_record["cancel_default"])
        checks["delete_dialog_body_has_platform_and_env_note"] = all(
            fragment in str(delete_record["body"])
            for fragment in (
                "DeepSeek 平台上的 Key 仍然存在",
                "系统级 DEEPSEEK_API_KEY",
                "不再自动保存和填入该 Key",
            )
        )

        # Restore permanent selection so the main delete button is enabled.
        window._set_scope_radio_safely("permanent")
        window._update_api_key_ui()

        def confirm_delete() -> bool:
            dialog = DeleteSavedKeyDialog(window)
            dialog.show()
            _pump(120)

            def click_delete() -> None:
                dialog.delete_button.click()

            QTimer.singleShot(100, click_delete)
            result = dialog.exec() == QDialog.DialogCode.Accepted
            _pump(120)
            return result

        window.delete_saved_key_confirmer = confirm_delete
        window.btn_delete_saved_key.click()
        _pump(300)
        evidence["after_delete"] = {
            "credential_present": api_key_store.load_saved_api_key() is not None,
            "input_len": len(window.api_key_edit.text()),
            "status": window.api_key_status_label.text(),
            "delete_visible": window.btn_delete_saved_key.isVisible(),
            "screenshot": shot(window, "09-after-delete.png", "删除已保存的 Key 后：输入框与保存状态清空"),
        }
        checks["delete_clears_credential_input_state"] = (
            api_key_store.load_saved_api_key() is None
            and window.api_key_edit.text() == ""
            and window.api_key_status_label.text() == "当前未保存"
            and not window.btn_delete_saved_key.isVisible()
        )
        saved_by_this_run = False

        # --- Credential-unavailable UI state (simulated state; real handling --
        #     and OS failures are covered by automated tests) -----------------
        window.api_key_edit.setText(SELF_TEST_KEY)
        _pump(80)
        window._credential_available = False
        window._credential_unavailable_reason = CREDENTIAL_UNAVAILABLE_MESSAGE
        window._update_api_key_ui()
        _pump(160)
        unavailable = {
            "permanent_enabled": window.permanent_scope_radio.isEnabled(),
            "reason_visible": window.permanent_unavailable_label.isVisible(),
            "reason": window.permanent_unavailable_label.text(),
            "session_selected": window.session_scope_radio.isChecked(),
            "screenshot": shot(window, "10-credential-unavailable.png", "凭据管理器不可用时的禁用状态与玩家可读原因（模拟状态）"),
        }
        evidence["credential_unavailable_ui"] = unavailable
        checks["credential_unavailable_reason_visible"] = (
            unavailable["permanent_enabled"] is False
            and unavailable["reason_visible"] is True
            and unavailable["reason"] == CREDENTIAL_UNAVAILABLE_MESSAGE
            and unavailable["session_selected"] is True
        )
        window._credential_available = True
        window._credential_unavailable_reason = ""
        window.api_key_edit.clear()
        _pump(100)
        window._update_api_key_ui()

        # --- Security & disclaimer dialogs ----------------------------------
        security = SecurityInfoDialog(window)
        security.show()
        _pump(160)
        evidence["security"] = {
            "title": security.windowTitle(),
            "notes": list(qa_content.SECURITY_NOTES),
            "screenshot": shot(security, "11-security-info.png", "安全说明窗口"),
        }
        security.close()
        _pump(60)
        disclaimer = DisclaimerDialog(window)
        disclaimer.show()
        _pump(160)
        evidence["disclaimer"] = {
            "title": disclaimer.windowTitle(),
            "short": disclaimer.short_label.text(),
            "full_text": disclaimer.full_text.toPlainText(),
            "screenshot": shot(disclaimer, "12-disclaimer.png", "免责声明窗口（温和版 + 更多法律信息）"),
        }
        disclaimer.close()
        _pump(60)
        checks["security_notes_present"] = len(qa_content.SECURITY_NOTES) >= 7
        checks["disclaimer_gentle_and_no_absolute_exclusion"] = (
            disclaimer.short_label.text() == qa_content.DISCLAIMER_SHORT
            and "任何损失均不负责" not in disclaimer.full_text.toPlainText()
        )

        # --- Logs/data do not contain the test key or mask fragments --------
        data = app_paths.data_root()
        key_leaks: list[str] = []
        for path in data.rglob("*"):
            if not path.is_file():
                continue
            try:
                if SELF_TEST_KEY.encode("utf-8") in path.read_bytes():
                    key_leaks.append(str(path.relative_to(data)))
            except OSError:
                continue
        evidence["secret_scan"] = {
            "files_scanned": sum(1 for p in data.rglob("*") if p.is_file()),
            "key_leaks": key_leaks,
            "log_has_key": SELF_TEST_KEY in window.log_edit.toPlainText(),
            "log_has_mask": "****" in window.log_edit.toPlainText(),
            "config_exists": (data / "config" / "config.json").is_file(),
        }
        checks["no_test_key_in_data_files"] = not key_leaks
        checks["no_mask_in_log"] = "****" not in window.log_edit.toPlainText()
        checks["no_key_in_log"] = SELF_TEST_KEY not in window.log_edit.toPlainText()
        checks["txt_handbook_exists"] = (data / "使用说明.txt").is_file()
        if (data / "使用说明.txt").is_file():
            raw = (data / "使用说明.txt").read_bytes()
            evidence["handbook"] = {
                "path": str(data / "使用说明.txt"),
                "bytes": len(raw),
                "bom": raw.startswith(b"\xef\xbb\xbf"),
                "crlf_only": raw.count(b"\r\n") == raw.count(b"\n"),
                "crlf_count": raw.count(b"\r\n"),
                "question_count": qa_content.handbook_question_count_from_text(
                    raw.decode("utf-8-sig")
                ),
            }
            checks["handbook_bom_crlf_25q"] = (
                raw.startswith(b"\xef\xbb\xbf")
                and raw.count(b"\r\n") == raw.count(b"\n")
                and evidence["handbook"]["question_count"] == 25
            )

        # Switch to demo and back verifies workspace isolation without any task.
        window.backend_combo.setCurrentIndex(window.backend_combo.findData("mock"))
        _pump(120)
        evidence["demo_workspace_when_backend_mock"] = {
            "translate_dir": window.translate_output_edit.text(),
            "pack_dir": window.pack_output_edit.text(),
            "is_demo_workspace": window._is_demo_workspace(),
            "real_marker": real_marker_active(data / "translations"),
            "demo_marker": demo_marker_active(data / "translations"),
        }
        checks["demo_workspace_has_no_real_marker"] = not real_marker_active(data / "translations")

        evidence["checks"] = _checks(checks)
        evidence["passed"] = all(bool(value) for value in checks.values())
        evidence["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        (out / "v5-ui-acceptance.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return 0 if evidence["passed"] else 1
    except Exception as exc:  # noqa: BLE001 - always record/cleanup acceptance
        evidence["error"] = f"{type(exc).__name__}: {exc}"
        evidence["checks"] = _checks(checks)
        evidence["passed"] = False
        evidence["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            (out / "v5-ui-acceptance.json").write_text(
                json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        return 1
    finally:
        if saved_by_this_run:
            try:
                api_key_store.delete_saved_api_key()
            except Exception:
                pass
        try:
            if window is not None:
                window.close()
        except Exception:
            pass
        server.close()
        QApplication.processEvents()


def sys_platform() -> str:
    import sys

    return sys.platform


__all__ = ["run_v5_ui_acceptance"]
