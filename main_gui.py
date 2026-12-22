"""PySide6 GUI entry point for the portable, single-file mc-lang-packer GUI.

Startup order:
1. write/overwrite the early ``%TEMP%\\mc-lang-packer-gui-startup.log`` header;
2. create QApplication;
3. initialize the sibling ``mc-lang-packer-data`` directory tree, migrate
   confirmed legacy standard locations when safe, seed ``config/config.json``
   atomically and log the result;
4. only then import/construct ``MainWindow``.

Any failure before step 4 is written to the early startup log, shown through
``QMessageBox.critical`` (when Qt is available) and returns exit code 1 without
entering the main window.  All scan/translate/pack work still goes through the
bundled ``main.py`` CLI in subprocesses; this file contains no business logic.

For build/portable acceptance only, ``--portable-smoke-run JAR`` plus
``--portable-smoke-result FILE`` (and optional ``--portable-smoke-cancel``)
drives the real window + real bundled CLI with a short self-check and writes a
machine-readable result.  Normal user launches never use these flags.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from src import app_paths


def _timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _startup_header() -> str:
    exe_name = ""
    try:
        exe_name = Path(sys.executable).name
    except Exception:
        exe_name = "?"
    return (
        f"[{_timestamp()}] mc-lang-packer GUI 启动\n"
        f"python={sys.version.split()[0]}\n"
        f"frozen={app_paths.is_frozen()}\n"
        f"platform={platform.platform()}\n"
        f"executable_name={exe_name}\n"
    )


def _log_startup_failure(exc: BaseException) -> None:
    """Record exception type/message/stack only (never env/keys/argv)."""

    detail = (
        f"[{_timestamp()}] 启动失败\n"
        f"type={type(exc).__name__}\n"
        f"message={exc}\n"
        f"traceback:\n{traceback.format_exc()}\n"
    )
    try:
        app_paths.append_startup_log(detail)
    except Exception:
        pass
    # If the data dir already exists, also keep the failure in its logs dir.
    try:
        app_paths.append_data_log("startup.log", detail)
    except Exception:
        pass


def _show_startup_critical(message: str) -> None:
    """Show QMessageBox.critical; fall back to stderr if Qt itself failed."""

    try:
        from PySide6.QtWidgets import QMessageBox

        QMessageBox.critical(None, "mc-lang-packer 启动失败", message)
    except Exception:
        try:
            print(message, file=sys.stderr)
        except Exception:
            pass


def _create_application():
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    existing = QApplication.instance()
    app = existing if existing is not None else QApplication(list(sys.argv[:1]))
    # Set the application-level icon immediately after QApplication exists and
    # before any main window/dialog is created.  Taskbar, Alt+Tab, dialogs and
    # the Q&A window inherit this icon; the title text itself is unchanged.
    app.setWindowIcon(QIcon(str(app_paths.resource_path("assets/app.ico"))))
    return app


def _run_normal_gui(app: Any, bootstrap: dict[str, Any]) -> int:
    from gui.main_window import MainWindow

    window = MainWindow(
        startup_notices=bootstrap.get("notices", []),
        auto_open_guide=True,
    )
    window.show()
    return int(app.exec())


def _parse_smoke_args(argv: Sequence[str]):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--portable-smoke-run", default=None)
    parser.add_argument("--portable-smoke-result", default=None)
    parser.add_argument("--portable-smoke-cancel", action="store_true")
    parser.add_argument(
        "--v5-ui-acceptance-dir",
        default=None,
        help="Run the v5 UI acceptance tour and write screenshots/evidence here.",
    )
    args, _unknown = parser.parse_known_args(list(argv))
    return args


def _run_portable_smoke(
    app: Any,
    bootstrap: dict[str, Any],
    smoke: argparse.Namespace,
    argv: Sequence[str],
) -> int:
    """Drive a real GUI + real bundled-CLI self-check for build evidence."""

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from gui.main_window import MainWindow
    from gui.runner import redact_sensitive
    from gui.translation_manifest import load_manifest
    from src.task_isolation import demo_marker_active, real_marker_active

    root = Path(bootstrap["data_root"])
    jar = Path(str(smoke.portable_smoke_run)).expanduser().resolve()
    result_path = (
        Path(str(smoke.portable_smoke_result)).expanduser().resolve()
        if smoke.portable_smoke_result
        else root / "logs" / "portable-smoke-result.json"
    )
    cancel_mode = bool(smoke.portable_smoke_cancel)
    state: dict[str, Any] = {
        "started": False,
        "cancel_requested": False,
        "timed_out": False,
        "started_at": time.monotonic(),
        "finished": False,
    }
    window = MainWindow(startup_notices=bootstrap.get("notices", []))
    window.backend_combo.setCurrentIndex(max(0, window.backend_combo.findData("mock")))
    window.mc_version_edit.setText("1.20.1")
    window.pack_name_edit.setText("便携验收包")
    window.show()

    def write_result(exit_code: int) -> None:
        if state["finished"]:
            return
        state["finished"] = True
        last: dict[str, Any] = dict(window.last_result or {})
        translations = root / "translations"
        output = root / "output"
        manifest_entries: list[dict[str, Any]] = []
        try:
            manifest = load_manifest(translations, sync=False)
            if manifest:
                manifest_entries = [
                    {
                        key: item.get(key)
                        for key in (
                            "file_id",
                            "mod_id",
                            "display_name",
                            "display_name_source",
                            "display_name_confidence",
                            "filename_name_candidate",
                            "filename_name_raw",
                            "filename_name_confirmed",
                            "readable_file",
                            "previous_readable_file",
                            "archived_readable_file",
                            "status",
                        )
                    }
                    for item in manifest.get("entries", [])
                ]
        except Exception:
            manifest_entries = []
        stages = []
        for item in last.get("stages", []):
            if isinstance(item, dict):
                stages.append(
                    {
                        "stage": item.get("stage"),
                        "exit_code": item.get("exit_code"),
                        "cancelled": item.get("cancelled"),
                        "dry_run": item.get("dry_run"),
                        "data_root": item.get("data_root"),
                    }
                )
        log_text = window.log_edit.toPlainText()
        handbook_path = root / "使用说明.txt"
        handbook_exists = handbook_path.is_file()
        handbook_info: dict[str, Any] = {
            "path": str(handbook_path),
            "exists": handbook_exists,
        }
        if handbook_exists:
            try:
                handbook_raw = handbook_path.read_bytes()
                handbook_text = handbook_raw.decode("utf-8-sig")
                handbook_info.update(
                    {
                        "bytes": len(handbook_raw),
                        "bom": handbook_raw.startswith(b"\xef\xbb\xbf"),
                        "crlf_only": handbook_raw.count(b"\r\n")
                        == handbook_raw.count(b"\n"),
                        "crlf_count": handbook_raw.count(b"\r\n"),
                        "question_count": sum(
                            1
                            for line in handbook_text.splitlines()
                            if line.startswith("Q")
                            and ". " in line
                            and line[1 : line.find(". ")].isdigit()
                        ),
                    }
                )
            except (OSError, UnicodeDecodeError):
                pass
        temp_leftovers = []
        try:
            temp_leftovers = sorted(p.name for p in (root / "temp").iterdir())
        except OSError:
            pass
        cwd_path = Path(os.getcwd())
        payload = {
            "mode": "cancel" if cancel_mode else "one_click",
            "exit_code": exit_code,
            "started": state["started"],
            "cancel_requested": state["cancel_requested"],
            "timed_out": state["timed_out"],
            "success": last.get("success"),
            "cancelled": last.get("cancelled"),
            "failed_stage": last.get("failed_stage"),
            "error": last.get("error"),
            "warnings": last.get("warnings", []),
            "stages": stages,
            "runner_data_root": last.get("data_root"),
            "gui_data_root": str(root),
            "gui_data_root_source": bootstrap.get("data_root_source"),
            "config_path": str(root / "config" / "config.json"),
            "config_exists": (root / "config" / "config.json").is_file(),
            "config_created": bootstrap.get("config_created"),
            "migration_status": (bootstrap.get("migration") or {}).get("status"),
            "notices": bootstrap.get("notices", []),
            "translation_directory": str(translations),
            "output_directory": str(output),
            "translation_files": sorted(p.name for p in translations.iterdir())
            if translations.is_dir()
            else [],
            "output_files": sorted(p.name for p in output.iterdir())
            if output.is_dir()
            else [],
            "manifest_entries": manifest_entries,
            "cache_exists": (root / "cache" / "translation_cache.json").is_file(),
            "demo_cache_path": str(root / "demo" / "cache" / "translation_cache.json"),
            "demo_cache_exists": (root / "demo" / "cache" / "translation_cache.json").is_file(),
            "demo_marker_active": demo_marker_active(translations),
            "real_marker_active": real_marker_active(translations),
            "handbook": handbook_info,
            "credential_store_available": window._credential_available,
            "api_key_status_text": window.api_key_status_label.text(),
            "gui_log_exists": (root / "logs" / "gui.log").is_file(),
            "startup_log_exists": (root / "logs" / "startup.log").is_file(),
            "temp_leftovers": temp_leftovers,
            "cwd": str(cwd_path),
            "cwd_unexpected_data_dir": (cwd_path / "mc-lang-packer-data").exists(),
            "log_contains_cli_command": "[命令]" in log_text,
            "cli_command_lines": [
                line for line in log_text.splitlines() if line.startswith("[命令]")
            ][:8],
            "log_tail": redact_sensitive(log_text)[-5000:],
            "zip_path": last.get("zip_path"),
            "zip_exists": bool(last.get("zip_path") and Path(str(last["zip_path"])).is_file()),
            "pack_report_path": last.get("pack_report_path"),
            "pack_report_exists": bool(
                last.get("pack_report_path")
                and Path(str(last["pack_report_path"])).is_file()
            ),
            "manifest_path": last.get("manifest_path"),
            "manifest_exists": bool(
                last.get("manifest_path")
                and Path(str(last["manifest_path"])).is_file()
            ),
            "data_root_subdirs": sorted(p.name for p in root.iterdir() if p.is_dir())
            if root.is_dir()
            else [],
            "elapsed_seconds": round(time.monotonic() - state["started_at"], 3),
        }
        try:
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        try:
            window.close()
        except Exception:
            pass
        QApplication.processEvents()
        app.exit(int(exit_code))

    def finish_if_done() -> None:
        if window.task_running:
            return
        if window.last_result is None:
            return
        last = window.last_result
        if cancel_mode:
            ok = bool(last.get("cancelled")) and not bool(state["timed_out"])
        else:
            ok = bool(last.get("success")) and not bool(state["timed_out"])
        write_result(0 if ok else 1)

    def poll() -> None:
        if state["finished"]:
            return
        if time.monotonic() - state["started_at"] > 240:
            state["timed_out"] = True
            try:
                window.cancel_task()
            except Exception:
                pass
        if state["timed_out"] and not window.task_running:
            write_result(1)
            return
        finish_if_done()
        if not state["finished"]:
            QTimer.singleShot(100, poll)

    def request_cancel() -> None:
        try:
            state["cancel_requested"] = bool(window.cancel_task())
        except Exception:
            state["cancel_requested"] = False

    def begin() -> None:
        try:
            window.import_paths([str(jar)])
            if cancel_mode:
                state["started"] = bool(window.start_translation(False))
                # Let the first CLI stage actually launch, then request cancel.
                QTimer.singleShot(80, request_cancel)
            else:
                state["started"] = bool(window.start_translation(True))
            if not state["started"]:
                write_result(1)
                return
            QTimer.singleShot(100, poll)
        except Exception:
            _log_startup_failure(sys.exc_info()[1] or RuntimeError("smoke error"))
            write_result(1)

    QTimer.singleShot(0, begin)
    code = int(app.exec())
    if not state["finished"]:
        try:
            result_path.write_text(
                json.dumps(
                    {
                        "mode": "cancel" if cancel_mode else "one_click",
                        "exit_code": code,
                        "error": "smoke test exited without result",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
    return code


def main(argv: Sequence[str] | None = None) -> int:
    """Start the portable GUI; return 1 on any early bootstrap failure."""

    args = list(sys.argv[1:] if argv is None else argv)
    try:
        app_paths.write_startup_log(_startup_header(), overwrite=True)
    except Exception:
        pass

    app: Any = None
    try:
        app = _create_application()
    except Exception as exc:
        _log_startup_failure(exc)
        try:
            print(
                "无法启动 mc-lang-packer GUI（PySide6/Qt 初始化失败）："
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
        except Exception:
            pass
        return 1

    try:
        bootstrap = app_paths.initialize_portable_environment()
    except Exception as exc:
        _log_startup_failure(exc)
        message = (
            "无法在 EXE 同级创建 mc-lang-packer-data，或便携数据目录初始化失败：\n\n"
            f"{exc}\n\n"
            "请将 Taffy Minecraft Lang.exe 移动到可写目录（例如 D:\\mc-lang-packer\\，"
            "不要放在 C:\\Program Files、C:\\ 根目录或其他只读目录）后重试。"
        )
        _show_startup_critical(message)
        return 1

    try:
        app_paths.append_startup_log(
            f"[{_timestamp()}] 启动成功；data_root="
            f"{app_paths.redact_personal_paths(bootstrap.get('data_root', ''))}\n"
        )
        smoke = _parse_smoke_args(args)
        if smoke.v5_ui_acceptance_dir:
            from gui.v5_acceptance import run_v5_ui_acceptance

            return run_v5_ui_acceptance(
                app, bootstrap, smoke.v5_ui_acceptance_dir
            )
        if smoke.portable_smoke_run:
            return _run_portable_smoke(app, bootstrap, smoke, args)
        return _run_normal_gui(app, bootstrap)
    except Exception as exc:
        _log_startup_failure(exc)
        message = (
            "mc-lang-packer 启动失败：\n\n"
            f"{type(exc).__name__}: {exc}\n\n"
            "请检查 %TEMP%\\mc-lang-packer-gui-startup.log 与 "
            "mc-lang-packer-data\\logs 下的日志。"
        )
        _show_startup_critical(message)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
