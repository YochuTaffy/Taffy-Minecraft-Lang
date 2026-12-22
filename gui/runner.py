"""Subprocess task runner for the PySide6 GUI.

The GUI only launches the existing CLI via ``subprocess.Popen``.  stdout and
stderr are consumed by two independent reader threads, while a cooperative
``threading.Event`` stops the active process (terminate -> wait -> kill) and
prevents later stages from starting.
"""

from __future__ import annotations

import json
import locale
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Mapping

from PySide6.QtCore import QThread, Signal

from src.app_paths import app_root, data_root, redact_personal_paths


ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_AUTH_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)([^\s,;]+)"
)
_API_KEY_RE = re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)([^\s,;]+)")
_SK_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{8,}")
_SECRET_ENV_MARKERS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD")

TERMINATE_GRACE_SECONDS = 1.2
KILL_WAIT_SECONDS = 0.8
READER_JOIN_SECONDS = 1.0
POLL_SECONDS = 0.03


def strip_ansi(text: str) -> str:
    """Remove ANSI SGR/CSI escape sequences before displaying child output."""

    return ANSI_ESCAPE_RE.sub("", text or "")


def decode_process_line(raw: bytes | str) -> str:
    """Decode a child-process line, tolerating the frozen CLI's code page.

    Source-mode ``main.py`` is started with ``-u`` and UTF-8 environment
    variables, while the already-built frozen CLI may write using the Windows
    preferred code page.  Prefer UTF-8 and fall back to that code page / GBK
    instead of turning Chinese paths into replacement characters.
    """

    if isinstance(raw, str):
        return raw
    candidates = ["utf-8"]
    preferred = locale.getpreferredencoding(False)
    if preferred and preferred.lower() not in {"utf-8", "utf8"}:
        candidates.append(preferred)
    candidates.extend(["gb18030", "gbk"])
    for encoding in dict.fromkeys(candidates):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def redact_sensitive(text: str, environ: Mapping[str, str] | None = None) -> str:
    """Mask API-key-like values in any line that may reach the GUI log."""

    result = strip_ansi(text)
    env = os.environ if environ is None else environ
    for name, value in env.items():
        upper = str(name).upper()
        if any(marker in upper for marker in _SECRET_ENV_MARKERS):
            if isinstance(value, str) and len(value) >= 6:
                result = result.replace(value, "***")
    result = _AUTH_RE.sub(r"\1***", result)
    result = _API_KEY_RE.sub(r"\1***", result)
    result = _SK_RE.sub("sk-***", result)
    return redact_personal_paths(result)


def _quote_arg(arg: str) -> str:
    if arg == "" or any(ch.isspace() or ch in '&|<>()^%' for ch in arg):
        return '"' + arg.replace('"', '\\"') + '"'
    return arg


def format_command(argv: list[str]) -> str:
    """Render a safe command echo (API-key-like values are masked)."""

    return redact_sensitive(" ".join(_quote_arg(str(arg)) for arg in argv))


@dataclass
class StageSpec:
    stage: str
    argv: list[str]
    output_dir: str
    report_path: str
    zip_path: str | None = None
    dry_run: bool = False
    cwd: str | None = None
    # Per-stage environment overrides (currently only a GUI-entered API key
    # for the translate stage).  These are merged into a child-only copy of
    # os.environ in TaskRunner; the GUI process environment is never changed.
    env_overrides: dict[str, str] = field(default_factory=dict)


def _summary_from_report(stage: str, report_path: str) -> tuple[dict[str, Any], list[str], Any]:
    path = Path(report_path)
    if not path.is_file():
        return {}, [f"未找到 {stage} 阶段报告：{path}"], None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, [f"无法读取 {stage} 阶段报告 {path.name}：{exc}"], None
    summary = data.get("summary") if isinstance(data, dict) else None
    if not isinstance(summary, dict):
        return {}, [f"{stage} 阶段报告缺少 summary 字段"], data

    metrics: dict[str, Any] = {}
    if stage == "scan":
        jars = summary.get("jar_count")
        failed_jars = summary.get("failed_jar_count")
        metrics = {
            "jars_total": jars,
            "jars_successful": (
                (jars - failed_jars)
                if isinstance(jars, int) and isinstance(failed_jars, int)
                else None
            ),
            "failed": failed_jars if isinstance(failed_jars, int) else 0,
            "skipped": 0,
            "cached": 0,
            "language_files": summary.get("language_file_count"),
        }
    elif stage == "translate":
        metrics = {
            "total_items": summary.get("total_items"),
            "translated": summary.get("translated", 0),
            "cached": summary.get("cached", 0),
            "failed": summary.get("failed", 0),
            "skipped": summary.get("skipped", 0),
            "validation_errors": summary.get("validation_errors", 0),
            "validation_warnings": summary.get("validation_warnings", 0),
        }
    elif stage == "pack":
        metrics = {
            "successful_keys": summary.get("successful_keys", 0),
            "failed_keys": summary.get("failed_keys", 0),
            "skipped_keys": summary.get("skipped_keys", 0),
            "review_items": summary.get("review_items", 0),
            "cached": None,
            "files_written": summary.get("files_written", 0),
            "files_backed_up": summary.get("files_backed_up", 0),
        }
        for key in ("zip_path", "zip_sha256", "zip_size_bytes"):
            if data.get(key) is not None:
                metrics[key] = data[key]
    return metrics, [], data


class TaskRunner(QThread):
    """Run one or more CLI stages sequentially, with cooperative cancellation."""

    stage_started = Signal(str)
    stage_output = Signal(str, str, str)
    stage_warning = Signal(str)
    stage_completed = Signal(str, int, object)
    task_finished = Signal(object)

    def __init__(self, specs: list[StageSpec], parent: Any = None) -> None:
        super().__init__(parent)
        self.specs = list(specs)
        self._cancel_event = threading.Event()
        self._pids: list[int] = []

    def cancel(self) -> None:
        """Thread-safe cancellation request; checked by the worker loop."""

        self._cancel_event.set()

    def cancel_requested(self) -> bool:
        return self._cancel_event.is_set()

    def _drain_queue(self, queue: Queue, stderr_lines: list[str]) -> None:
        while True:
            try:
                stage, stream, text = queue.get_nowait()
            except Empty:
                return
            if text is None:
                continue
            clean = redact_sensitive(text)
            if stream == "stderr":
                stderr_lines.append(clean)
            self.stage_output.emit(stage, stream, clean)

    @staticmethod
    def _reader(
        stream: Any, stage: str, stream_name: str, queue: Queue
    ) -> None:
        try:
            while True:
                raw = stream.readline()
                if not raw:
                    break
                if isinstance(raw, bytes):
                    line = decode_process_line(raw)
                else:
                    line = str(raw)
                queue.put((stage, stream_name, line.rstrip("\r\n")))
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass
            queue.put((stage, stream_name, None))

    def _stop_process(
        self,
        process: subprocess.Popen,
        queue: Queue,
        stderr_lines: list[str],
    ) -> None:
        """Cooperative cancel: terminate, wait, then kill if still alive."""

        try:
            process.terminate()
        except OSError:
            pass
        deadline = time.monotonic() + TERMINATE_GRACE_SECONDS
        while process.poll() is None and time.monotonic() < deadline:
            self._drain_queue(queue, stderr_lines)
            time.sleep(POLL_SECONDS)
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=KILL_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        self._drain_queue(queue, stderr_lines)

    def run(self) -> None:  # noqa: C901 - explicit stage/process state is clearer here
        started_at = datetime.now().astimezone().isoformat(timespec="seconds")
        started_monotonic = time.monotonic()
        stage_results: list[dict[str, Any]] = []
        warnings: list[str] = []
        failed_stage: str | None = None
        error_message: str | None = None
        cancelled = False
        self._pids = []
        output_dirs: dict[str, str] = {}
        report_paths: dict[str, str] = {}
        zip_path: str | None = None
        report_path: str | None = None

        for spec in self.specs:
            output_dirs[spec.stage] = spec.output_dir
            report_paths[spec.stage] = spec.report_path
            if spec.stage == "pack":
                zip_path = spec.zip_path
                report_path = spec.report_path

            if self._cancel_event.is_set():
                cancelled = True
                break

            self.stage_started.emit(spec.stage)
            self.stage_output.emit(spec.stage, "meta", f"[命令] {format_command(spec.argv)}")
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            # The bundled one-file CLI (and source-mode main.py in tests) must
            # use the exact data root the GUI resolved.  In test environments
            # this is MC_LANG_PACKER_TEST_DATA_ROOT; the child sees it as the
            # explicit MC_LANG_PACKER_DATA_ROOT.
            env["MC_LANG_PACKER_DATA_ROOT"] = str(data_root())
            if spec.env_overrides:
                env.update(spec.env_overrides)
            run_cwd = spec.cwd or str(app_root())
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            )
            queue: Queue = Queue()
            stderr_lines: list[str] = []
            readers: list[threading.Thread] = []
            try:
                process = subprocess.Popen(
                    spec.argv,
                    # On Windows a DEVNULL stdin can still make
                    # sys.stdin.isatty() return True, which would let an
                    # interactive getpass prompt block forever.  A closed pipe
                    # reports non-interactive and yields EOF instead.
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    env=env,
                    cwd=run_cwd,
                    creationflags=creationflags,
                )
            except OSError as exc:
                failed_stage = spec.stage
                error_message = f"无法启动 {spec.stage} 子进程：{exc}"
                stage_results.append(
                    {
                        "stage": spec.stage,
                        "exit_code": None,
                        "cancelled": False,
                        "dry_run": spec.dry_run,
                        "output_dir": spec.output_dir,
                        "report_path": spec.report_path,
                        "zip_path": spec.zip_path,
                        "stderr": [],
                        "metrics": {},
                        "warnings": [],
                    }
                )
                self.stage_completed.emit(spec.stage, -1, stage_results[-1])
                break

            self._pids.append(process.pid)
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except (OSError, ValueError):
                pass
            for stream, stream_name in (
                (process.stdout, "stdout"),
                (process.stderr, "stderr"),
            ):
                reader = threading.Thread(
                    target=self._reader,
                    args=(stream, spec.stage, stream_name, queue),
                    name=f"mc-lang-packer-{spec.stage}-{stream_name}-reader",
                    daemon=True,
                )
                reader.start()
                readers.append(reader)

            cancelled_during_stage = False
            while True:
                return_code = process.poll()
                self._drain_queue(queue, stderr_lines)
                if self._cancel_event.is_set():
                    cancelled_during_stage = True
                    break
                if return_code is not None:
                    break
                time.sleep(POLL_SECONDS)

            if cancelled_during_stage:
                self._stop_process(process, queue, stderr_lines)
                cancelled = True
                reader_deadline = time.monotonic() + READER_JOIN_SECONDS
                for reader in readers:
                    remaining = max(0.0, reader_deadline - time.monotonic())
                    reader.join(timeout=remaining)
                self._drain_queue(queue, stderr_lines)
                if any(reader.is_alive() for reader in readers):
                    for stream in (process.stdout, process.stderr):
                        try:
                            stream.close()
                        except (OSError, ValueError):
                            pass
                    for reader in readers:
                        reader.join(timeout=READER_JOIN_SECONDS / 2)
                    self._drain_queue(queue, stderr_lines)
            else:
                # Give the reader threads a bounded time to drain the final
                # bytes after the process exits; never block the GUI thread.
                reader_deadline = time.monotonic() + READER_JOIN_SECONDS * 2
                for reader in readers:
                    remaining = max(0.0, reader_deadline - time.monotonic())
                    reader.join(timeout=remaining)
                self._drain_queue(queue, stderr_lines)
                if any(reader.is_alive() for reader in readers):
                    for stream in (process.stdout, process.stderr):
                        try:
                            stream.close()
                        except (OSError, ValueError):
                            pass
                    for reader in readers:
                        reader.join(timeout=READER_JOIN_SECONDS)
                    self._drain_queue(queue, stderr_lines)

            return_code = process.poll()
            if return_code is None:
                return_code = -1
            stage_result: dict[str, Any] = {
                "stage": spec.stage,
                "exit_code": return_code,
                "cancelled": cancelled_during_stage,
                "dry_run": spec.dry_run,
                "data_root": env.get("MC_LANG_PACKER_DATA_ROOT"),
                "output_dir": spec.output_dir,
                "report_path": spec.report_path,
                "report_exists": Path(spec.report_path).is_file(),
                "zip_path": spec.zip_path,
                "stderr": list(stderr_lines),
                "metrics": {},
                "warnings": [],
            }
            if cancelled_during_stage:
                stage_result["warnings"].append("任务已取消，当前阶段子进程已终止。")
                warnings.extend(stage_result["warnings"])
                stage_results.append(stage_result)
                self.stage_completed.emit(spec.stage, return_code, stage_result)
                break

            if return_code != 0:
                failed_stage = spec.stage
                stderr_tail = "\n".join(stderr_lines[-80:]).strip()
                error_message = (
                    f"{spec.stage} 阶段失败（退出码 {return_code}）。"
                    f"\n报告路径：{spec.report_path}"
                )
                if stderr_tail:
                    error_message += f"\nstderr:\n{stderr_tail}"
                stage_result["error"] = error_message
                stage_results.append(stage_result)
                self.stage_completed.emit(spec.stage, return_code, stage_result)
                break

            if not spec.dry_run:
                metrics, report_warnings, _data = _summary_from_report(
                    spec.stage, spec.report_path
                )
                stage_result["metrics"] = metrics
                if report_warnings:
                    stage_result["warnings"].extend(report_warnings)
                    warnings.extend(report_warnings)
                    for item in report_warnings:
                        self.stage_warning.emit(item)
                if spec.stage == "translate":
                    try:
                        failed_count = int(metrics.get("failed") or 0)
                    except (TypeError, ValueError):
                        failed_count = 0
                    if failed_count > 0:
                        warning_text = (
                            f"存在 {failed_count} 个失败项，建议检查 failed_translations.json"
                        )
                        stage_result["warnings"].append(warning_text)
                        warnings.append(warning_text)
                        self.stage_warning.emit(warning_text)
            stage_results.append(stage_result)
            self.stage_completed.emit(spec.stage, return_code, stage_result)

        if cancelled and not warnings:
            warnings.append("任务已取消，未继续启动后续阶段。")
        success = not cancelled and failed_stage is None
        result: dict[str, Any] = {
            "success": success,
            "cancelled": cancelled,
            "failed_stage": failed_stage,
            "error": error_message,
            "stages": stage_results,
            "warnings": warnings,
            "pids": list(self._pids),
            "output_dirs": output_dirs,
            "report_paths": report_paths,
            "zip_path": zip_path,
            "report_path": report_path,
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "elapsed_seconds": round(time.monotonic() - started_monotonic, 3),
            "data_root": str(data_root()),
        }
        self.task_finished.emit(result)
