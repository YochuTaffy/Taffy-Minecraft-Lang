"""v5 GUI tests: main-screen API Key, dialogs, connection test, Q&A, isolation."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton

from gui.api_key_dialogs import (
    DeleteSavedKeyDialog,
    DisclaimerDialog,
    QAHelpDialog,
    SaveKeyRiskDialog,
    SecurityInfoDialog,
    SwitchToSessionDialog,
)
from gui.main_window import (
    API_TEST_REQUIRED_HINT,
    CREDENTIAL_UNAVAILABLE_MESSAGE,
    DEMO_MODE_BANNER,
    DEMO_PACK_BLOCK_MESSAGE,
    DEMO_RESULTS_NEED_REAL,
    MainWindow,
)
from src import api_key_store, app_paths, connection_test, qa_content
from src.task_isolation import (
    demo_marker_active,
    real_marker_active,
)


pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(autouse=True)
def block_external_network_only(monkeypatch):
    """Allow loopback test servers, but fail accidental external requests."""

    original = httpx.HTTPTransport.handle_request
    allowed = {"127.0.0.1", "localhost", "::1"}

    def guarded(self, request):
        if request.url.host not in allowed:
            raise AssertionError(f"external network is forbidden in tests: {request.url}")
        return original(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded)


def _pump(ms: int = 25) -> None:
    QApplication.processEvents()
    QTest.qWait(ms)
    QApplication.processEvents()


def _wait_idle(window: MainWindow, timeout: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        QTest.qWait(25)
        if not window.task_running and window.last_result is not None:
            QApplication.processEvents()
            return window.last_result
    raise AssertionError("GUI task did not finish in time")


def _wait_connection(window: MainWindow, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        QTest.qWait(15)
        if not window._connection_test_running and window._connection_test_thread is None:
            QApplication.processEvents()
            return
    raise AssertionError("connection test did not finish in time")


def _make_mod_jar(path: Path, modid: str = "v5probe") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "META-INF/mods.toml",
            'modLoader="javafml"\n[[mods]]\n'
            f'modId="{modid}"\ndisplayName="V5 Probe Mod"\nversion="1.0"\n',
        )
        archive.writestr(
            f"assets/{modid}/lang/en_us.json",
            json.dumps({"item.v5probe.a": "Apple", "item.v5probe.b": "Banana"}),
        )
    return path


@pytest.fixture
def cred_store(monkeypatch):
    """In-memory replacement for the three credential store wrappers."""

    store: dict[str, bytes] = {}
    calls: list[tuple[str, str]] = []

    def read(target):
        calls.append(("read", target))
        return store.get(target)

    def write(target, blob):
        calls.append(("write", target))
        store[target] = bytes(blob)

    def delete(target):
        calls.append(("delete", target))
        store.pop(target, None)

    monkeypatch.setattr(api_key_store, "_cred_read", read)
    monkeypatch.setattr(api_key_store, "_cred_write", write)
    monkeypatch.setattr(api_key_store, "_cred_delete", delete)
    store_obj = {"store": store, "calls": calls}
    yield store_obj


@pytest.fixture
def make_window(qapp, tmp_path):
    windows: list[MainWindow] = []

    def factory(*, auto_open_guide: bool = False) -> MainWindow:
        window = MainWindow(auto_open_guide=auto_open_guide)
        window.download_root = tmp_path / "downloads"
        window.show()
        _pump(35)
        windows.append(window)
        return window

    yield factory
    for window in windows:
        test_thread = window._connection_test_thread
        if test_thread is not None and test_thread.isRunning():
            test_thread.wait(3000)
        runner = window._runner
        if runner is not None and runner.isRunning():
            window.cancel_task()
            runner.wait(5000)
        window.close()
        window.deleteLater()
    QApplication.processEvents()


def _fake_connection(monkeypatch, *, result_fn: Callable[[dict[str, Any]], Any] | None = None):
    calls: list[dict[str, Any]] = []

    def fake(**kwargs):
        calls.append(kwargs)
        if result_fn is not None:
            return result_fn(kwargs)
        return connection_test.ConnectionTestResult(
            ok=True,
            code="success",
            message=connection_test.SUCCESS_MESSAGE,
            key_source=kwargs["key_source"],
            http_status=200,
            models_status=200,
            method="models",
            request_path="GET /models",
        )

    monkeypatch.setattr(
        "gui.connection_test_worker.run_connection_test", fake
    )
    return calls


# ---------------------------------------------------------------------------
# Main-screen API Key area and session-only behavior
# ---------------------------------------------------------------------------


def test_api_key_area_is_main_screen_and_not_in_advanced_panel(make_window):
    window = make_window()
    for widget in (
        window.api_key_edit,
        window.btn_toggle_api_key,
        window.btn_clear_api_key,
        window.btn_test_connection,
        window.btn_help_guide,
        window.btn_help_security,
        window.btn_help_disclaimer,
        window.gentle_disclaimer_label,
    ):
        assert widget.isVisible()
    assert window.translation_advanced_panel.isHidden()
    assert not window.translation_advanced_panel.isAncestorOf(window.api_key_edit)
    assert window.api_key_edit.parent() is not window.translation_advanced_panel
    assert window.api_key_edit.echoMode() == window.api_key_edit.EchoMode.Password
    assert window.api_key_status_label.text() == "当前未保存"
    assert window.btn_delete_saved_key.isHidden()
    assert not window.api_key_scope_container.isVisible()
    assert window.api_key_test_hint_label.text() == API_TEST_REQUIRED_HINT
    assert window.btn_test_connection.isEnabled()
    assert window.btn_help_guide.text() == "使用说明"
    assert window.gentle_disclaimer_label.text() == qa_content.DISCLAIMER_SHORT
    # New API widgets are directly under the visible step 2, not inside an
    # advanced/collapsible panel.
    assert window.api_key_edit.isVisible()
    assert window.step2_section.isVisible()


def test_typing_key_shows_scope_default_session_and_toggle_clear(make_window, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-keep-1234567890")
    window = make_window()
    window.api_key_edit.setText("sk-session-1234567890ef3a")
    _pump()
    assert window.api_key_scope_container.isVisible()
    assert window.session_scope_radio.isChecked()
    assert not window.permanent_scope_radio.isChecked()
    assert window.api_key_status_label.text() == "当前仅本次使用"
    assert window.api_key_edit.echoMode() == window.api_key_edit.EchoMode.Password
    assert window.btn_toggle_api_key.text() == "显示"

    window.btn_toggle_api_key.click()
    _pump()
    assert window.api_key_edit.echoMode() == window.api_key_edit.EchoMode.Normal
    assert window.btn_toggle_api_key.text() == "隐藏"
    window.btn_toggle_api_key.click()
    _pump()
    assert window.api_key_edit.echoMode() == window.api_key_edit.EchoMode.Password
    assert window.btn_toggle_api_key.text() == "显示"

    window.btn_clear_api_key.click()
    _pump()
    assert window.api_key_edit.text() == ""
    assert not window.api_key_scope_container.isVisible()
    assert window.api_key_status_label.text() == "当前未保存"
    assert window.btn_toggle_api_key.isEnabled() is False
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-env-keep-1234567890"
    assert window.first_run_hint_label.isVisible() is False  # env key exists


def test_clear_does_not_delete_saved_key_or_change_env(make_window, cred_store, monkeypatch):
    key = "sk-saved-1234567890ef3a"
    cred_store["store"][api_key_store.CREDENTIAL_TARGET] = key.encode("utf-16-le")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-system-env-1234567890")
    window = make_window()
    assert window.api_key_edit.text() == key
    assert window.permanent_scope_radio.isChecked()
    assert "sk-****ef3a" in window.api_key_status_label.text()
    assert window.btn_delete_saved_key.isVisible()

    window.btn_clear_api_key.click()
    _pump()
    assert window.api_key_edit.text() == ""
    assert api_key_store.CREDENTIAL_TARGET in cred_store["store"]
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-system-env-1234567890"
    assert "当前已保存到本机：sk-****ef3a" in window.api_key_status_label.text()
    assert window.btn_delete_saved_key.isVisible()
    assert not window.api_key_scope_container.isVisible()
    # Saved key's show/hide was locked; after clear it remains hidden.
    assert window.api_key_edit.echoMode() == window.api_key_edit.EchoMode.Password


def test_session_only_key_never_writes_credentials_config_or_logs(make_window, cred_store, tmp_path):
    window = make_window()
    key = "sk-only-session-1234567890ef3a"
    window.api_key_edit.setText(key)
    window.btn_toggle_api_key.click()
    window.btn_toggle_api_key.click()
    _pump()
    assert cred_store["store"] == {}
    assert window.log_file_path.read_text(encoding="utf-8").count(key) == 0
    assert key not in window.log_edit.toPlainText()
    # No config.json is created by typing a session key.
    assert not (app_paths.data_root() / "config" / "config.json").exists()
    window.api_key_edit.setText("")
    _pump()
    assert window.api_key_status_label.text() == "当前未保存"


def test_first_run_hint_visible_without_key_and_demo_warning_present(make_window):
    window = make_window()
    assert window.first_run_hint_label.isVisible()
    text = window.first_run_hint_label.text()
    assert "还没有 API Key？可以先使用演示模式熟悉扫描、翻译和打包流程。" in text
    assert "演示模式只用于验证流程" in text
    assert "不是真正翻译" in text
    assert "不能用于游戏" in text
    assert "必须填写 API Key 并进行真实翻译" in text
    assert window.backend_warning_label.isVisible()
    assert window.backend_warning_label.text() == DEMO_MODE_BANNER
    assert "不能用于游戏" in DEMO_MODE_BANNER
    window.api_key_edit.setText("sk-typed-1234567890ef3a")
    _pump()
    assert not window.first_run_hint_label.isVisible()


# ---------------------------------------------------------------------------
# Risk confirmation, permanent save, switch/delete semantics
# ---------------------------------------------------------------------------


def test_save_risk_dialog_content_and_default_focus_on_cancel(qapp):
    dialog = SaveKeyRiskDialog()
    dialog.show()
    _pump(70)
    try:
        assert dialog.windowTitle() == "是否永久保存 API Key？"
        joined = "\n".join(w.text() for w in dialog.findChildren(QLabel))
        assert "永久保存后，下次打开程序会自动填入 Key" in joined
        assert "Windows 用户账户" in joined
        assert "恶意软件" in joined
        assert "重置 Key" in joined
        assert "删除已保存的 Key" in joined
        assert "不会主动把 Key 上传到作者服务器" in joined
        assert "真实请求只会发送到你填写的 API 服务地址" in joined
        assert [dialog.confirm_button.text(), dialog.cancel_button.text()] == [
            "我已了解，继续保存",
            "取消",
        ]
        assert dialog.cancel_button.isDefault() is True
        assert dialog.confirm_button.isDefault() is False
        assert dialog.cancel_button.hasFocus() or dialog.focusWidget() is dialog.cancel_button
        dialog.cancel_button.click()
        assert dialog.result() == QDialog.DialogCode.Rejected
    finally:
        dialog.close()


def test_permanent_save_confirmed_writes_credential_mask_and_locks_reveal(
    make_window, cred_store, monkeypatch
):
    window = make_window()
    key = "sk-save-1234567890ef3a"
    window.api_key_edit.setText(key)
    window.save_key_risk_confirmer = lambda: True
    window.permanent_scope_radio.click()
    _pump()
    assert cred_store["calls"].count(("write", api_key_store.CREDENTIAL_TARGET)) == 1
    assert cred_store["store"][api_key_store.CREDENTIAL_TARGET] == key.encode("utf-16-le")
    assert window.permanent_scope_radio.isChecked()
    assert window.api_key_status_label.text() == "当前已保存到本机：sk-****ef3a"
    assert key not in window.api_key_status_label.text()
    assert window.btn_delete_saved_key.isVisible()
    assert window.api_key_edit.text() == key  # retained for this session
    assert window.api_key_edit.echoMode() == window.api_key_edit.EchoMode.Password
    # The stored key must never be revealed by the show/hide button.
    assert window.btn_toggle_api_key.isEnabled() is False
    window._toggle_api_key_visibility()
    assert window.api_key_edit.echoMode() == window.api_key_edit.EchoMode.Password
    assert "已保存的 Key 只显示掩码" in window.api_key_action_status_label.text()
    # No credential-shaped value is written to logs or config.
    assert key not in window.log_edit.toPlainText()
    assert key not in window.log_file_path.read_text(encoding="utf-8")
    assert not (app_paths.data_root() / "config" / "config.json").exists()


@pytest.mark.parametrize("action", ["cancel", "escape", "close"])
def test_risk_confirmation_cancel_escape_close_keeps_input_and_does_not_save(
    make_window, cred_store, action
):
    window = make_window()
    key = "sk-cancel-1234567890ef3a"
    window.api_key_edit.setText(key)
    dialog_holder: dict[str, SaveKeyRiskDialog] = {}

    def confirmer() -> bool:
        dialog = SaveKeyRiskDialog(window)
        dialog_holder["dialog"] = dialog

        def act() -> None:
            if action == "cancel":
                dialog.cancel_button.click()
            elif action == "escape":
                QTest.keyClick(dialog, Qt.Key.Key_Escape)
            else:
                dialog.close()

        QTimer.singleShot(50, act)
        return dialog.exec() == QDialog.DialogCode.Accepted

    window.save_key_risk_confirmer = confirmer
    window.permanent_scope_radio.click()
    _pump(50)
    assert "dialog" in dialog_holder
    assert dialog_holder["dialog"].result() != QDialog.DialogCode.Accepted
    assert cred_store["store"] == {}
    assert [c for c in cred_store["calls"] if c[0] == "write"] == []
    assert window.api_key_edit.text() == key
    assert window.session_scope_radio.isChecked()
    assert not window.permanent_scope_radio.isChecked()
    assert window.api_key_status_label.text() == "当前仅本次使用"
    assert window.btn_delete_saved_key.isHidden()
    # No "saved successfully" message for a cancelled confirmation.
    assert "永久保存" not in window.api_key_action_status_label.text()


def test_confirm_via_real_dialog_button_saves(make_window, cred_store):
    window = make_window()
    key = "sk-real-dialog-1234567890ef3a"
    window.api_key_edit.setText(key)

    def confirmer() -> bool:
        dialog = SaveKeyRiskDialog(window)
        QTimer.singleShot(50, dialog.confirm_button.click)
        return dialog.exec() == QDialog.DialogCode.Accepted

    window.save_key_risk_confirmer = confirmer
    window.permanent_scope_radio.click()
    _pump(50)
    assert cred_store["store"][api_key_store.CREDENTIAL_TARGET] == key.encode("utf-16-le")
    assert window.permanent_scope_radio.isChecked()
    assert window.api_key_status_label.text() == "当前已保存到本机：sk-****ef3a"


def test_switch_dialog_default_keep_and_gui_keep_then_delete(make_window, cred_store):
    key = "sk-saved-1234567890ef3a"
    cred_store["store"][api_key_store.CREDENTIAL_TARGET] = key.encode("utf-16-le")
    window = make_window()
    assert window.permanent_scope_radio.isChecked()

    direct = SwitchToSessionDialog()
    direct.show()
    _pump(60)
    try:
        assert "之前保存在本机的 Key 仍会保留" in "\n".join(
            w.text() for w in direct.findChildren(QLabel)
        )
        assert direct.delete_button.text() == "删除已保存的 Key"
        assert direct.keep_button.text() == "保留，仅本次使用"
        assert direct.keep_button.isDefault() is True
        assert direct.delete_button.isDefault() is False
        assert direct.keep_button.hasFocus() or direct.focusWidget() is direct.keep_button
        direct.close()
        assert direct.choice() == "keep"
    finally:
        direct.close()

    window.switch_scope_confirmer = lambda: "keep"
    window.session_scope_radio.click()
    _pump()
    assert window.session_scope_radio.isChecked()
    assert window._saved_api_key == key
    assert api_key_store.CREDENTIAL_TARGET in cred_store["store"]
    assert window.api_key_edit.text() == key
    assert "当前仅本次使用" in window.api_key_status_label.text()
    assert "sk-****ef3a" in window.api_key_status_label.text()
    assert window.btn_delete_saved_key.isVisible()
    # The retained saved key is still not revealable by show/hide.
    assert window.btn_toggle_api_key.isEnabled() is False
    # "Keep, use this session only" really uses the current input key.
    kept_specs = window._stage_specs(["translate"], window.collect_form_values())
    assert kept_specs[0].env_overrides == {"DEEPSEEK_API_KEY": key}

    # Now explicitly delete via the same switch prompt.
    window.switch_scope_confirmer = lambda: "delete"
    window._set_scope_radio_safely("permanent")
    window._update_api_key_ui()
    window.session_scope_radio.click()
    _pump()
    assert api_key_store.CREDENTIAL_TARGET not in cred_store["store"]
    assert window._saved_api_key is None
    assert window.api_key_edit.text() == ""
    assert window.session_scope_radio.isChecked()
    assert window.api_key_status_label.text() == "当前未保存"
    assert window.btn_delete_saved_key.isHidden()
    assert not window.api_key_scope_container.isVisible()


def test_delete_saved_key_button_and_confirmation(make_window, cred_store):
    key = "sk-delete-1234567890ef3a"
    cred_store["store"][api_key_store.CREDENTIAL_TARGET] = key.encode("utf-16-le")
    window = make_window()
    assert window.btn_delete_saved_key.isVisible()
    # The button is next to the saved status row, not in advanced settings.
    assert window.btn_delete_saved_key.parent() is window.api_key_status_label.parent()
    assert not window.translation_advanced_panel.isAncestorOf(window.btn_delete_saved_key)

    dialog = DeleteSavedKeyDialog()
    dialog.show()
    _pump(60)
    try:
        joined = "\n".join(
            w.text() for w in dialog.findChildren(QLabel)
        )
        assert "删除后，这台电脑将不再自动保存和填入该 Key" in joined
        assert "DeepSeek 平台上的 Key 仍然存在" in joined
        assert "系统级 DEEPSEEK_API_KEY" in joined
        assert dialog.cancel_button.isDefault() is True
        assert dialog.cancel_button.hasFocus() or dialog.focusWidget() is dialog.cancel_button
        dialog.cancel_button.click()
        assert dialog.result() == QDialog.DialogCode.Rejected
    finally:
        dialog.close()

    window.delete_saved_key_confirmer = lambda: False
    window.btn_delete_saved_key.click()
    _pump()
    assert api_key_store.CREDENTIAL_TARGET in cred_store["store"]
    assert window._saved_api_key == key

    window.delete_saved_key_confirmer = lambda: True
    window.btn_delete_saved_key.click()
    _pump()
    assert api_key_store.CREDENTIAL_TARGET not in cred_store["store"]
    assert window._saved_api_key is None
    assert window.api_key_edit.text() == ""
    assert window.api_key_status_label.text() == "当前未保存"
    assert window.btn_delete_saved_key.isHidden()
    assert "DeepSeek 平台上的 Key 仍然存在" in window.api_key_action_status_label.text()


def test_delete_failure_does_not_pretend_success(make_window, cred_store, monkeypatch):
    key = "sk-delete-fail-1234567890ef3a"
    cred_store["store"][api_key_store.CREDENTIAL_TARGET] = key.encode("utf-16-le")
    window = make_window()

    def fail_delete(target):
        raise api_key_store.CredentialError("delete failed", operation="delete")

    monkeypatch.setattr(api_key_store, "_cred_delete", fail_delete)
    window.delete_saved_key_confirmer = lambda: True
    window.btn_delete_saved_key.click()
    _pump()
    assert window._saved_api_key == key
    assert cred_store["store"][api_key_store.CREDENTIAL_TARGET] == key.encode("utf-16-le")
    assert "无法删除已保存的 Key" in window.api_key_action_status_label.text()
    assert window.btn_delete_saved_key.isVisible()


def test_unavailable_credential_manager_disables_permanent_with_visible_reason(
    make_window, monkeypatch
):
    monkeypatch.setattr(api_key_store, "credential_store_available", lambda: False)
    window = make_window()
    window.api_key_edit.setText("sk-any-1234567890ef3a")
    _pump()
    assert window.api_key_scope_container.isVisible()
    assert window.session_scope_radio.isChecked()
    assert window.permanent_scope_radio.isEnabled() is False
    assert window.permanent_unavailable_label.isVisible()
    assert window.permanent_unavailable_label.text() == CREDENTIAL_UNAVAILABLE_MESSAGE
    assert "当前电脑无法安全保存 Key" in window.permanent_unavailable_label.text()
    assert "Credential Manager" not in window.permanent_unavailable_label.text()
    # Programmatic click must not save or select the disabled option.
    window.permanent_scope_radio.click()
    _pump()
    assert window.session_scope_radio.isChecked()
    assert window._saved_api_key is None


def test_saved_key_read_failure_is_explicit_at_startup_and_live_test(
    make_window, monkeypatch
):
    calls = _fake_connection(monkeypatch)
    monkeypatch.setattr(api_key_store, "credential_store_available", lambda: True)

    def fail_read():
        raise api_key_store.CredentialError("read failed", operation="read")

    monkeypatch.setattr(api_key_store, "load_saved_api_key", fail_read)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-fallback-1234567890")
    window = make_window()
    assert window._credential_available is False
    assert window.api_key_edit.text() == ""
    assert window.api_key_status_label.text() == "当前未保存"
    assert window.permanent_unavailable_label.isVisible()
    window.api_key_edit.setText("sk-new-1234567890ef3a")
    _pump()
    assert window.permanent_scope_radio.isEnabled() is False
    window.api_key_edit.clear()
    _pump()
    window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
    window.test_connection()
    assert calls == []  # never pretends a key exists or sends a request
    assert "无法读取已保存的本机 Key" in window.api_key_test_status_label.text()
    assert window.api_key_test_status_label.isVisible()


def test_saved_key_startup_masks_only_and_persists_after_restart(cred_store, make_window):
    key = "sk-restart-1234567890ef3a"
    cred_store["store"][api_key_store.CREDENTIAL_TARGET] = key.encode("utf-16-le")
    # make_window creates a fresh MainWindow that loads the saved credential.
    window = make_window()
    assert window.api_key_edit.text() == key
    assert window.api_key_edit.echoMode() == window.api_key_edit.EchoMode.Password
    assert window.permanent_scope_radio.isChecked()
    assert window.api_key_status_label.text() == "当前已保存到本机：sk-****ef3a"
    assert key not in window.api_key_status_label.text()
    assert window.btn_delete_saved_key.isVisible()
    assert window.btn_toggle_api_key.isEnabled() is False


# ---------------------------------------------------------------------------
# Connection test (GUI flow; pure HTTP covered in test_connection_test.py)
# ---------------------------------------------------------------------------


def test_connection_buttons_stay_clickable_and_no_key_shows_fill_prompt(
    make_window, monkeypatch
):
    calls = _fake_connection(monkeypatch)
    window = make_window()
    assert window.btn_test_connection.isEnabled()
    window.test_connection()
    assert window.api_key_test_status_label.text() == connection_test.MOCK_MESSAGE
    assert calls == []
    window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
    _pump()
    assert window.btn_test_connection.isEnabled()
    window.test_connection()
    assert window.api_key_test_status_label.text() == connection_test.TEST_NO_KEY_MESSAGE
    assert calls == []
    assert "请先" in window.api_key_test_status_label.text()


def test_connection_uses_input_key_gui_base_url_model_and_reads_live_saved(
    make_window, cred_store, monkeypatch
):
    calls = _fake_connection(monkeypatch)
    window = make_window()
    window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
    window.model_edit.setText("my-test-model")
    window.base_url_edit.setText("http://127.0.0.1:65530")
    key = "sk-connect-1234567890ef3a"
    window.api_key_edit.setText(key)
    assert window.test_connection() is True
    _wait_connection(window)
    assert len(calls) == 1
    assert calls[0]["base_url"] == "http://127.0.0.1:65530"
    assert calls[0]["model"] == "my-test-model"
    assert calls[0]["api_key"] == key
    assert calls[0]["key_source"] == connection_test.SOURCE_INPUT
    assert window.api_key_test_status_label.text().startswith(connection_test.SUCCESS_MESSAGE)
    assert "Key 来源：输入框中的 Key" in window.api_key_test_status_label.text()
    assert key not in window.api_key_test_status_label.text()
    assert "Authorization" not in window.log_edit.toPlainText()
    assert key not in window.log_edit.toPlainText()
    assert "****" not in window.api_key_test_status_label.text()

    # Crucial: empty input must read the saved credential *live*, even though
    # the window had no saved key when it was created.
    saved_key = "sk-live-saved-1234567890abcd"
    cred_store["store"][api_key_store.CREDENTIAL_TARGET] = saved_key.encode("utf-16-le")
    window.api_key_edit.clear()
    _pump()
    window.base_url_edit.setText("http://127.0.0.1:65530")
    assert window.test_connection() is True
    _wait_connection(window)
    assert len(calls) == 2
    assert calls[1]["api_key"] == saved_key
    assert calls[1]["key_source"] == connection_test.SOURCE_SAVED
    assert "Key 来源：已保存的本机 Key" in window.api_key_test_status_label.text()
    assert saved_key not in window.api_key_test_status_label.text()
    # The main status reflects the live-discovered saved key with a mask.
    assert "当前已保存到本机：sk-****abcd" in window.api_key_status_label.text()
    assert window.btn_delete_saved_key.isVisible()


def test_connection_env_key_source_and_no_mask_or_key_in_log(
    make_window, monkeypatch
):
    calls = _fake_connection(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-only-1234567890wxyz")
    window = make_window()
    window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
    assert window.test_connection() is True
    _wait_connection(window)
    assert len(calls) == 1
    assert calls[0]["api_key"] == "sk-env-only-1234567890wxyz"
    assert calls[0]["key_source"] == connection_test.SOURCE_ENV
    text = window.api_key_test_status_label.text()
    assert connection_test.SUCCESS_MESSAGE in text
    assert "Key 来源：电脑环境配置" in text
    assert "sk-env" not in text
    assert "wxyz" not in text
    assert "****" not in text
    log_text = window.log_edit.toPlainText()
    assert "sk-env-only-1234567890wxyz" not in log_text
    assert "****" not in log_text
    assert "Key 来源=电脑环境配置" in log_text
    assert window.api_key_edit.text() == ""
    assert window.api_key_status_label.text() == "当前未保存"


def test_connection_uses_config_model_base_and_configured_env_when_gui_fields_empty(
    make_window, monkeypatch, tmp_path
):
    calls = _fake_connection(monkeypatch)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    custom_env = "V5_CUSTOM_API_KEY"
    monkeypatch.setenv(custom_env, "sk-custom-env-1234567890abcd")
    config = tmp_path / "custom-config.json"
    config.write_text(
        json.dumps(
            {
                "translation": {
                    "model": "config-model",
                    "base_url": "http://127.0.0.1:65531",
                    "api_key_env": custom_env,
                }
            }
        ),
        encoding="utf-8",
    )
    window = make_window()
    assert window.model_edit.text() == ""
    assert window.base_url_edit.text() == ""
    assert window.api_key_env_edit.text() == ""
    window.config_edit.setText(str(config))
    window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
    assert window.test_connection() is True
    _wait_connection(window)
    assert len(calls) == 1
    assert calls[0]["model"] == "config-model"
    assert calls[0]["base_url"] == "http://127.0.0.1:65531"
    assert calls[0]["api_key"] == "sk-custom-env-1234567890abcd"
    assert calls[0]["key_source"] == connection_test.SOURCE_ENV
    assert calls[0]["timeout_seconds"] == 60.0
    assert "Key 来源：电脑环境配置" in window.api_key_test_status_label.text()


@pytest.mark.parametrize(
    ("result", "expected_message"),
    [
        (
            connection_test.ConnectionTestResult(
                ok=False,
                code="authentication_failed",
                message=connection_test.MSG_401,
                key_source=connection_test.SOURCE_INPUT,
                http_status=401,
                method="models",
                request_path="GET /models",
            ),
            connection_test.MSG_401,
        ),
        (
            connection_test.ConnectionTestResult(
                ok=False,
                code="forbidden",
                message=connection_test.MSG_403,
                key_source=connection_test.SOURCE_INPUT,
                http_status=403,
                method="models",
                request_path="GET /models",
            ),
            connection_test.MSG_403,
        ),
        (
            connection_test.ConnectionTestResult(
                ok=False,
                code="insufficient_balance",
                message=connection_test.MSG_402,
                key_source=connection_test.SOURCE_INPUT,
                http_status=402,
                method="models",
                request_path="GET /models",
            ),
            connection_test.MSG_402,
        ),
        (
            connection_test.ConnectionTestResult(
                ok=False,
                code="rate_limited",
                message=connection_test.MSG_429,
                key_source=connection_test.SOURCE_INPUT,
                http_status=429,
                method="models",
                request_path="GET /models",
            ),
            connection_test.MSG_429,
        ),
        (
            connection_test.ConnectionTestResult(
                ok=False,
                code="network_error",
                message=connection_test.MSG_NETWORK,
                key_source=connection_test.SOURCE_SAVED,
                http_status=None,
                method="models",
                request_path="GET /models",
            ),
            connection_test.MSG_NETWORK,
        ),
    ],
)
def test_connection_error_results_are_player_friendly_and_no_secrets_in_log(
    make_window, monkeypatch, result, expected_message
):
    _fake_connection(monkeypatch, result_fn=lambda _kwargs: result)
    window = make_window()
    window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
    window.api_key_edit.setText("sk-error-1234567890ef3a")
    assert window.test_connection() is True
    _wait_connection(window)
    label = window.api_key_test_status_label.text()
    assert expected_message in label
    assert "Key 来源：" in label
    assert "sk-error" not in label
    assert "ef3a" not in label
    log_text = window.log_edit.toPlainText()
    assert "结果=失败" in log_text
    assert "错误类型=" + result.code in log_text
    assert "sk-error-1234567890ef3a" not in log_text
    assert "Authorization" not in log_text
    assert "****" not in log_text
    assert window.btn_run_all.isEnabled()
    assert window.btn_translate.isEnabled()
    assert window.btn_test_connection.isEnabled()


def test_connection_and_translation_are_mutually_exclusive(make_window, monkeypatch):
    release = threading.Event()
    started = threading.Event()

    def slow(**kwargs):
        started.set()
        release.wait(5)
        return connection_test.ConnectionTestResult(
            ok=True,
            code="success",
            message=connection_test.SUCCESS_MESSAGE,
            key_source=kwargs["key_source"],
            http_status=200,
            models_status=200,
            method="models",
            request_path="GET /models",
        )

    monkeypatch.setattr("gui.connection_test_worker.run_connection_test", slow)
    window = make_window()
    window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
    window.api_key_edit.setText("sk-busy-1234567890ef3a")
    assert window.test_connection() is True
    deadline = time.monotonic() + 5
    while not started.is_set() and time.monotonic() < deadline:
        QApplication.processEvents()
        QTest.qWait(10)
    assert started.is_set()
    assert window._connection_test_running is True
    assert window.btn_test_connection.isEnabled() is False
    assert window.btn_run_all.isEnabled() is False
    assert window.btn_translate.isEnabled() is False
    assert window.btn_pack.isEnabled() is False
    assert window.start_translation() is False
    assert window.start_pack() is False
    assert window.test_connection() is False
    release.set()
    _wait_connection(window)
    assert window.btn_test_connection.isEnabled() is True
    assert window.btn_run_all.isEnabled() is True
    assert window.btn_translate.isEnabled() is True

    # While a translation task is marked busy, the connection test is disabled
    # and programmatic invocation is refused.
    window._set_busy(True)
    try:
        assert window.btn_test_connection.isEnabled() is False
        assert window.test_connection() is False
    finally:
        window._set_busy(False)
    assert window.btn_test_connection.isEnabled() is True


# ---------------------------------------------------------------------------
# Env injection and child inheritance
# ---------------------------------------------------------------------------


def test_stage_specs_inject_gui_key_only_into_translate_env_not_argv_or_parent(
    make_window, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-parent-env-1234567890")
    window = make_window()
    key = "sk-stage-key-1234567890ef3a"
    window.api_key_edit.setText(key)
    values = window.collect_form_values()
    specs = {spec.stage: spec for spec in window._stage_specs(["scan", "translate", "pack"], values)}
    assert specs["translate"].env_overrides == {"DEEPSEEK_API_KEY": key}
    assert specs["scan"].env_overrides == {}
    assert specs["pack"].env_overrides == {}
    for spec in specs.values():
        joined = " ".join(spec.argv)
        assert key not in joined
        assert "sk-stage-key" not in joined
        assert "--api-key" not in spec.argv
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-parent-env-1234567890"
    assert window._saved_api_key is None
    # Clearing the input after a command was prepared cannot alter the env
    # already captured for that translate stage (running child is unaffected).
    window.api_key_edit.clear()
    assert specs["translate"].env_overrides == {"DEEPSEEK_API_KEY": key}
    window.api_key_edit.setText(key)

    # Clearing the input means: no injection and no clearing of the inherited
    # environment; the old env resolution rules continue to apply.
    window.api_key_edit.clear()
    values2 = window.collect_form_values()
    specs2 = window._stage_specs(["translate"], values2)
    assert specs2[0].env_overrides == {}
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-parent-env-1234567890"


def test_runner_env_override_only_for_child_and_empty_inherits_parent(monkeypatch, tmp_path):
    from gui.runner import StageSpec, TaskRunner

    script = tmp_path / "env_probe.py"
    payload = tmp_path / "env_result.json"
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text(json.dumps({'key': os.environ.get('DEEPSEEK_API_KEY')}), encoding='utf-8')\n"
        "print('env-ok')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-parent-inherited-123456")
    spec = StageSpec(
        stage="scan",
        argv=[sys.executable, "-u", str(script), str(payload)],
        output_dir=str(tmp_path / "out"),
        report_path=str(tmp_path / "out" / "translation_results.json"),
        env_overrides={"DEEPSEEK_API_KEY": "sk-child-override-123456"},
    )
    runner = TaskRunner([spec])
    results: list[dict] = []
    runner.task_finished.connect(results.append)
    runner.run()
    assert results and results[-1]["success"] is True
    assert json.loads(payload.read_text(encoding="utf-8"))["key"] == "sk-child-override-123456"
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-parent-inherited-123456"

    spec2 = StageSpec(
        stage="scan",
        argv=[sys.executable, "-u", str(script), str(payload)],
        output_dir=str(tmp_path / "out2"),
        report_path=str(tmp_path / "out2" / "translation_results.json"),
    )
    runner2 = TaskRunner([spec2])
    results2: list[dict] = []
    runner2.task_finished.connect(results2.append)
    runner2.run()
    assert results2 and results2[-1]["success"] is True
    assert json.loads(payload.read_text(encoding="utf-8"))["key"] == "sk-parent-inherited-123456"


def test_translation_and_pack_failure_messages_have_next_steps(make_window, tmp_path):
    window = make_window()
    root = tmp_path / "failed-output"
    root.mkdir()
    ctx: dict[str, Any] = {"values": {"translate_output": str(root)}}
    result = {
        "stages": [
            {
                "stage": "translate",
                "stderr": ["raw detail"],
                "exit_code": 1,
            }
        ]
    }
    cases = [
        ("authentication_failed", 401, connection_test.MSG_401),
        ("authentication_failed", 403, connection_test.MSG_403),
        ("insufficient_balance", 402, connection_test.MSG_402),
        ("rate_limited", 429, connection_test.MSG_429),
        ("connection_error", None, connection_test.MSG_NETWORK),
        ("timeout", None, connection_test.MSG_NETWORK),
    ]
    for code, status, expected in cases:
        (root / "failed_translations.json").write_text(
            json.dumps(
                {
                    "items": [
                        {
                            "error_code": code,
                            "http_status": status,
                            "message": "raw detail",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        assert window._failure_error_text(ctx, result, "translate") == expected
    # Missing API key from the CLI stderr maps to the action-oriented wording.
    result_missing = {
        "stages": [
            {
                "stage": "translate",
                "stderr": ["error: API_KEY_MISSING: DEEPSEEK_API_KEY is not set"],
                "exit_code": 1,
            }
        ]
    }
    (root / "failed_translations.json").unlink()
    assert (
        window._failure_error_text(ctx, result_missing, "translate")
        == connection_test.TRANSLATION_NO_KEY_MESSAGE
    )
    # Runtime pack failures prepend the player-friendly explanation and keep
    # the technical detail for diagnosis.
    pack_result = {
        "stages": [
            {
                "stage": "pack",
                "stderr": ["details: permission denied"],
                "exit_code": 1,
            }
        ]
    }
    pack_message = window._failure_error_text(ctx, pack_result, "pack")
    assert "翻译已经完成，但打包没有成功" in pack_message
    assert "请检查 Minecraft 版本、输出目录、文件占用和写入权限" in pack_message
    assert "不需要重新翻译" in pack_message
    assert "details: permission denied" in pack_message


# ---------------------------------------------------------------------------
# Q&A / security / disclaimer / handbook UI
# ---------------------------------------------------------------------------


def test_qa_dialog_structure_toc_paths_and_click_answers(qapp):
    dialog = QAHelpDialog()
    dialog.show()
    _pump(50)
    try:
        assert dialog.windowTitle() == "首次使用向导（可关闭，之后可从“使用说明”重新打开）"
        assert dialog.category_tree.topLevelItemCount() == 5
        leaves = 0
        for i in range(dialog.category_tree.topLevelItemCount()):
            leaves += dialog.category_tree.topLevelItem(i).childCount()
        assert leaves == 25
        assert "一、开始使用" in dialog.category_tree.topLevelItem(0).text(0)
        assert "五、数据与求助" in dialog.category_tree.topLevelItem(4).text(0)
        assert "共 25 题" in dialog.findChild(QLabel, "qaTocLabel").text()
        assert dialog.path_a_widget.title() == "路径 A：先试试演示"
        assert dialog.path_b_widget.title() == "路径 B：直接真实翻译"
        assert "本地演示（不联网）" in "\n".join(
            label.text() for label in dialog.path_a_widget.findChildren(type(dialog.warning_label))
        )
        assert "仅本次使用" in "\n".join(
            label.text() for label in dialog.path_b_widget.findChildren(type(dialog.warning_label))
        )
        assert dialog.warning_label.text() == qa_content.DEMO_WARNING_TEXT
        assert "不能用于游戏" in dialog.warning_label.text()
        assert "这个工具是干什么的？" in dialog.answer_browser.toPlainText()
        assert "它可以扫描 Minecraft 模组里的文字" in dialog.answer_browser.toPlainText()
        # Clicking a question in the directory updates the answer pane.
        target = dialog.category_tree.topLevelItem(2).child(2)  # Q18, interrupted
        dialog.category_tree.setCurrentItem(target)
        _pump()
        assert "中途关闭或失败会丢失进度吗？" in dialog.answer_browser.toPlainText()
        assert "刷新列表" in dialog.answer_browser.toPlainText()
        # Click on a category jumps to its first question.
        dialog.category_tree.itemClicked.emit(dialog.category_tree.topLevelItem(3), 0)
        _pump()
        assert "Q21" in dialog.answer_browser.toPlainText()
        assert "401" in dialog.answer_browser.toPlainText()
        assert "不要填写 /v1/chat/completions" in dialog.answer_browser.toPlainText()
        assert dialog.no_auto_open_checkbox.text() == "不再自动弹出"
        assert dialog.no_auto_open_checkbox.isChecked() is False
        assert dialog.close_button.isVisible()
    finally:
        dialog.close()


def test_qa_dialog_no_auto_open_checkbox_persists_only_ui_state(qapp, tmp_path):
    dialog = QAHelpDialog()
    assert not dialog.no_auto_open_checkbox.isChecked()
    dialog.no_auto_open_checkbox.setChecked(True)
    state_path = app_paths.ui_state_path()
    assert state_path.is_file()
    assert json.loads(state_path.read_text(encoding="utf-8")) == {"qa_auto_open": False}
    assert app_paths.load_ui_state() == {"qa_auto_open": False}
    assert not (app_paths.data_root() / "config" / "config.json").exists()
    dialog.no_auto_open_checkbox.setChecked(False)
    assert json.loads(state_path.read_text(encoding="utf-8")) == {"qa_auto_open": True}
    dialog.close()
    app_paths.save_ui_state({"qa_auto_open": False})
    reopened = QAHelpDialog()
    assert reopened.no_auto_open_checkbox.isChecked() is True
    reopened.close()


def test_first_run_auto_opens_guide_opt_out_and_manual_reopen(
    qapp, monkeypatch, tmp_path
):
    opened: list[dict[str, Any]] = []

    class FakeGuide:
        def __init__(self) -> None:
            opened.append({})

        def exec(self) -> int:
            return 0

    window = MainWindow(auto_open_guide=True)
    window.guide_dialog_factory = lambda _parent: FakeGuide()
    window.show()
    _pump(80)
    assert len(opened) == 1
    assert window._last_guide_dialog is not None
    window.close()
    window.deleteLater()
    _pump()

    # Opt out: a new window must not auto-open, but the visible button still
    # reopens the guide.
    app_paths.save_ui_state({"qa_auto_open": False})
    window2 = MainWindow(auto_open_guide=True)
    window2.guide_dialog_factory = lambda _parent: FakeGuide()
    window2.show()
    _pump(80)
    assert len(opened) == 1
    window2.btn_help_guide.click()
    _pump(20)
    assert len(opened) == 2
    assert window2._last_guide_dialog is not None
    window2.close()
    window2.deleteLater()
    _pump()


def test_main_gui_normal_start_requests_first_run_guide(monkeypatch):
    import gui.main_window as mw
    import main_gui

    captured: dict[str, Any] = {}

    class FakeWindow:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def show(self):
            captured["shown"] = True

    class FakeApp:
        def exec(self):
            return 7

    monkeypatch.setattr(mw, "MainWindow", FakeWindow)
    assert main_gui._run_normal_gui(FakeApp(), {"notices": ["n"]}) == 7
    assert captured["auto_open_guide"] is True
    assert captured["shown"] is True


def test_gui_startup_creates_txt_handbook_only_when_missing(make_window):
    window = make_window()
    path = app_paths.data_root() / "使用说明.txt"
    assert path.is_file()
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert raw.count(b"\r\n") == raw.count(b"\n")
    text = raw.decode("utf-8-sig")
    assert qa_content.handbook_question_count_from_text(text) == 25
    assert "【目录】" in text

    custom = "玩家自定义的说明——不要覆盖".encode("utf-8")
    path.write_bytes(custom)
    _ = make_window()
    assert path.read_bytes() == custom

    path.unlink()
    _ = make_window()
    assert path.is_file()
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert "【目录】" in path.read_text(encoding="utf-8-sig")


def test_security_and_disclaimer_dialogs_and_main_entries(make_window):
    security = SecurityInfoDialog()
    security.show()
    _pump(30)
    try:
        text = security.plain_text()
        assert "不会主动把 API Key" in text
        assert "发送到你填写的 API 服务地址" in text
        assert "第三方兼容接口" in text
        assert "Credential Manager" in text
        assert "Authorization" in text
        assert "不要发送完整 API Key" in text or "不要在聊天" in text
        assert "不提供官方账号、额度、代理、代充或付费翻译服务" in text
        assert len(qa_content.SECURITY_NOTES) >= 7
    finally:
        security.close()

    disclaimer = DisclaimerDialog()
    disclaimer.show()
    _pump(30)
    try:
        assert disclaimer.short_label.text() == qa_content.DISCLAIMER_SHORT
        full = disclaimer.plain_text()
        assert "按“现状”和“现有可用”基础提供" in full
        assert "法律强制性规定" in full
        assert "任何损失均不负责" not in full
        assert disclaimer.full_text.isReadOnly()
    finally:
        disclaimer.close()

    window = make_window()
    sec_calls: list[int] = []
    disc_calls: list[int] = []

    class FakeInfo:
        def exec(self):
            sec_calls.append(1)
            return 0

    class FakeDisclaimer:
        def exec(self):
            disc_calls.append(1)
            return 0

    window.security_dialog_factory = lambda _parent: FakeInfo()
    window.disclaimer_dialog_factory = lambda _parent: FakeDisclaimer()
    window.btn_help_security.click()
    window.btn_help_disclaimer.click()
    _pump()
    assert sec_calls == [1]
    assert disc_calls == [1]
    assert window.btn_help_security.isVisible()
    assert window.btn_help_disclaimer.isVisible()
    assert window.gentle_disclaimer_label.text() == qa_content.DISCLAIMER_SHORT


# ---------------------------------------------------------------------------
# Demo/real isolation, cache separation, markers and real local API request
# ---------------------------------------------------------------------------


class _LocalAPIServer:
    """Minimal loopback DeepSeek-compatible /chat/completions server."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.auth_headers: list[str] = []
        self.paths: list[str] = []
        self.get_paths: list[str] = []
        self.get_auth_headers: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - stdlib callback name
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw)
                owner.bodies.append(body)
                owner.auth_headers.append(self.headers.get("Authorization", ""))
                owner.paths.append(self.path)
                payload = json.loads(body["messages"][1]["content"])
                translations = [
                    {
                        "index": item["index"],
                        "key": item["key"],
                        "translated_text": "真实译文 " + item["source_text"],
                    }
                    for item in payload["items"]
                ]
                response = {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(
                                    {"translations": translations}, ensure_ascii=False
                                ),
                            },
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                    },
                }
                encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self):  # noqa: N802 - stdlib callback name
                owner.get_paths.append(self.path)
                owner.get_auth_headers.append(self.headers.get("Authorization", ""))
                if self.path == "/models":
                    encoded = json.dumps(
                        {"object": "list", "data": [{"id": "deepseek-flash"}]}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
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


def test_demo_and_real_results_are_isolated_and_switch_forces_real_translation(
    make_window, cred_store, monkeypatch, tmp_path
):
    jar = _make_mod_jar(tmp_path / "mods" / "v5probe.jar")
    server = _LocalAPIServer()
    window = make_window()
    try:
        data = app_paths.data_root()
        real_translations = data / "translations"
        real_cache = data / "cache" / "translation_cache.json"
        demo_cache = app_paths.demo_cache_file()

        # --- Demo/mock first: one-click scan/translate/pack ------------------
        window.import_paths([str(jar)])
        window.mc_version_edit.setText("1.20.1")
        assert window.start_translation(one_click=True) is True
        demo_result = _wait_idle(window)
        assert demo_result["success"] is True
        assert demo_marker_active(real_translations) is True
        assert real_marker_active(real_translations) is False
        assert demo_cache.is_file()
        # The real cache file must not exist and contain no mock entries.
        assert not real_cache.exists()
        demo_draft = json.loads(
            (real_translations / "translated" / "v5probe" / "zh_cn.json").read_text(
                encoding="utf-8"
            )
        )
        assert all(value.startswith("[ZH_CN] ") for value in demo_draft.values())
        assert (data / "output" / "mc-lang-pack.zip").is_file()

        # --- Switch to real DeepSeek: demo results are NOT considered done --
        window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
        _pump()
        assert window.stage_label.text() != "当前状态：全部完成"
        assert window.last_result is None
        assert window.backend_warning_label.isVisible()
        assert window.backend_warning_label.text() == DEMO_RESULTS_NEED_REAL
        assert window.start_pack() is False
        assert DEMO_PACK_BLOCK_MESSAGE in window.error_text()

        # No key yet, but base URL/local server + GUI key make this a real run.
        window.base_url_edit.setText(server.base_url)
        key = "sk-v5-gui-key-1234567890ef3a"
        window.api_key_edit.setText(key)
        assert os.environ.get("DEEPSEEK_API_KEY") is None
        assert window.start_translation(one_click=False) is True
        real_result = _wait_idle(window)
        assert real_result["success"] is True
        assert len(server.bodies) >= 1  # a real HTTP request replaced placeholders
        assert server.paths[0] == "/chat/completions"
        assert server.auth_headers[0] == f"Bearer {key}"
        assert os.environ.get("DEEPSEEK_API_KEY") is None
        assert window.log_file_path.read_text(encoding="utf-8").count(key) == 0

        results = json.loads(
            (real_translations / "translation_results.json").read_text(encoding="utf-8")
        )
        assert results["backend"] == "deepseek"
        assert results["summary"]["translated"] == 2
        assert results["summary"]["cached"] == 0  # mock cache was NOT reused
        real_draft = json.loads(
            (real_translations / "translated" / "v5probe" / "zh_cn.json").read_text(
                encoding="utf-8"
            )
        )
        assert all("真实译文" in value for value in real_draft.values())

        # Demo marker cleared, real marker written; real cache has deepseek
        # entries and is a different file from the demo cache.
        assert demo_marker_active(real_translations) is False
        assert real_marker_active(real_translations) is True
        assert real_cache.is_file()
        real_cache_payload = json.loads(real_cache.read_text(encoding="utf-8"))
        assert real_cache_payload["backend"] == "deepseek"
        assert len(real_cache_payload["entries"]) == 2
        demo_cache_payload = json.loads(demo_cache.read_text(encoding="utf-8"))
        assert "backend" not in demo_cache_payload
        assert set(demo_cache_payload["entries"]).isdisjoint(
            set(real_cache_payload["entries"])
        )
        assert str(real_cache) != str(demo_cache)
        assert not window.api_key_scope_container.isVisible() or window.session_scope_radio.isChecked()

        # The session-only GUI key did not enter the credential store, config,
        # logs, reports, cache, manifest, ZIP or any other data file.
        assert cred_store["store"] == {}
        config_path = data / "config" / "config.json"
        if config_path.exists():
            assert key not in config_path.read_text(encoding="utf-8")
        for path in data.rglob("*"):
            if not path.is_file():
                continue
            raw = path.read_bytes()
            assert key.encode("utf-8") not in raw, f"key leaked into {path}"
        # Also confirm the full key is not in error/status/log text.
        assert key not in window.error_text()
        assert key not in window.log_edit.toPlainText()
        assert window.api_key_status_label.text() == "当前仅本次使用"

        # --- Switch back to demo: real results get their own protected space -
        window.backend_combo.setCurrentIndex(window.backend_combo.findData("mock"))
        _pump()
        assert window._is_demo_workspace() is True
        assert Path(window.translate_output_edit.text()) == app_paths.demo_translations_dir()
        assert Path(window.pack_output_edit.text()) == app_paths.demo_output_dir()
        # Real drafts/results/markers are untouched and still visible on disk.
        assert real_marker_active(real_translations) is True
        assert json.loads(
            (real_translations / "translated" / "v5probe" / "zh_cn.json").read_text(
                encoding="utf-8"
            )
        ) == real_draft
        assert demo_cache.is_file()

        # Switching back to DeepSeek restores the real workspace/list.
        window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
        _pump()
        assert window._is_demo_workspace() is False
        assert Path(window.translate_output_edit.text()) == real_translations
        assert Path(window.pack_output_edit.text()) == data / "output"
    finally:
        window.close()
        server.close()


def test_connection_button_real_loopback_models_success(make_window):
    """Exercise the real GUI worker + real HTTP request against loopback."""

    server = _LocalAPIServer()
    window = make_window()
    try:
        window.backend_combo.setCurrentIndex(window.backend_combo.findData("deepseek"))
        window.base_url_edit.setText(server.base_url)
        key = "sk-loopback-1234567890ef3a"
        window.api_key_edit.setText(key)
        assert window.test_connection() is True
        _wait_connection(window)
        assert server.get_paths == ["/models"]
        assert server.get_auth_headers == [f"Bearer {key}"]
        assert server.bodies == []  # no chat fallback needed for 200 /models
        label = window.api_key_test_status_label.text()
        assert connection_test.SUCCESS_MESSAGE in label
        assert "Key 来源：输入框中的 Key" in label
        assert key not in label
        assert key not in window.log_edit.toPlainText()
        assert "****" not in window.log_edit.toPlainText()
        assert window.btn_test_connection.isEnabled() is True
        assert window.btn_run_all.isEnabled() is True
    finally:
        window.close()
        server.close()
