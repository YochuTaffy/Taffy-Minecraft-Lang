"""Pure helpers mapping GUI form values to existing ``main.py`` CLI arguments.

No scan/translate/pack business logic lives here.  The mapping only mirrors
the argparse surface of ``main.py``; validation is intentionally limited to
basic form/path checks before a subprocess is started.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.app_paths import (
    app_root,
    bundled_cli_path,
    is_frozen,
    output_dir,
    translations_dir,
)

APP_ROOT = Path(__file__).resolve().parents[1]

SCAN_REPORT_FILENAME = "scan_report.json"
TRANSLATION_RESULTS_FILENAME = "translation_results.json"
PACK_REPORT_FILENAME = "pack_report.json"
PACK_ZIP_FILENAME = "mc-lang-pack.zip"
MODID_CONFIRMATION_EXIT = 3
UNABLE_TO_CONFIRM_MESSAGE = "无法确认模组 ID。请检查网络连接，或确认模组文件是否完整。"

SCAN_OUTPUT_DEFAULT = "scan-output"
TRANSLATE_OUTPUT_DEFAULT = "translate-output"
PACK_OUTPUT_DEFAULT = "pack-output"
OUTPUT_ROOT_DEFAULT = "mc-lang-packer-output"

STAGE_LABELS = {"scan": "扫描", "translate": "翻译", "pack": "打包"}


class CliNotFoundError(RuntimeError):
    """Raised when the frozen GUI cannot locate its bundled CLI executable."""


def _text(values: Mapping[str, Any], key: str) -> str:
    value = values.get(key)
    return "" if value is None else str(value).strip()


def _number(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        return format(value, "g")
    return str(value)


def _add_value(args: list[str], flag: str, value: Any) -> None:
    if value is None:
        return
    text = str(value).strip()
    if text:
        args.extend([flag, text])


def _path_exists(path: str) -> bool:
    try:
        return Path(os.path.expanduser(path)).exists()
    except OSError:
        return False


def default_output_root(input_paths: Sequence[str]) -> str:
    """Return the portable default root (kept for v3 callers).

    v4 always keeps user translations/outputs under ``mc-lang-packer-data`` so
    the location does not depend on where the input JAR happens to live.
    """

    return str(translations_dir())


def default_outputs(input_paths: Sequence[str]) -> dict[str, str]:
    translations = translations_dir()
    output = output_dir()
    scan = translations / ".mc-lang-packer" / "scan-output"
    return {
        "output_root": str(translations),
        "scan_output": str(scan),
        "scan_report": str(scan / SCAN_REPORT_FILENAME),
        "translate_output": str(translations),
        "pack_output": str(output),
    }


def resolved_scan_report(values: Mapping[str, Any]) -> str:
    explicit = _text(values, "scan_report")
    if explicit:
        return explicit
    scan_output = _text(values, "scan_output")
    if not scan_output:
        return ""
    return str(Path(scan_output) / SCAN_REPORT_FILENAME)


def _resolve_pack_modids(value: Any) -> list[str]:
    return [
        part.strip()
        for part in re.split(r"[,;]", str(value or ""))
        if part.strip()
    ]


def build_cli_arguments(stage: str, values: Mapping[str, Any]) -> list[str]:
    """Map collected form values to arguments *after* the Python/main.py prefix."""

    if stage == "scan":
        paths = values.get("scan_input_paths") or values.get("input_paths", [])
        args = ["scan", *[str(p) for p in paths]]
        _add_value(args, "--output", _text(values, "scan_output"))
        _add_value(args, "--max-depth", _number(values.get("max_depth", 0)))
        if values.get("auto_modid", True):
            args.append("--auto-modid")
        _add_value(args, "--mc-version", _text(values, "mc_version"))
        if values.get("keep_modid_downloads"):
            args.append("--keep-modid-downloads")
        _add_value(args, "--modid-selection", _text(values, "modid_selection_file"))
        _add_value(args, "--modid-download-dir", _text(values, "modid_download_dir"))
        return args

    if stage == "translate":
        scan_report = resolved_scan_report(values)
        args = [
            "translate",
            scan_report,
            "--output",
            _text(values, "translate_output"),
        ]
        _add_value(args, "--source-language", _text(values, "source_language"))
        _add_value(args, "--target-language", _text(values, "target_language"))
        _add_value(args, "--backend", _text(values, "backend"))
        _add_value(args, "--model", _text(values, "model"))
        _add_value(args, "--prompt-version", _text(values, "prompt_version"))
        _add_value(args, "--config", _text(values, "config_file"))
        _add_value(args, "--api-key-env", _text(values, "api_key_env"))
        _add_value(args, "--base-url", _text(values, "base_url"))

        for key, flag in (
            ("batch_size", "--batch-size"),
            ("max_concurrency", "--max-concurrency"),
            ("timeout_seconds", "--timeout-seconds"),
            ("max_retries", "--max-retries"),
            ("temperature", "--temperature"),
            ("max_tokens", "--max-tokens"),
            ("request_interval_seconds", "--request-interval-seconds"),
        ):
            value = values.get(key)
            if value is not None:
                _add_value(args, flag, _number(value))

        for key, flag in (
            ("max_total_tokens", "--max-total-tokens"),
            ("max_estimated_cost_cny", "--max-estimated-cost-cny"),
        ):
            value = values.get(key)
            if value is not None and float(value) > 0:
                _add_value(args, flag, _number(value))

        if values.get("translate_dry_run"):
            args.append("--dry-run")
        if values.get("force_translate"):
            args.append("--force-translate")
        if values.get("overwrite_target"):
            args.append("--overwrite-target")
        if values.get("rescan"):
            args.append("--rescan")
            _add_value(args, "--max-depth", _number(values.get("max_depth", 5)))
        limit = values.get("limit")
        if limit is not None and int(limit) > 0:
            _add_value(args, "--limit", _number(limit))
        _add_value(args, "--modid", _text(values, "translate_modid"))
        _add_value(args, "--language", _text(values, "language"))
        _add_value(args, "--include-status", _text(values, "include_status"))
        _add_value(args, "--cache-file", _text(values, "cache_file"))
        if values.get("strict_placeholders"):
            args.append("--strict-placeholders")
        return args

    if stage == "pack":
        pack_input = (
            _text(values, "pack_input_dir")
            or _text(values, "translate_output")
        )
        args = [
            "pack",
            pack_input,
            "--output",
            _text(values, "pack_output"),
        ]
        _add_value(args, "--target-language", _text(values, "pack_target_language"))
        _add_value(args, "--mc-version", _text(values, "mc_version"))
        pack_format = values.get("pack_format")
        if pack_format is not None and int(pack_format) > 0:
            _add_value(args, "--pack-format", _number(pack_format))
        _add_value(args, "--pack-name", _text(values, "pack_name"))
        _add_value(args, "--zip-filename", _text(values, "zip_filename"))
        for modid in _resolve_pack_modids(values.get("pack_modid")):
            args.extend(["--modid", modid])
        for key, flag in (
            ("include_failed", "--include-failed"),
            ("overwrite_output", "--overwrite-output"),
            ("overwrite_zip", "--overwrite-zip"),
            ("clean_output", "--clean-output"),
            ("no_zip", "--no-zip"),
        ):
            if values.get(key):
                args.append(flag)
        if values.get("pack_dry_run"):
            args.append("--dry-run")
        return args

    raise ValueError(f"unknown stage: {stage!r}")


def resolve_cli_prefix() -> list[str]:
    """Return the command prefix used to invoke the existing CLI.

    Source checkout: ``python -u main.py``.
    Frozen single-file GUI: the one-file CLI EXE bundled as read-only data and
    extracted into PyInstaller's resource directory (``_MEIPASS``).
    """

    override = os.environ.get("MC_LANG_PACKER_CLI")
    if override:
        path = Path(override)
        if path.suffix.lower() == ".py":
            return [sys.executable, "-u", str(path)]
        return [str(path)]

    if is_frozen():
        candidate = bundled_cli_path()
        if candidate.is_file():
            return [str(candidate)]
        raise CliNotFoundError(
            "未找到内置的 CLI 可执行文件 mc-lang-packer.exe；"
            "请重新获取完整的单文件 GUI 程序（Taffy Minecraft Lang.exe）。"
        )

    return [sys.executable, "-u", str(app_root() / "main.py")]


def build_cli_command(
    stage: str, values: Mapping[str, Any], *, cli_prefix: Sequence[str] | None = None
) -> list[str]:
    prefix = list(cli_prefix) if cli_prefix is not None else resolve_cli_prefix()
    return [*prefix, *build_cli_arguments(stage, values)]


def validate_stage_plan(
    stages: Sequence[str],
    values: Mapping[str, Any],
    *,
    dry_run: bool = False,
) -> str | None:
    """Basic pre-flight checks only; detailed semantics stay in the CLI."""

    stages = list(stages)
    if not stages:
        return "没有选择要执行的阶段。"
    scan_in = "scan" in stages
    translate_in = "translate" in stages
    pack_in = "pack" in stages

    if scan_in:
        inputs = [str(p).strip() for p in values.get("input_paths", []) if str(p).strip()]
        if not inputs:
            return "请至少选择一个输入 JAR 或文件夹。"
        for item in inputs:
            if not _path_exists(item):
                return f"输入路径不存在：{item}"
        if not _text(values, "scan_output"):
            return "请填写扫描输出目录。"

    if translate_in:
        scan_report = resolved_scan_report(values)
        if not scan_report:
            return "请填写扫描报告路径。"
        if not scan_in and not _path_exists(scan_report):
            return f"扫描报告不存在：{scan_report}。请先执行“扫描模组”或修改路径。"
        if not _text(values, "translate_output"):
            return "请填写翻译结果目录。"
        if _text(values, "backend") not in ("", "mock", "deepseek"):
            return "翻译后端设置不受支持，请重新选择。"
        config = _text(values, "config_file")
        if config and not _path_exists(config):
            return f"配置文件不存在：{config}。"
        if not config and _text(values, "backend") == "deepseek" and values.get("api_key_env"):
            # The environment variable may legitimately be absent until the
            # CLI runs; only the variable name is mapped, never its value.
            pass

    if pack_in:
        translate_output = _text(values, "translate_output")
        if not translate_output:
            return "请填写翻译结果目录。"
        if not _text(values, "pack_output"):
            return "请填写资源包输出目录。"
        if dry_run or not translate_in:
            if not Path(translate_output).is_dir():
                return f"翻译结果目录不存在：{translate_output}。"
            if dry_run and not (
                Path(translate_output) / TRANSLATION_RESULTS_FILENAME
            ).is_file():
                return (
                    "打包预览需要已有翻译结果："
                    f"{Path(translate_output) / TRANSLATION_RESULTS_FILENAME}"
                )
        if not _text(values, "mc_version"):
            return "请填写目标游戏版本，例如 1.20.1。"

    return None
