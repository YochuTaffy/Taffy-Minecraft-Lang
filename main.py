"""Command-line entry point for the Minecraft mod language scanner/translator."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Sequence

from src.jar_scanner import scan_paths
from src.report import write_reports
from src.api_config import ApiConfigError
from src.translation_report import (
    TranslationCommandError,
    TranslationOptions,
    run_translation_command,
)
from src.resource_pack_builder import (
    pack_options_from_args,
    run_pack_command,
)
from src.app_paths import (
    AppPathsError,
    initialize_cli_environment,
    validate_cli_data_environment,
)


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def _positive_int(value: str) -> int:
    parsed = _non_negative_int(value)
    if parsed == 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return parsed


def _non_negative_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError("must be a finite number")
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def _positive_float(value: str) -> float:
    parsed = _non_negative_float(value)
    if parsed == 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mc-lang-packer",
        description=(
            "Read-only Minecraft mod JAR language scanner (stage 1), local Mock "
            "translation/report tool (stage 2) and optional batched DeepSeek "
            "translation (stage 3), plus local resource-pack generation and ZIP "
            "packaging (stage 4)."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan = subparsers.add_parser(
        "scan",
        help="scan JAR files/folders and write scan_report.json + scan_summary.md",
    )
    scan.add_argument(
        "paths",
        nargs="+",
        metavar="jar_or_folder",
        help="one or more JAR files or folders to scan",
    )
    scan.add_argument(
        "--output",
        "-o",
        required=True,
        metavar="report_dir",
        help="directory for scan_report.json and scan_summary.md",
    )
    scan.add_argument(
        "--max-depth",
        type=_non_negative_int,
        default=5,
        metavar="N",
        help="directory recursion depth (default: 5; input itself is depth 0)",
    )
    scan.add_argument(
        "--auto-modid",
        "--resolve-modid",
        dest="auto_modid",
        action="store_true",
        help=(
            "strict GUI metadata modId resolution: local metadata first, then "
            "Modrinth fallback; never guess from filename/path"
        ),
    )
    scan.add_argument(
        "--mc-version",
        default=None,
        metavar="VERSION",
        help="user-supplied Minecraft version used as a Modrinth matching clue",
    )
    scan.add_argument(
        "--keep-modid-downloads",
        action="store_true",
        help="keep hash-verified Modrinth candidate files after a fully successful resolution",
    )
    scan.add_argument(
        "--modid-selection",
        default=None,
        metavar="FILE",
        help="user-confirmed candidate selection JSON for a previous --auto-modid scan",
    )
    scan.add_argument(
        "--modid-download-dir",
        default=None,
        metavar="DIR",
        help="workspace for temporary Modrinth candidate downloads",
    )

    translate = subparsers.add_parser(
        "translate",
        help="translate translatable keys using the local Mock or DeepSeek backend",
    )
    translate.add_argument(
        "scan_report",
        metavar="scan_report.json",
        help="stage-1 scan_report.json, or a JAR/folder when --rescan is used",
    )
    translate.add_argument(
        "--output",
        "-o",
        required=True,
        metavar="report_dir",
        help="directory for translation reports, cache and draft files",
    )
    translate.add_argument(
        "--source-language",
        default=None,
        help="source language override; default: stage-1 recommendation per modid",
    )
    translate.add_argument(
        "--target-language",
        default="zh_cn",
        help="target language (default: zh_cn)",
    )
    translate.add_argument(
        "--model",
        "--model-name",
        dest="model_name",
        default=None,
        help=(
            "model identifier (default for mock: mock-translator-v1; "
            "for deepseek: configured model or deepseek-flash)"
        ),
    )
    translate.add_argument(
        "--prompt-version",
        default=None,
        help=(
            "prompt version stored in cache/report metadata "
            "(default for mock: stage2-mock-v1; for deepseek: stage4-prompt-v1)"
        ),
    )
    translate.add_argument(
        "--backend",
        choices=("mock", "deepseek"),
        default=None,
        help="translation backend (default: mock; config or this option may select deepseek)",
    )
    translate.add_argument(
        "--config",
        default=None,
        metavar="config.json",
        help="non-secret JSON config file; defaults apply when omitted",
    )
    translate.add_argument(
        "--api-key-env",
        default=None,
        metavar="ENV_NAME",
        help="environment variable holding the API key (default: DEEPSEEK_API_KEY)",
    )
    translate.add_argument(
        "--base-url",
        default=None,
        help="DeepSeek-compatible API base URL (default: https://api.deepseek.com)",
    )
    translate.add_argument(
        "--batch-size",
        type=_positive_int,
        default=None,
        metavar="N",
        help="items per API batch (default: 10)",
    )
    translate.add_argument(
        "--max-concurrency",
        type=_positive_int,
        default=None,
        metavar="N",
        help="maximum concurrent API batches (default: 2)",
    )
    translate.add_argument(
        "--timeout-seconds",
        type=_positive_float,
        default=None,
        metavar="SECONDS",
        help="HTTP request timeout in seconds (default: 60)",
    )
    translate.add_argument(
        "--max-retries",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="maximum retries for retryable API failures (default: 4)",
    )
    translate.add_argument(
        "--temperature",
        type=float,
        default=None,
        help="sampling temperature, 0..2 (default: 0.3)",
    )
    translate.add_argument(
        "--max-tokens",
        type=_positive_int,
        default=None,
        metavar="N",
        help="maximum completion tokens per request (default: 4096)",
    )
    translate.add_argument(
        "--request-interval-seconds",
        type=_non_negative_float,
        default=None,
        metavar="SECONDS",
        help="minimum interval between HTTP request starts (default: 0)",
    )
    translate.add_argument(
        "--max-total-tokens",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="stop scheduling batches after total token usage reaches N",
    )
    translate.add_argument(
        "--max-estimated-cost-cny",
        type=_non_negative_float,
        default=None,
        metavar="CNY",
        help="stop scheduling batches after estimated cost reaches this CNY amount",
    )
    translate.add_argument(
        "--dry-run",
        action="store_true",
        help="print planned batches/keys/counts without sending requests or writing files",
    )
    translate.add_argument(
        "--force-translate",
        action="store_true",
        help=(
            "ignore cache hits and valid existing targets, retranslate all "
            "source keys, and keep old values for failures/unselected keys"
        ),
    )
    translate.add_argument(
        "--overwrite-target",
        action="store_true",
        help=(
            "legacy compatibility flag; existing targets are merged by key "
            "with a backup, and byte-identical results are never rewritten"
        ),
    )
    translate.add_argument(
        "--rescan",
        action="store_true",
        help="rescan JARs (from a report's jars, a JAR, or a folder) before translating",
    )
    translate.add_argument(
        "--max-depth",
        type=_non_negative_int,
        default=5,
        metavar="N",
        help="recursion depth when --rescan targets a folder (default: 5)",
    )
    translate.add_argument(
        "--limit",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help=(
            "limit newly processed translatable items to N; valid existing "
            "targets, cache hits and skipped diagnostics do not consume the limit"
        ),
    )
    translate.add_argument(
        "--modid",
        default=None,
        help="only process language files for this modid",
    )
    translate.add_argument(
        "--language",
        default=None,
        help="only process language files/source language matching this code",
    )
    translate.add_argument(
        "--include-status",
        action="append",
        nargs="+",
        default=[],
        metavar="STATUS",
        help="also report these extra stage-1 statuses as skipped (repeatable; comma-separated allowed)",
    )
    translate.add_argument(
        "--cache-file",
        default=None,
        metavar="FILE",
        help="custom translation cache path (default: <output>/translation_cache.json)",
    )
    translate.add_argument(
        "--strict-placeholders",
        action="store_true",
        help="treat reordered placeholders as validation errors",
    )

    pack = subparsers.add_parser(
        "pack",
        help="build a Minecraft resource pack and deterministic ZIP from translated drafts/results",
    )
    pack.add_argument(
        "translation_output_dir",
        metavar="translation_output_dir",
        help="stage-2/3 translation output directory containing results and translated/ drafts",
    )
    pack.add_argument(
        "--output",
        "-o",
        default=None,
        metavar="pack_output_dir",
        help=(
            "stage-4 output root; resource_pack/, mc-lang-pack.zip and pack reports "
            "are created inside it (default: translation_output_dir). If the path "
            "itself is named resource_pack, it is used directly as the resource pack "
            "directory and its parent holds the ZIP/reports."
        ),
    )
    pack.add_argument(
        "--target-language",
        default=None,
        help="target language override; default: read from translation_results.json",
    )
    pack.add_argument(
        "--mc-version",
        default=None,
        metavar="VERSION",
        help="Minecraft version used to look up the verified pack_format mapping",
    )
    pack.add_argument(
        "--pack-format",
        type=_positive_int,
        default=None,
        metavar="N",
        help="explicit resource pack_format (takes priority over --mc-version)",
    )
    pack.add_argument(
        "--modid",
        action="append",
        default=[],
        metavar="MODID",
        help="only package this modid (repeatable)",
    )
    pack.add_argument(
        "--include-failed",
        action="store_true",
        help=(
            "write recoverable failed attempts (placeholder/color/escape/untranslated) "
            "to pack_review_items.json only; never write them into assets/"
        ),
    )
    pack.add_argument(
        "--overwrite-output",
        action="store_true",
        help="overwrite existing target language files after backing them up",
    )
    pack.add_argument(
        "--overwrite-zip",
        action="store_true",
        help="overwrite an existing mc-lang-pack.zip after backing it up",
    )
    pack.add_argument(
        "--clean-output",
        action="store_true",
        help="clean the tool-generated resource_pack/ and ZIP before rebuilding",
    )
    pack.add_argument(
        "--no-zip",
        action="store_true",
        help="generate the resource pack directory and reports only; do not create a ZIP",
    )
    pack.add_argument(
        "--dry-run",
        action="store_true",
        help="print planned create/overwrite/skip/backup/delete actions without writing anything",
    )
    pack.add_argument(
        "--pack-name",
        default=None,
        metavar="NAME",
        help="resource pack display name used in pack.mcmeta description (GUI player flow)",
    )
    pack.add_argument(
        "--zip-filename",
        default=None,
        metavar="FILE",
        help="ZIP basename for the generated resource pack (GUI player flow)",
    )
    return parser


def _is_within(path: Path, base: Path) -> bool:
    try:
        child_text = os.path.normcase(str(path))
        base_text = os.path.normcase(str(base))
        return os.path.commonpath([child_text, base_text]) == base_text
    except ValueError:
        # Different drives on Windows.
        return False


def _output_conflict(
    output_dir: str | os.PathLike[str], inputs: Sequence[str]
) -> Path | None:
    """Return the input location that would contain the output directory.

    Reports must never be written into a scanned input folder, nor directly
    into the directory containing an explicitly supplied JAR.  A dedicated
    report subdirectory elsewhere below the temp/workspace root remains
    allowed (for example scanning ``C:/tmp/mod.jar`` into ``C:/tmp/out``).
    Paths are resolved first so relative paths, ``..`` and symlinks cannot
    bypass the folder check.
    """

    try:
        output_path = Path(output_dir).resolve(strict=False)
    except (OSError, RuntimeError):
        output_path = Path(os.path.abspath(os.fspath(output_dir)))

    for raw in inputs:
        try:
            input_path = Path(raw).resolve(strict=False)
            exists = input_path.exists()
            is_directory = input_path.is_dir()
        except (OSError, RuntimeError):
            input_path = Path(os.path.abspath(os.fspath(raw)))
            exists = False
            is_directory = False

        # A missing input has no original mods folder to protect and must still
        # produce the required empty/warning report.
        if not exists:
            continue
        if is_directory:
            if _is_within(output_path, input_path):
                return input_path
        elif input_path.suffix.lower() == ".jar" and input_path.is_file():
            # Protect the JAR's own directory (and the JAR path itself), while
            # still allowing a dedicated output subdirectory such as tmp/out.
            if output_path in (input_path.parent, input_path):
                return input_path.parent
    return None


def run_cli(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return its exit code."""

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass

    # A one-file CLI extracted inside the GUI's PyInstaller temp directory must
    # never resolve its data root to that temporary directory.  Reject a direct
    # invocation without a data-root environment before any output is written.
    try:
        validate_cli_data_environment()
    except AppPathsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    # Ensure the portable data directories and first-run config exist for CLI
    # invocations too.  This never changes CLI output paths that were passed
    # explicitly, and never falls back to _MEIPASS/cwd on failure.
    try:
        initialize_cli_environment()
    except AppPathsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.command == "translate":
        return _run_translate_cli(args)
    if args.command == "pack":
        return _run_pack_cli(args)
    if args.command != "scan":
        parser.error(f"unknown command: {args.command}")
    return _run_scan_cli(args)


def _run_scan_cli(args: argparse.Namespace) -> int:
    """Run the stage-1 scan command with its existing output-protection rules."""

    conflict = _output_conflict(args.output, args.paths)
    if conflict is not None:
        print(
            "error: refusing to write reports inside an input folder or JAR "
            f"directory: {conflict.as_posix()}",
            file=sys.stderr,
        )
        return 1

    warnings: list[str] = []
    resolution_status: dict[str, object] = {}
    report = scan_paths(
        args.paths,
        max_depth=args.max_depth,
        warnings=warnings,
        auto_modid=bool(getattr(args, "auto_modid", False)),
        mc_version=getattr(args, "mc_version", None),
        keep_modid_downloads=bool(getattr(args, "keep_modid_downloads", False)),
        download_dir=getattr(args, "modid_download_dir", None),
        selection_path=getattr(args, "modid_selection", None),
        log_fn=lambda message: print(message, flush=True),
        resolution_status=resolution_status,
    )

    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)

    try:
        json_path, summary_path = write_reports(
            report, args.output, warnings=warnings
        )
    except OSError as exc:
        print(f"error: cannot write report: {exc}", file=sys.stderr)
        return 1

    summary = report["summary"]
    successful = summary["jar_count"] - summary["failed_jar_count"]
    print(
        "Scanned {total} JAR(s): {successful} successful, {failed} failed; "
        "{files} language file(s).".format(
            total=summary["jar_count"],
            successful=successful,
            failed=summary["failed_jar_count"],
            files=summary["language_file_count"],
        )
    )
    print(f"Report: {json_path.as_posix()}")
    print(f"Summary: {summary_path.as_posix()}")

    if getattr(args, "auto_modid", False):
        if resolution_status.get("cancelled"):
            print("error: 模组 ID 识别已取消。", file=sys.stderr)
            return 1
        if resolution_status.get("errors"):
            for message in resolution_status["errors"]:
                print(f"error: {message}", file=sys.stderr)
            return 1
        if resolution_status.get("needs_confirmation"):
            print("msg: 发现多个候选模组 ID，请确认候选后重试。", flush=True)
            return 3

    if summary["jar_count"] == 0 or successful == 0:
        return 1
    return 0


def _run_translate_cli(args: argparse.Namespace) -> int:
    include_status: list[str] = []
    for value in args.include_status or []:
        values = value if isinstance(value, list) else [value]
        for entry in values:
            include_status.extend(
                part.strip() for part in str(entry).split(",") if part.strip()
            )

    options = TranslationOptions(
        input_path=args.scan_report,
        output_dir=args.output,
        target_language=args.target_language,
        source_language=args.source_language,
        language=args.language,
        modid=args.modid,
        limit=args.limit,
        force_translate=args.force_translate,
        overwrite_target=args.overwrite_target,
        rescan=args.rescan,
        max_depth=args.max_depth,
        include_status=tuple(include_status),
        cache_file=args.cache_file,
        strict_placeholders=args.strict_placeholders,
        model_name=args.model_name,
        prompt_version=args.prompt_version,
        backend=args.backend,
        config_path=args.config,
        api_key_env=args.api_key_env,
        base_url=args.base_url,
        batch_size=args.batch_size,
        max_concurrency=args.max_concurrency,
        timeout_seconds=args.timeout_seconds,
        max_retries=args.max_retries,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        request_interval_seconds=args.request_interval_seconds,
        max_total_tokens=args.max_total_tokens,
        max_estimated_cost_cny=args.max_estimated_cost_cny,
        dry_run=args.dry_run,
    )

    try:
        return run_translation_command(options)
    except TranslationCommandError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ApiConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _run_pack_cli(args: argparse.Namespace) -> int:
    """Run the local stage-4 resource-pack builder."""

    return run_pack_command(pack_options_from_args(args))


def main() -> int:
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
