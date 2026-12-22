"""Stage-2/3 translation orchestration and report generation.

This module reads source keys from the actual JAR entries referenced by a
stage-1 ``scan_report.json``, creates translation jobs, resolves them through
the local cache or a backend, validates each result, writes translation
drafts and emits the job/result/summary/cache files.

Default Mock runs perform no network access.  Stage 3 only reaches the network
when the caller explicitly selects the DeepSeek backend with valid
configuration (handled through :mod:`src.deepseek_client`).  No JAR writes
happen here.  Stage-1 files are only written when the caller explicitly uses
``--rescan``.
"""

from __future__ import annotations

import codecs
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

from .api_config import (
    ApiConfig,
    ApiConfigError,
    ApiKeyMissingError,
    DEEPSEEK_PROMPT_VERSION,
    apply_api_overrides,
    effective_backend,
    load_api_config,
    resolve_api_key,
)
from .cache import CACHE_FILENAME, TranslationCache, make_cache_key, now_iso
from .app_paths import cache_dir as app_cache_dir
from .app_paths import demo_cache_file
from .deepseek_client import (
    BatchOutcome,
    DeepSeekError,
    DeepSeekTranslator,
)
from .jar_scanner import scan_paths
from .language_selector import primary_sort_key
from .report import write_reports as write_scan_reports
from .task_isolation import (
    clear_demo_marker,
    demo_marker_active,
    write_demo_marker,
    write_real_marker,
)
from .translator import (
    DEFAULT_TARGET_LANGUAGE,
    MODEL_NAME,
    PROMPT_VERSION,
    MockTranslator,
    TranslationBackend,
    TranslationItem,
)
from .validator import (
    TranslationValidator,
    apply_duplicate_translation_warnings,
)


DEFAULT_ALLOWED_STATUSES = frozenset({"ok", "ok_with_warnings"})
TRANSLATABLE_FORMATS = frozenset({"json", "lang"})
TRANSLATION_REPORT_FILES = (
    "translation_jobs.json",
    "translation_results.json",
    "translation_summary.md",
)
API_USAGE_FILENAME = "api_usage.json"
PROGRESS_FILENAME = "translation_progress.json"
FAILED_TRANSLATIONS_FILENAME = "failed_translations.json"
TARGET_BASELINE_FILENAME = "translation_target_baseline.json"
ALL_TRANSLATION_OUTPUT_FILES = (
    *TRANSLATION_REPORT_FILES,
    API_USAGE_FILENAME,
    PROGRESS_FILENAME,
    FAILED_TRANSLATIONS_FILENAME,
    TARGET_BASELINE_FILENAME,
)
_SAFE_COMPONENT_PATTERN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_LINE_ENDING_PATTERN = re.compile(r"\r\n|\r|\n$")


class TranslationCommandError(Exception):
    """Input/configuration error that should end the CLI with exit code 1."""


@dataclass
class TranslationOptions:
    """All inputs to one stage-2 translation command."""

    input_path: str | os.PathLike[str]
    output_dir: str | os.PathLike[str]
    target_language: str = DEFAULT_TARGET_LANGUAGE
    source_language: str | None = None
    language: str | None = None
    modid: str | None = None
    limit: int | None = None
    force_translate: bool = False
    overwrite_target: bool = False
    rescan: bool = False
    max_depth: int = 5
    include_status: tuple[str, ...] = ()
    cache_file: str | os.PathLike[str] | None = None
    strict_placeholders: bool = False
    model_name: str | None = None
    prompt_version: str | None = None
    backend: str | None = None
    config_path: str | os.PathLike[str] | None = None
    api_key: str | None = field(default=None, repr=False)
    api_key_env: str | None = None
    base_url: str | None = None
    batch_size: int | None = None
    max_concurrency: int | None = None
    timeout_seconds: float | None = None
    max_retries: int | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    request_interval_seconds: float | None = None
    max_total_tokens: int | None = None
    max_estimated_cost_cny: float | None = None
    dry_run: bool = False


@dataclass
class _Job:
    job_id: int
    item: TranslationItem


@dataclass
class _Unit:
    entries: list[Any] = field(default_factory=list)
    kind: str = "skip"
    draft_path: Path | None = None
    draft_relative: str | None = None
    json_payload: dict[str, Any] | None = None
    lang_contents: list[str] | None = None
    lang_endings: list[str] | None = None
    lang_edits: dict[str, tuple[int, int, str, str]] = field(default_factory=dict)
    record: dict[str, Any] | None = None
    modid: str | None = None
    source_language: str | None = None
    target_language: str = ""


@dataclass
class _TargetState:
    """Existing target-language content read for one output draft path.

    ``source`` is one of ``none``, ``file``, ``translation_results`` or
    ``invalid``.  ``usable`` holds only non-empty string values that can take
    part in existing-target classification; ``raw_entries`` keeps the complete
    JSON object (or .lang key list) so target-only keys survive the merge.
    """

    unit_index: int
    path: Path | None
    relative: str | None
    fmt: str
    source: str = "none"
    exists: bool = False
    valid_file: bool = False
    error_code: str | None = None
    error_message: str | None = None
    raw_entries: list[tuple[str, Any]] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    usable: dict[str, str] = field(default_factory=dict)
    # JSON layout hints.
    bom: bool = False
    newline: str = "\n"
    indent: str | None = "  "
    trailing_newline: bool = True
    ensure_ascii: bool = False
    raw_text: str | None = None
    raw_bytes: bytes | None = None
    # .lang layout hints.
    lang_contents: list[str] = field(default_factory=list)
    lang_endings: list[str] = field(default_factory=list)
    lang_records: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class _KeyClassification:
    """Shared per-key classification result used by dry-run and execution."""

    unit_index: int
    job_id: int | None
    modid: str
    target_language: str
    key: str
    source_text: str | None
    label: str
    target_value: str | None = None
    target_validation: dict[str, Any] | None = None
    target_error_code: str | None = None
    target_error_message: str | None = None
    cache_value: str | None = None
    cache_validation: dict[str, Any] | None = None
    extra_key: bool = False


@dataclass
class _TranslationPlan:
    """One immutable plan shared by dry-run and the real translation run."""

    units: Sequence[_Unit]
    target_states: dict[int, _TargetState] = field(default_factory=dict)
    classifications: list[_KeyClassification] = field(default_factory=list)
    by_job: dict[int, _KeyClassification] = field(default_factory=dict)
    hit_ids: set[int] = field(default_factory=set)
    existing_target_job_ids: set[int] = field(default_factory=set)
    planned_jobs: list[_Job] = field(default_factory=list)
    planned_ids: set[int] = field(default_factory=set)
    selected_ids: set[int] = field(default_factory=set)
    prefilled_results: dict[int, dict[str, Any]] = field(default_factory=dict)
    cache_invalid_keys: list[str] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    has_any_target: bool = False
    baseline_keys: dict[int, set[str]] = field(default_factory=dict)
    recorded_baseline_keys: dict[int, set[str]] = field(default_factory=dict)
    baseline_manifest: dict[str, list[str]] = field(default_factory=dict)
    existing_translations_by_mod: dict[str, dict[str, str]] = field(
        default_factory=dict
    )
    glossary_conflicts: list[dict[str, str]] = field(default_factory=list)


def _normalise_language(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return None


def _is_utf8_encodable(value: str) -> bool:
    """Reject lone surrogates that cannot be written to UTF-8 reports/cache."""

    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _utf8_safe_text(value: str) -> str:
    """Make a fallback-safe display/storage string for otherwise invalid input."""

    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", errors="backslashreplace").decode("utf-8")


def _record_language(record: dict[str, Any]) -> str | None:
    return _normalise_language(record.get("language"))


def _record_format(record: dict[str, Any]) -> str:
    value = record.get("format")
    return value.strip().lower() if isinstance(value, str) else ""


def _record_status(record: dict[str, Any]) -> str:
    value = record.get("status")
    return value.strip().lower() if isinstance(value, str) else ""


def _empty_validation() -> dict[str, Any]:
    return {"passed": True, "errors": [], "warnings": []}


def _is_within(path: Path, base: Path) -> bool:
    try:
        child = os.path.normcase(str(path))
        parent = os.path.normcase(str(base))
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False


def _resolved(path: str | os.PathLike[str]) -> Path:
    try:
        return Path(path).resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(os.path.abspath(os.fspath(path)))


def _safe_component(value: Any, fallback: str = "_") -> str:
    text = _SAFE_COMPONENT_PATTERN.sub("_", str(value)).strip().rstrip(". ")
    if text in {"", ".", ".."}:
        return fallback
    return text


def _derive_target_path(
    source_path: str | None, target_language: str, fmt: str | None
) -> str | None:
    if not isinstance(source_path, str) or not source_path:
        return None
    normalized = source_path.replace("\\", "/")
    directory, slash, filename = normalized.rpartition("/")
    if fmt in {"json", "lang", "properties"}:
        extension = fmt
    else:
        suffix = Path(filename).suffix
        extension = suffix[1:].lower() if suffix else "json"
    target_name = f"{target_language}.{extension}"
    return f"{directory}/{target_name}" if slash else target_name


def _draft_paths(
    output_dir: Path, modid: str, target_language: str, fmt: str
) -> tuple[Path, str]:
    relative = (
        Path("translated")
        / _safe_component(modid, "unknown_mod")
        / f"{_safe_component(target_language, 'target')}.{fmt}"
    )
    return output_dir / relative, relative.as_posix()


def _result_for_item(
    item: TranslationItem,
    *,
    translated_text: str | None,
    status: str,
    cache_hit: bool,
    validation: dict[str, Any],
    error: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "modid": item.modid,
        "source_language": item.source_language,
        "target_language": item.target_language,
        "jar": item.jar,
        "source_path": item.source_path,
        "target_path": item.target_path,
        "format": item.format,
        "key": item.key,
        "source_text": item.source_text,
        "translated_text": translated_text,
        "status": status,
        "cache_hit": cache_hit,
        "validation": validation,
    }
    if error is not None:
        result["error"] = error
    return result


def _skip_result(
    record: dict[str, Any] | None,
    *,
    modid: str | None,
    source_language: str | None,
    target_language: str,
    skip_reason: str,
    key: str | None = None,
) -> dict[str, Any]:
    source_path = record.get("path") if isinstance(record, dict) else None
    jar_path = record.get("jar") if isinstance(record, dict) else None
    fmt = record.get("format") if isinstance(record, dict) else None
    target_path = _derive_target_path(source_path, target_language, fmt)
    return {
        "modid": modid,
        "source_language": source_language,
        "target_language": target_language,
        "jar": jar_path,
        "source_path": source_path,
        "target_path": target_path,
        "format": fmt,
        "key": key,
        "source_text": None,
        "translated_text": None,
        "status": "skipped",
        "cache_hit": False,
        "skip_reason": skip_reason,
        "validation": _empty_validation(),
    }


def _skip_unit(
    record: dict[str, Any] | None,
    *,
    modid: str | None,
    source_language: str | None,
    target_language: str,
    skip_reason: str,
    key: str | None = None,
) -> _Unit:
    return _Unit(
        entries=[
            _skip_result(
                record,
                modid=modid,
                source_language=source_language,
                target_language=target_language,
                skip_reason=skip_reason,
                key=key,
            )
        ],
        record=record,
        modid=modid,
        source_language=source_language,
        target_language=target_language,
    )


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant: {token}")


def _parse_json_source(data: bytes) -> tuple[dict[str, Any] | None, str | None]:
    encoding = "utf-8-sig" if data.startswith(codecs.BOM_UTF8) else "utf-8"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        return None, "encoding_error"
    try:
        payload = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None, "parse_error"
    if not isinstance(payload, dict):
        return None, "parse_error"
    if any(isinstance(value, (dict, list)) for value in payload.values()):
        return None, "nested_structure"
    return payload, None


def _decode_lang_source(data: bytes, record: dict[str, Any]) -> str | None:
    if data.startswith(codecs.BOM_UTF8):
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass

    reported = record.get("encoding")
    if isinstance(reported, str) and reported.strip():
        try:
            return data.decode(reported.strip().lower())
        except (LookupError, UnicodeDecodeError):
            pass

    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass

    # Reuse stage 1's detector fallback without mutating any stage-1 rule.
    try:
        from .lang_parser import _decode_lang as stage1_decode_lang

        decoded = stage1_decode_lang(data)
        if decoded is not None:
            return decoded[0]
    except Exception:
        pass
    return None


def _split_line_ending(segment: str) -> tuple[str, str]:
    match = _LINE_ENDING_PATTERN.search(segment)
    if not match:
        return segment, ""
    return segment[: match.start()], match.group(0)


def _parse_lang_source(
    text: str,
) -> tuple[
    list[str],
    list[str],
    dict[str, dict[str, Any]],
    list[str],
]:
    contents: list[str] = []
    endings: list[str] = []
    for segment in text.splitlines(keepends=True):
        content, ending = _split_line_ending(segment)
        contents.append(content)
        endings.append(ending)

    records: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, content in enumerate(contents):
        if not content.strip():
            continue
        if content.lstrip().startswith("#"):
            continue
        if "=" not in content:
            continue
        eq_index = content.find("=")
        key = content[:eq_index]
        if not key.strip():
            continue

        raw_value = content[eq_index + 1 :]
        core = raw_value.strip()
        if core:
            leading = raw_value[: len(raw_value) - len(raw_value.lstrip())]
            trailing = raw_value[len(raw_value.rstrip()) :]
        else:
            leading = raw_value
            trailing = ""

        if key not in records:
            order.append(key)
            records[key] = {
                "last": index,
                "last_eq": eq_index,
                "left": leading,
                "right": trailing,
                "core": core,
            }
        else:
            records[key].update(
                {
                    "last": index,
                    "last_eq": eq_index,
                    "left": leading,
                    "right": trailing,
                    "core": core,
                }
            )
    return contents, endings, records, order


def _read_jar_entry(record: dict[str, Any]) -> bytes:
    jar = record.get("jar")
    inner = record.get("path")
    if not isinstance(jar, str) or not isinstance(inner, str):
        raise OSError("language file record has no jar/path")
    normalized = inner.replace("\\", "/")
    with zipfile.ZipFile(Path(jar), mode="r") as archive:
        try:
            return archive.read(normalized)
        except KeyError:
            for info in archive.infolist():
                if info.filename.replace("\\", "/") == normalized:
                    return archive.read(info)
            raise


def _build_file_unit(
    record: dict[str, Any],
    *,
    modid: str,
    source_language: str,
    target_language: str,
    output_dir: Path,
) -> _Unit:
    fmt = _record_format(record)
    source_path = record.get("path") if isinstance(record.get("path"), str) else ""
    target_path = _derive_target_path(source_path, target_language, fmt)

    def file_skip(reason: str) -> _Unit:
        return _skip_unit(
            record,
            modid=modid,
            source_language=source_language,
            target_language=target_language,
            skip_reason=reason,
        )

    if fmt not in TRANSLATABLE_FORMATS:
        return file_skip("unsupported_format")

    try:
        data = _read_jar_entry(record)
    except Exception:
        return file_skip("parse_error")

    draft_path, draft_relative = _draft_paths(
        output_dir, modid, target_language, fmt
    )

    if fmt == "json":
        payload, error = _parse_json_source(data)
        if error is not None or payload is None:
            return file_skip(error or "parse_error")
        if any(
            not _is_utf8_encodable(key)
            or (isinstance(value, str) and not _is_utf8_encodable(value))
            for key, value in payload.items()
        ):
            return file_skip("encoding_error")

        entries: list[Any] = []
        for key, value in payload.items():
            if isinstance(value, str):
                if value.strip():
                    item = TranslationItem(
                        modid=modid,
                        source_language=source_language,
                        target_language=target_language,
                        jar=str(record.get("jar") or ""),
                        source_path=source_path,
                        target_path=target_path or "",
                        format=fmt,
                        key=key,
                        source_text=value,
                        source_type="string",
                        context=None,
                    )
                    entries.append(_Job(-1, item))
                else:
                    entries.append(
                        _skip_result(
                            record,
                            modid=modid,
                            source_language=source_language,
                            target_language=target_language,
                            skip_reason="empty_value",
                            key=key,
                        )
                    )
            elif value is None:
                entries.append(
                    _skip_result(
                        record,
                        modid=modid,
                        source_language=source_language,
                        target_language=target_language,
                        skip_reason="empty_value",
                        key=key,
                    )
                )
            else:
                entries.append(
                    _skip_result(
                        record,
                        modid=modid,
                        source_language=source_language,
                        target_language=target_language,
                        skip_reason="non_string_value",
                        key=key,
                    )
                )

        if not any(isinstance(entry, _Job) for entry in entries):
            return file_skip("no_valid_source")
        return _Unit(
            entries=entries,
            kind="json",
            draft_path=draft_path,
            draft_relative=draft_relative,
            json_payload=payload,
            record=record,
            modid=modid,
            source_language=source_language,
            target_language=target_language,
        )

    text = _decode_lang_source(data, record)
    if text is None:
        return file_skip("encoding_error")
    if not _is_utf8_encodable(text):
        return file_skip("encoding_error")

    contents, endings, records, order = _parse_lang_source(text)
    entries = []
    edits: dict[str, tuple[int, int, str, str]] = {}
    for key in order:
        info = records[key]
        edits[key] = (
            int(info["last"]),
            int(info["last_eq"]),
            str(info["left"]),
            str(info["right"]),
        )
        core = str(info["core"])
        if core:
            item = TranslationItem(
                modid=modid,
                source_language=source_language,
                target_language=target_language,
                jar=str(record.get("jar") or ""),
                source_path=source_path,
                target_path=target_path or "",
                format=fmt,
                key=key,
                source_text=core,
                source_type="string",
                context=None,
            )
            entries.append(_Job(-1, item))
        else:
            entries.append(
                _skip_result(
                    record,
                    modid=modid,
                    source_language=source_language,
                    target_language=target_language,
                    skip_reason="empty_value",
                    key=key,
                )
            )

    if not any(isinstance(entry, _Job) for entry in entries):
        return file_skip("no_valid_source")
    return _Unit(
        entries=entries,
        kind="lang",
        draft_path=draft_path,
        draft_relative=draft_relative,
        lang_contents=contents,
        lang_endings=endings,
        lang_edits=edits,
        record=record,
        modid=modid,
        source_language=source_language,
        target_language=target_language,
    )


def _included_skip_reason(record: dict[str, Any]) -> str:
    status = _record_status(record)
    fmt = _record_format(record)
    if fmt not in TRANSLATABLE_FORMATS and status in {"ok", "ok_with_warnings"}:
        return "unsupported_format"
    if status == "unsupported":
        return "unsupported_format"
    if status == "non_standard_nested":
        return "nested_structure"
    if status == "invalid_value":
        return "non_string_value"
    if status == "needs_review":
        return "needs_review"
    if status == "failed":
        errors = record.get("parse_errors")
        if isinstance(errors, list) and any(
            isinstance(item, dict) and item.get("type") == "encoding_error"
            for item in errors
        ):
            return "encoding_error"
        return "parse_error"
    if fmt not in TRANSLATABLE_FORMATS:
        return "unsupported_format"
    return "parse_error"


def _should_emit_included_skip(
    record: dict[str, Any], include_status: set[str]
) -> bool:
    status = _record_status(record)
    fmt = _record_format(record)
    if status in DEFAULT_ALLOWED_STATUSES and fmt in TRANSLATABLE_FORMATS:
        return False
    if status in include_status:
        return True
    if fmt not in TRANSLATABLE_FORMATS and (
        "unsupported" in include_status or "unsupported_format" in include_status
    ):
        return True
    return False


def _build_units(
    report: dict[str, Any],
    options: TranslationOptions,
    *,
    target_language: str,
    explicit_source: str | None,
    language_filter: str | None,
    output_dir: Path,
) -> list[_Unit]:
    recommended = report.get("recommended_source_language", {})
    records_by_modid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in report.get("language_files", []):
        records_by_modid[str(record["modid"])].append(record)

    all_modids = sorted(set(records_by_modid) | {str(key) for key in recommended})
    if options.modid is not None:
        all_modids = [modid for modid in all_modids if modid == options.modid]

    include_status = {
        value.strip().lower()
        for value in options.include_status
        if isinstance(value, str) and value.strip()
    }

    units: list[_Unit] = []
    for modid in all_modids:
        records = records_by_modid.get(modid, [])
        recommendation = recommended.get(modid)
        recommended_language = (
            _normalise_language(recommendation.get("language"))
            if isinstance(recommendation, dict)
            else None
        )
        desired_source = (
            explicit_source if explicit_source is not None else recommended_language
        )

        scoped = [
            record
            for record in records
            if language_filter is None
            or _record_language(record) == language_filter
        ]
        if explicit_source is not None:
            matching = [
                record
                for record in scoped
                if _record_language(record) == explicit_source
            ]
        elif desired_source is not None:
            matching = [
                record
                for record in scoped
                if _record_language(record) == desired_source
            ]
        else:
            matching = list(scoped)

        # A language filter/forced source that matches nothing simply excludes
        # this modid; it is not a corrupt source.
        if explicit_source is not None and not matching:
            continue

        eligible = (
            [
                record
                for record in matching
                if _record_status(record) in DEFAULT_ALLOWED_STATUSES
                and _record_format(record) in TRANSLATABLE_FORMATS
            ]
            if desired_source is not None
            else []
        )
        eligible_sorted = sorted(eligible, key=primary_sort_key)

        if desired_source is not None and desired_source == target_language:
            representative = (
                eligible_sorted[0]
                if eligible_sorted
                else (
                    matching[0]
                    if matching
                    else (scoped[0] if scoped else (records[0] if records else None))
                )
            )
            units.append(
                _skip_unit(
                    representative,
                    modid=modid,
                    source_language=desired_source,
                    target_language=target_language,
                    skip_reason="same_language",
                )
            )
            continue

        # "Usable primary" means status/format eligible AND actually readable
        # with at least one non-empty string.  If the highest-priority eligible
        # file is empty/unreadable, fall back to the next eligible file in the
        # same source language instead of falsely reporting no_valid_source.
        primary: dict[str, Any] | None = None
        primary_unit: _Unit | None = None
        first_unusable_unit: _Unit | None = None
        if desired_source is not None:
            for candidate in eligible_sorted:
                candidate_unit = _build_file_unit(
                    candidate,
                    modid=modid,
                    source_language=desired_source,
                    target_language=target_language,
                    output_dir=output_dir,
                )
                if candidate_unit.kind in {"json", "lang"}:
                    primary = candidate
                    primary_unit = candidate_unit
                    break
                if first_unusable_unit is None:
                    first_unusable_unit = candidate_unit

        if primary is None:
            extras = [
                record
                for record in scoped
                if _should_emit_included_skip(record, include_status)
            ]
            if extras:
                for record in extras:
                    units.append(
                        _skip_unit(
                            record,
                            modid=modid,
                            source_language=_record_language(record) or desired_source,
                            target_language=target_language,
                            skip_reason=_included_skip_reason(record),
                        )
                    )
            elif first_unusable_unit is not None:
                units.append(first_unusable_unit)
            else:
                representative = (
                    matching[0]
                    if matching
                    else (scoped[0] if scoped else (records[0] if records else None))
                )
                units.append(
                    _skip_unit(
                        representative,
                        modid=modid,
                        source_language=desired_source,
                        target_language=target_language,
                        skip_reason="no_valid_source",
                    )
                )
            continue

        extra_ids = {
            id(record)
            for record in scoped
            if record is not primary
            and _should_emit_included_skip(record, include_status)
        }
        for record in scoped:
            if record is primary:
                assert primary_unit is not None
                units.append(primary_unit)
            elif id(record) in extra_ids:
                units.append(
                    _skip_unit(
                        record,
                        modid=modid,
                        source_language=_record_language(record) or desired_source,
                        target_language=target_language,
                        skip_reason=_included_skip_reason(record),
                    )
                )
    return units


def _assign_job_ids(units: Sequence[_Unit]) -> int:
    counter = 0
    for unit in units:
        for entry in unit.entries:
            if isinstance(entry, _Job):
                entry.job_id = counter
                counter += 1
    return counter


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_text_file(path: Path, text: str) -> None:
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        data = text.encode("utf-8", errors="backslashreplace")
    _atomic_write_bytes(path, data)


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # Last-resort valid JSON if an unexpected lone surrogate reaches a
        # diagnostic field; normal reports keep readable non-ASCII text.
        text = json.dumps(payload, ensure_ascii=True, indent=2) + "\n"
    _write_text_file(path, text)


class _BackupManager:
    """Lazily create one timestamped backup root for this translation run."""

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir
        self.root: Path | None = None

    def _ensure_root(self) -> Path:
        if self.root is not None:
            return self.root
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
        base = self.output_dir / "backups" / stamp
        candidate = base
        counter = 1
        while candidate.exists():
            candidate = base.with_name(f"{stamp}-{counter}")
            counter += 1
        candidate.mkdir(parents=True, exist_ok=True)
        self.root = candidate
        return candidate

    def backup(self, draft_path: Path) -> Path:
        root = self._ensure_root()
        try:
            relative = draft_path.relative_to(self.output_dir)
        except ValueError:
            relative = Path(draft_path.name)
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(draft_path, destination)
        return destination


def _read_cache_path(options: TranslationOptions, output_dir: Path) -> Path:
    if options.cache_file is not None:
        return Path(options.cache_file)
    return output_dir / CACHE_FILENAME


def _validate_translation_paths(
    options: TranslationOptions,
    report: dict[str, Any],
    *,
    cache_path: Path,
    scan_input: Path | None,
    source_report_path: Path | None,
    managed_cache_roots: Sequence[Path] | None = None
) -> None:
    """Reject writes to a scan input folder / source JAR directory.

    The explicit-output convention from stage 1 is retained: a dedicated
    output subdirectory under an explicitly scanned JAR's parent is allowed,
    but directly using that JAR's parent as the output directory is refused.
    Input folders are protected recursively.
    """

    output_resolved = _resolved(options.output_dir)
    cache_resolved = _resolved(cache_path)
    source_report_resolved = (
        _resolved(source_report_path) if source_report_path is not None else None
    )

    protected_files: set[Path] = set()
    if source_report_path is not None:
        protected_files.add(_resolved(source_report_path))
        protected_files.add(_resolved(source_report_path.parent / "scan_summary.md"))

    output_root = Path(options.output_dir)
    stage2_report_paths = {
        _resolved(output_root / name) for name in ALL_TRANSLATION_OUTPUT_FILES
    }
    # Never let a custom cache path replace a stage-1 report/summary (including
    # the one a --rescan would rewrite) or any stage-2 report.
    protected_files.update(stage2_report_paths)
    protected_files.add(_resolved(output_root / "scan_report.json"))
    protected_files.add(_resolved(output_root / "scan_summary.md"))
    if cache_resolved in protected_files:
        raise TranslationCommandError(
            "cache file path must not overwrite a scan report, scan summary or translation report"
        )
    if (
        not options.rescan
        and source_report_resolved is not None
        and source_report_resolved in stage2_report_paths
    ):
        raise TranslationCommandError(
            "translation output files must not overwrite the input scan_report.json"
        )

    if scan_input is not None:
        scan_resolved = _resolved(scan_input)
        if scan_resolved.exists():
            if scan_resolved.is_dir():
                if _is_within(output_resolved, scan_resolved):
                    raise TranslationCommandError(
                        "refusing to write translation output inside the rescan input folder: "
                        f"{scan_resolved.as_posix()}"
                    )
                if _is_within(cache_resolved, scan_resolved):
                    raise TranslationCommandError(
                        "cache file must not be written inside the rescan input folder: "
                        f"{scan_resolved.as_posix()}"
                    )
            elif scan_resolved.suffix.lower() == ".jar" and scan_resolved.is_file():
                if output_resolved == scan_resolved.parent:
                    raise TranslationCommandError(
                        "refusing to write translation output directly into the JAR directory: "
                        f"{scan_resolved.parent.as_posix()}"
                    )

    jar_parents: set[Path] = set()
    for item in report.get("jars", []):
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            jar_parents.add(_resolved(Path(item["path"]).parent))
    for record in report.get("language_files", []):
        if isinstance(record, dict) and isinstance(record.get("jar"), str):
            jar_parents.add(_resolved(Path(record["jar"]).parent))

    managed_cache_roots_resolved = {
        _resolved(root)
        for root in (managed_cache_roots or [])
    }

    for parent in jar_parents:
        if output_resolved == parent:
            raise TranslationCommandError(
                "refusing to write translation output directly into a source JAR directory: "
                f"{parent.as_posix()}"
            )

        cache_is_managed = any(
            _is_within(cache_resolved, root)
            for root in managed_cache_roots_resolved
        )

        if (
            _is_within(cache_resolved, parent)
            and not _is_within(cache_resolved, output_resolved)
            and not cache_is_managed
        ):
            raise TranslationCommandError(
                "cache file must not be written inside a source JAR directory"
            )
    if cache_resolved == output_resolved:
        raise TranslationCommandError("cache file path must not be the output directory")


def _rescan(
    options: TranslationOptions, warnings: list[str]
) -> tuple[dict[str, Any], Path | None, Path | None]:
    input_path = Path(options.input_path)
    if not input_path.exists():
        raise TranslationCommandError(
            f"rescan input not found: {input_path.as_posix()}"
        )

    if input_path.is_dir() or (
        input_path.is_file() and input_path.suffix.lower() == ".jar"
    ):
        report = scan_paths(
            [input_path], max_depth=options.max_depth, warnings=warnings
        )
        return report, input_path, None

    if input_path.is_file():
        try:
            previous = load_scan_report(input_path)
        except TranslationCommandError as exc:
            raise TranslationCommandError(
                "--rescan expects a scan_report.json, a JAR file or a folder: "
                f"{input_path.as_posix()}"
            ) from exc
        targets: list[str] = []
        for jar in previous.get("jars", []):
            if isinstance(jar, dict) and isinstance(jar.get("path"), str):
                targets.append(jar["path"])
        report = scan_paths(targets, max_depth=options.max_depth, warnings=warnings)
        return report, None, input_path

    raise TranslationCommandError(f"unsupported rescan input: {input_path.as_posix()}")


def load_scan_report(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read and minimally validate a stage-1 scan_report.json (read-only)."""

    report_path = Path(path)
    try:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise TranslationCommandError(
            f"scan report not found: {report_path.as_posix()}"
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise TranslationCommandError(
            f"cannot read scan report {report_path.as_posix()}: {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise TranslationCommandError(
            f"invalid scan report JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})"
        ) from exc

    if not isinstance(payload, dict):
        raise TranslationCommandError("invalid scan report: top-level value must be an object")
    language_files = payload.get("language_files")
    recommended = payload.get("recommended_source_language")
    jars = payload.get("jars", [])
    if not isinstance(language_files, list) or not isinstance(recommended, dict):
        raise TranslationCommandError(
            "invalid scan report: language_files and recommended_source_language are required"
        )
    if not isinstance(jars, list):
        raise TranslationCommandError("invalid scan report: jars must be an array")

    required = ("jar", "path", "modid", "language", "format", "status")
    for index, record in enumerate(language_files):
        if not isinstance(record, dict):
            raise TranslationCommandError(
                f"invalid scan report: language_files[{index}] is not an object"
            )
        for field in required:
            if not isinstance(record.get(field), str):
                raise TranslationCommandError(
                    f"invalid scan report: language_files[{index}].{field} is missing or not a string"
                )
    return payload


def _build_merged_summary(results: Sequence[dict[str, Any]]) -> dict[str, int]:
    counts = {"translated": 0, "cached": 0, "skipped": 0, "failed": 0}
    errors = 0
    warnings = 0
    for result in results:
        status = result.get("status")
        if status not in counts:
            raise TranslationCommandError(f"unexpected result status: {status!r}")
        counts[status] += 1
        validation = result.get("validation")
        if isinstance(validation, dict):
            errors += len(validation.get("errors", []))
            warnings += len(validation.get("warnings", []))
    return {
        "total_items": len(results),
        "translated": counts["translated"],
        "cached": counts["cached"],
        "skipped": counts["skipped"],
        "failed": counts["failed"],
        "validation_errors": errors,
        "validation_warnings": warnings,
    }


def _top_source_language(
    explicit_source: str | None,
    jobs: Sequence[TranslationItem],
    results: Sequence[dict[str, Any]],
) -> str | None:
    if explicit_source is not None:
        return explicit_source
    # Prefer the source languages of real translation jobs.  Diagnostic skips
    # from --include-status may come from other languages and must not turn an
    # entirely en_us translation into "mixed".
    languages = sorted({job.source_language for job in jobs if job.source_language})
    if not languages:
        languages = sorted(
            {
                result["source_language"]
                for result in results
                if isinstance(result.get("source_language"), str)
                and result["source_language"]
            }
        )
    if len(languages) == 1:
        return languages[0]
    if len(languages) > 1:
        return "mixed"
    return None


def _per_mod_stats(
    results: Sequence[dict[str, Any]],
    jobs: Sequence[TranslationItem] = (),
) -> dict[str, dict[str, Any]]:
    modids = sorted(
        {
            result.get("modid")
            for result in results
            if isinstance(result.get("modid"), str)
        }
    )
    stats: dict[str, dict[str, Any]] = {}
    for modid in modids:
        items = [result for result in results if result.get("modid") == modid]
        languages = sorted(
            {job.source_language for job in jobs if job.modid == modid and job.source_language}
        )
        if not languages:
            languages = sorted(
                {
                    item["source_language"]
                    for item in items
                    if isinstance(item.get("source_language"), str)
                    and item["source_language"]
                }
            )
        source = (
            languages[0]
            if len(languages) == 1
            else ("mixed" if len(languages) > 1 else None)
        )
        counts = {"translated": 0, "cached": 0, "skipped": 0, "failed": 0}
        for item in items:
            if item.get("status") in counts:
                counts[item["status"]] += 1
        stats[modid] = {
            "source": source,
            "target": items[0].get("target_language") if items else None,
            **counts,
        }
    return stats


def _failure_message(result: dict[str, Any]) -> str:
    validation = result.get("validation")
    if isinstance(validation, dict) and validation.get("errors"):
        return "; ".join(
            str(error.get("message", "validation error"))
            for error in validation["errors"]
            if isinstance(error, dict)
        )
    error = result.get("error")
    return str(error) if error else "translation failed"


def _warning_display_parts(item: Mapping[str, Any]) -> tuple[str, str, str]:
    """Display helper for target warnings and glossary conflict records."""

    if "existing_value" in item and "glossary_value" in item:
        return (
            "glossary_conflict",
            str(item.get("key", "")),
            f"existing={item.get('existing_value')!r}; "
            f"glossary={item.get('glossary_value')!r}",
        )
    code = str(item.get("code", "warning"))
    identity = str(
        item.get("key") or item.get("path") or item.get("modid") or ""
    )
    detail = str(item.get("message") or item.get("error_code") or "")
    return code, identity, detail


def _render_api_usage_section(api_usage: dict[str, Any]) -> str:
    cost = api_usage.get("estimated_cost_cny")
    if cost is None:
        cost_line = "- Estimated cost: unknown"
    else:
        cost_line = (
            f"- Estimated cost: {cost} "
            f"{api_usage.get('estimated_cost_currency') or 'CNY'}"
        )
    lines = [
        "## API Usage",
        f"- Backend: {api_usage.get('backend', 'deepseek')}",
        f"- Model: {api_usage.get('model', '')}",
        f"- Prompt version: {api_usage.get('prompt_version', '')}",
        f"- Requests: {api_usage.get('requests', 0)}",
        f"- Successful requests: {api_usage.get('successful_requests', 0)}",
        f"- Failed requests: {api_usage.get('failed_requests', 0)}",
        f"- Prompt tokens: {api_usage.get('prompt_tokens', 0)}",
        f"- Completion tokens: {api_usage.get('completion_tokens', 0)}",
        f"- Total tokens: {api_usage.get('total_tokens', 0)}",
        f"- Cache hit tokens: {api_usage.get('prompt_cache_hit_tokens', 0)}",
        f"- Cache miss tokens: {api_usage.get('prompt_cache_miss_tokens', 0)}",
        cost_line,
        f"- Stopped reason: {api_usage.get('stopped_reason') or 'none'}",
        f"- Usage status: {api_usage.get('usage_status', 'known')}",
    ]
    if api_usage.get("retries"):
        lines.append(f"- Retries: {api_usage.get('retries', 0)}")
    if api_usage.get("json_mode_fallbacks"):
        lines.append(
            f"- JSON mode fallbacks: {api_usage.get('json_mode_fallbacks', 0)}"
        )
    events = api_usage.get("events") or []
    if events:
        lines.append(f"- API events: {', '.join(str(item) for item in events)}")
    if cost is None:
        if api_usage.get("usage_status") in {"unknown", "partial"}:
            lines.append(
                "- Cost note: Token usage is unknown; cannot estimate cost"
            )
        if not api_usage.get("pricing_configured", False):
            lines.append("- Cost note: 未配置完整单价，无法估算费用")
    return "\n".join(lines)


def _render_failed_items_section(results: Sequence[dict[str, Any]]) -> str:
    failed = [item for item in results if item.get("status") == "failed"]
    lines = ["## Failed Items"]
    if not failed:
        lines.extend(["", "无"])
        return "\n".join(lines)
    for item in failed:
        identity = item.get("key")
        if identity is None:
            identity = item.get("source_path")
        message = item.get("error_message") or _failure_message(item)
        lines.extend(
            [
                "",
                f"- modid: {item.get('modid')}",
                f"- key: {identity}",
                f"- error_code: {item.get('error_code', '')}",
                f"- message: {message}",
                f"- retry_count: {item.get('retry_count', 0)}",
            ]
        )
    return "\n".join(lines)


def render_translation_summary(
    payload: dict[str, Any],
    results: Sequence[dict[str, Any]],
    generated_drafts: Sequence[str],
    jobs: Sequence[TranslationItem] = (),
    api_usage: dict[str, Any] | None = None,
    warnings: Sequence[dict[str, Any]] = (),
    draft_statuses: Sequence[dict[str, Any]] = (),
) -> str:
    """Render translation_summary.md using the stage-2 template."""

    summary = payload["summary"]
    source_display = payload.get("source_language") or "无"
    sections: list[str] = ["# Translation Summary"]

    overview = [
        "## Overview",
        f"- Source language: {source_display}",
        f"- Target language: {payload['target_language']}",
        f"- Model: {payload['model_name']}",
        f"- Prompt version: {payload['prompt_version']}",
        f"- Total items: {summary['total_items']}",
        f"- Translated: {summary['translated']}",
        f"- Cached: {summary['cached']}",
        f"- Skipped: {summary['skipped']}",
        f"- Failed: {summary['failed']}",
        f"- Validation errors: {summary['validation_errors']}",
        f"- Validation warnings: {summary['validation_warnings']}",
    ]
    sections.append("\n".join(overview))

    per_mod = ["## Per Mod"]
    stats = _per_mod_stats(results, jobs)
    if not stats:
        per_mod.extend(["", "无"])
    else:
        for modid, item in stats.items():
            per_mod.extend(
                [
                    "",
                    f"### {modid}",
                    f"- Source: {item['source'] or '无'}",
                    f"- Target: {item['target'] or payload['target_language']}",
                    f"- Translated: {item['translated']}",
                    f"- Cached: {item['cached']}",
                    f"- Skipped: {item['skipped']}",
                    f"- Failed: {item['failed']}",
                ]
            )
    sections.append("\n".join(per_mod))

    errors = ["## Errors"]
    failed = [item for item in results if item.get("status") == "failed"]
    if not failed:
        errors.extend(["", "无"])
    else:
        for item in failed:
            identity = item.get("key")
            if identity is None:
                identity = item.get("source_path")
            errors.append(
                f"- {item.get('modid')} / {identity}: {_failure_message(item)}"
            )
    sections.append("\n".join(errors))

    skipped_lines = ["## Skipped Items"]
    skipped = [item for item in results if item.get("status") == "skipped"]
    if not skipped:
        skipped_lines.extend(["", "无"])
    else:
        for item in skipped:
            identity = item.get("key")
            if identity is None:
                identity = item.get("source_path")
            skipped_lines.append(
                f"- {item.get('modid')} / {identity}: {item.get('skip_reason')}"
            )
    sections.append("\n".join(skipped_lines))

    drafts = ["## Generated Drafts"]
    if not generated_drafts:
        drafts.extend(["", "无"])
    else:
        drafts.extend(f"- {draft}" for draft in generated_drafts)
    sections.append("\n".join(drafts))
    write_lines = ["## Draft Writes"]
    if not draft_statuses:
        write_lines.extend(["", "无"])
    else:
        for item in draft_statuses:
            path = item.get("path", "")
            status = item.get("status", "unknown")
            suffix = ""
            if item.get("backup_path"):
                suffix = f" (backup: {item['backup_path']})"
            write_lines.append(f"- {status}: {path}{suffix}")
    sections.append("\n".join(write_lines))
    if warnings:
        warning_lines = ["## Warnings"]
        for item in warnings:
            code, identity, detail = _warning_display_parts(item)
            warning_lines.append(f"- {code} / {identity}: {detail}")
        sections.append("\n".join(warning_lines))
    if api_usage is not None:
        sections.append(_render_api_usage_section(api_usage))
        sections.append(_render_failed_items_section(results))
    return "\n\n".join(sections) + "\n"


def _render_lang_draft(unit: _Unit, translations: dict[str, str]) -> bytes:
    contents = list(unit.lang_contents or [])
    endings = list(unit.lang_endings or [])
    for key, translated in translations.items():
        edit = unit.lang_edits.get(key)
        if edit is None:
            continue
        line_index, eq_index, left, right = edit
        if 0 <= line_index < len(contents):
            contents[line_index] = (
                contents[line_index][: eq_index + 1]
                + left
                + translated
                + right
            )
    return "".join(
        content + ending for content, ending in zip(contents, endings)
    ).encode("utf-8")


def _render_json_draft(
    unit: _Unit, translations: dict[str, str]
) -> bytes:
    """Legacy source-layout JSON renderer imported by stage 4 validation.

    Translation write-back uses the target-inheriting merge renderer below;
    stage 4 still uses this deterministic helper for draft/result consistency.
    """

    original = unit.json_payload or {}
    updated: dict[str, Any] = {}
    for key, value in original.items():
        if key in translations and isinstance(value, str) and value.strip():
            updated[key] = translations[key]
        else:
            updated[key] = value
    return (json.dumps(updated, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _render_draft(unit: _Unit, translations: dict[str, str]) -> bytes:
    """Legacy source-layout renderer used by stage 4; do not remove."""

    if unit.kind == "json":
        return _render_json_draft(unit, translations)
    return _render_lang_draft(unit, translations)


def _ordered_jobs(units: Sequence[_Unit]) -> list[_Job]:
    jobs: list[_Job] = []
    for unit in units:
        for entry in unit.entries:
            if isinstance(entry, _Job):
                jobs.append(entry)
    return jobs


def _resolve_runtime(
    options: TranslationOptions, injected_backend: TranslationBackend | None
) -> tuple[ApiConfig, str, str, str]:
    """Resolve config + CLI overrides into effective backend/model/prompt names."""

    config = load_api_config(options.config_path)
    overrides = {
        "backend": options.backend,
        "api_key_env": options.api_key_env,
        "base_url": options.base_url,
        "batch_size": options.batch_size,
        "max_concurrency": options.max_concurrency,
        "timeout_seconds": options.timeout_seconds,
        "max_retries": options.max_retries,
        "temperature": options.temperature,
        "max_tokens": options.max_tokens,
        "request_interval_seconds": options.request_interval_seconds,
        "max_total_tokens": options.max_total_tokens,
        "max_estimated_cost_cny": options.max_estimated_cost_cny,
    }
    config = apply_api_overrides(config, overrides)
    injected_deepseek = isinstance(injected_backend, DeepSeekTranslator)
    if injected_backend is not None and not injected_deepseek:
        backend_name = "mock"
    elif injected_deepseek:
        backend_name = "deepseek"
    else:
        backend_name = effective_backend(config)
    if backend_name == "mock":
        model_name = (
            options.model_name if options.model_name is not None else MODEL_NAME
        )
        prompt_version = (
            options.prompt_version
            if options.prompt_version is not None
            else PROMPT_VERSION
        )
    else:
        default_model = (
            injected_backend.model_name
            if injected_deepseek and injected_backend is not None
            else config.model
        )
        default_prompt = (
            injected_backend.prompt_version
            if injected_deepseek and injected_backend is not None
            else DEEPSEEK_PROMPT_VERSION
        )
        model_name = (
            options.model_name if options.model_name is not None else default_model
        )
        prompt_version = (
            options.prompt_version
            if options.prompt_version is not None
            else default_prompt
        )
    if not model_name or not prompt_version:
        raise TranslationCommandError(
            "model_name and prompt_version must not be empty"
        )
    return config, backend_name, model_name, prompt_version


def _budget_reached(
    settings: ApiConfig, usage: Any
) -> tuple[bool, str | None]:
    if usage is None:
        return False, None
    return usage.current_budget_state(
        max_total_tokens=settings.max_total_tokens,
        max_estimated_cost_cny=settings.max_estimated_cost_cny,
    )


def _validation_message(validation: dict[str, Any]) -> str:
    errors = validation.get("errors")
    if isinstance(errors, list) and errors:
        return "; ".join(
            str(error.get("message", "validation error"))
            for error in errors
            if isinstance(error, dict)
        )
    return "translation failed validation"


def _api_failure_result(
    item: TranslationItem,
    *,
    error_code: str,
    error_message: str,
    http_status: int | None = None,
    retry_count: int = 0,
    request_id: str | None = None,
    model: str | None = None,
    batch_size: int | None = None,
    translated_text: str | None = None,
    validation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    message = _utf8_safe_text(str(error_message or error_code))
    result = _result_for_item(
        item,
        translated_text=(
            _utf8_safe_text(translated_text)
            if isinstance(translated_text, str)
            else None
        ),
        status="failed",
        cache_hit=False,
        validation=validation
        or {"passed": False, "errors": [], "warnings": []},
        error=f"{error_code}: {message}",
    )
    result.update(
        {
            "error_code": error_code,
            "error_message": message,
            "message": message,
            "http_status": http_status,
            "retry_count": int(retry_count),
            "request_id": request_id,
            "model": model,
            "batch_size": batch_size,
        }
    )
    return result


def _mark_budget_failed(
    jobs: Sequence[_Job],
    *,
    result_map: dict[int, dict[str, Any]],
    detail: str | None,
    model_name: str,
) -> None:
    planned_batch_size = len(jobs)
    for job in jobs:
        result_map[job.job_id] = _api_failure_result(
            job.item,
            error_code="budget_exceeded",
            error_message=(
                "budget_exceeded: request was not sent"
                + (f" ({detail})" if detail else "")
            ),
            http_status=None,
            retry_count=0,
            request_id=None,
            model=model_name,
            batch_size=planned_batch_size,
        )


def _apply_deepseek_outcome(
    batch_jobs: Sequence[_Job],
    outcome: BatchOutcome,
    *,
    result_map: dict[int, dict[str, Any]],
    pending_cache: dict[int, tuple[TranslationItem, str, str]],
    validator: TranslationValidator,
    model_name: str,
) -> None:
    batch_size = outcome.batch_size or len(batch_jobs)
    if outcome.error is not None:
        error = outcome.error
        for job in batch_jobs:
            result_map[job.job_id] = _api_failure_result(
                job.item,
                error_code=error.code,
                error_message=error.message,
                http_status=(
                    error.http_status
                    if error.http_status is not None
                    else outcome.http_status
                ),
                retry_count=outcome.retry_count,
                request_id=error.request_id or outcome.request_id,
                model=error.model or outcome.model or model_name,
                batch_size=batch_size,
            )
        return

    for local_index, job in enumerate(batch_jobs):
        item = job.item
        local = outcome.outcomes.get(local_index)
        if local is None:
            result_map[job.job_id] = _api_failure_result(
                item,
                error_code="missing_translation_result",
                error_message=f"batch outcome omitted index {local_index}",
                http_status=outcome.http_status,
                retry_count=outcome.retry_count,
                request_id=outcome.request_id,
                model=outcome.model or model_name,
                batch_size=batch_size,
            )
            continue

        if local.error_code is not None:
            translated = local.translated_text
            validation: dict[str, Any] = {
                "passed": False,
                "errors": [],
                "warnings": [],
            }
            if isinstance(translated, str):
                validation = validator.validate(
                    item.source_text,
                    translated,
                    format=item.format,
                    target_language=item.target_language,
                )
                if validation["passed"]:
                    validation = {"passed": False, "errors": [], "warnings": []}
            result_map[job.job_id] = _api_failure_result(
                item,
                error_code=local.error_code,
                error_message=local.message or local.error_code,
                http_status=outcome.http_status,
                retry_count=outcome.retry_count,
                request_id=outcome.request_id,
                model=outcome.model or model_name,
                batch_size=batch_size,
                translated_text=(
                    translated if isinstance(translated, str) else None
                ),
                validation=validation,
            )
            continue

        translated = local.translated_text
        if not isinstance(translated, str):
            result_map[job.job_id] = _api_failure_result(
                item,
                error_code="invalid_response_structure",
                error_message="model response did not provide a string translated_text",
                http_status=outcome.http_status,
                retry_count=outcome.retry_count,
                request_id=outcome.request_id,
                model=outcome.model or model_name,
                batch_size=batch_size,
            )
            continue

        validation = validator.validate(
            item.source_text,
            translated,
            format=item.format,
            target_language=item.target_language,
        )
        if validation["passed"]:
            result_map[job.job_id] = _result_for_item(
                item,
                translated_text=translated,
                status="translated",
                cache_hit=False,
                validation=validation,
            )
            pending_cache[job.job_id] = (item, translated, now_iso())
        else:
            result_map[job.job_id] = _api_failure_result(
                item,
                error_code="validation_failed",
                error_message=_validation_message(validation),
                http_status=outcome.http_status,
                retry_count=outcome.retry_count,
                request_id=outcome.request_id,
                model=outcome.model or model_name,
                batch_size=batch_size,
                translated_text=translated,
                validation=validation,
            )


def _existing_translations_for_jobs(
    plan: _TranslationPlan | None, batch_jobs: Sequence[_Job]
) -> dict[str, str]:
    """Full valid existing translations for the mods represented in a batch."""

    if plan is None:
        return {}
    modids = list(dict.fromkeys(job.item.modid for job in batch_jobs))
    existing: dict[str, str] = {}
    for modid in modids:
        existing.update(plan.existing_translations_by_mod.get(modid, {}))
    return existing


def _deepseek_context_for_batch(
    plan: _TranslationPlan | None,
    batch_jobs: Sequence[_Job],
    *,
    settings: ApiConfig,
    force_translate: bool,
) -> dict[str, Any]:
    """Build optional first-version request context for one batch."""

    glossary = getattr(settings, "glossary", {})
    return {
        "existing_translations": _existing_translations_for_jobs(plan, batch_jobs),
        "glossary": dict(glossary) if isinstance(glossary, Mapping) else {},
        # Reserved fields: first version intentionally fixed empty objects.
        "vanilla_reference": {},
        "batch_context": {},
        "force_translate": bool(force_translate),
    }


def _safe_deepseek_batch(
    backend: DeepSeekTranslator,
    batch_jobs: Sequence[_Job],
    *,
    context: Mapping[str, Any] | None = None,
) -> BatchOutcome:
    try:
        return backend.translate_batch(
            [job.item for job in batch_jobs],
            **dict(context or {}),
        )
    except Exception as exc:
        message = _utf8_safe_text(f"{type(exc).__name__}: {exc}")
        api_key = getattr(getattr(backend, "client", None), "_api_key", "")
        if isinstance(api_key, str) and api_key:
            message = message.replace(api_key, "[REDACTED]")
        return BatchOutcome(
            outcomes={},
            retry_count=0,
            http_status=None,
            request_id=None,
            error=DeepSeekError(
                "internal_error", message
            ),
            events=[],
            model=getattr(backend, "model_name", ""),
            batch_size=len(batch_jobs),
        )


def _run_deepseek_batches(
    new_jobs: Sequence[_Job],
    *,
    backend: DeepSeekTranslator,
    settings: ApiConfig,
    validator: TranslationValidator,
    result_map: dict[int, dict[str, Any]],
    pending_cache: dict[int, tuple[TranslationItem, str, str]],
    model_name: str,
    plan: _TranslationPlan | None = None,
    force_translate: bool = False,
) -> None:
    """Batch only cache misses, honouring concurrency and token/cost budgets."""

    if not new_jobs:
        return
    usage = backend.usage
    client = getattr(backend, "client", None)
    if client is not None:
        # Injected translators may have been built before CLI budget options
        # were resolved; enforce the orchestrator's effective budgets inside
        # the client too so retries cannot overshoot them.
        client.max_total_tokens = settings.max_total_tokens
        client.max_estimated_cost_cny = settings.max_estimated_cost_cny
    batch_size = settings.batch_size
    chunks = [
        list(new_jobs[index : index + batch_size])
        for index in range(0, len(new_jobs), batch_size)
    ]
    chunk_contexts = [
        _deepseek_context_for_batch(
            plan,
            chunk,
            settings=settings,
            force_translate=force_translate,
        )
        for chunk in chunks
    ]
    # Budget enforcement is strict: when either budget is configured, send
    # batches one at a time so an in-flight batch cannot overshoot a limit
    # discovered from an earlier response.  Without budgets, use the configured
    # concurrency.
    budgeted = (
        settings.max_total_tokens is not None
        or settings.max_estimated_cost_cny is not None
    )
    max_workers = 1 if budgeted else max(1, settings.max_concurrency)
    hit, detail = _budget_reached(settings, usage)
    if hit:
        usage.set_stopped("budget_exceeded", detail)
        for chunk in chunks:
            _mark_budget_failed(
                chunk,
                result_map=result_map,
                detail=detail,
                model_name=model_name,
            )
        return

    index = 0
    while index < len(chunks):
        hit, detail = _budget_reached(settings, usage)
        if hit:
            usage.set_stopped("budget_exceeded", detail)
            for chunk in chunks[index:]:
                _mark_budget_failed(
                    chunk,
                    result_map=result_map,
                    detail=detail,
                    model_name=model_name,
                )
            return
        group = chunks[index : index + max_workers]
        group_contexts = chunk_contexts[index : index + len(group)]
        if len(group) == 1:
            outcomes = [
                _safe_deepseek_batch(
                    backend, group[0], context=group_contexts[0]
                )
            ]
        else:
            with ThreadPoolExecutor(
                max_workers=min(max_workers, len(group))
            ) as executor:
                futures = [
                    executor.submit(
                        _safe_deepseek_batch, backend, chunk, context=context
                    )
                    for chunk, context in zip(group, group_contexts)
                ]
                outcomes = [future.result() for future in futures]
        for chunk, outcome in zip(group, outcomes):
            _apply_deepseek_outcome(
                chunk,
                outcome,
                result_map=result_map,
                pending_cache=pending_cache,
                validator=validator,
                model_name=model_name,
            )
        index += len(group)
        hit, detail = _budget_reached(settings, usage)
        if hit:
            usage.set_stopped("budget_exceeded", detail)
            for chunk in chunks[index:]:
                _mark_budget_failed(
                    chunk,
                    result_map=result_map,
                    detail=detail,
                    model_name=model_name,
                )
            return


def _unit_target_path(unit: _Unit) -> str:
    for entry in unit.entries:
        if isinstance(entry, _Job):
            return entry.item.target_path
        if isinstance(entry, dict) and isinstance(entry.get("target_path"), str):
            return entry["target_path"]
    return (
        _derive_target_path(
            unit.record.get("path") if isinstance(unit.record, dict) else None,
            unit.target_language,
            unit.kind,
        )
        or ""
    )


def _unit_source_key_order(unit: _Unit) -> list[str]:
    if unit.kind == "json" and isinstance(unit.json_payload, dict):
        return list(unit.json_payload.keys())
    keys: list[str] = []
    for entry in unit.entries:
        if isinstance(entry, _Job):
            key = entry.item.key
        elif isinstance(entry, dict):
            key = entry.get("key")
        else:
            continue
        if isinstance(key, str) and key not in keys:
            keys.append(key)
    return keys


def _unit_source_value(unit: _Unit, key: str) -> str | None:
    for entry in unit.entries:
        if isinstance(entry, _Job) and entry.item.key == key:
            return entry.item.source_text
    edit = unit.lang_edits.get(key)
    if edit is not None and unit.lang_contents:
        last, last_eq, _left, _right = edit
        try:
            raw = unit.lang_contents[last][last_eq + 1 :]
        except (IndexError, TypeError):
            raw = ""
        return raw.strip()
    if isinstance(unit.json_payload, dict):
        value = unit.json_payload.get(key)
        if isinstance(value, str):
            return value
    return None


def _validation_error_code(validation: dict[str, Any]) -> str:
    errors = validation.get("errors") if isinstance(validation, dict) else None
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            code = first.get("code")
            if isinstance(code, str) and code:
                return code
    return "target_validation_failed"


def _validation_error_message(validation: dict[str, Any]) -> str:
    errors = validation.get("errors") if isinstance(validation, dict) else None
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, dict) and isinstance(item.get("message"), str):
                return item["message"]
    return "existing target value failed validation"


def _is_untranslated_validation(
    validation: dict[str, Any], source_text: str | None, target_text: str
) -> bool:
    if isinstance(source_text, str) and source_text and target_text == source_text:
        return True
    warnings = validation.get("warnings") if isinstance(validation, dict) else None
    if isinstance(warnings, list):
        for warning in warnings:
            if isinstance(warning, dict) and warning.get("code") == "untranslated_text":
                return True
    return False


def _looks_like_mojibake(value: str) -> bool:
    """Detect common replacement/garbled text that must not be inherited.

    This is intentionally conservative: it only flags explicit replacement
    markers, known Chinese mojibake artifacts, disallowed control characters,
    or strings that are reversible UTF-8-misdecoded text.  Normal Chinese,
    ASCII names, placeholders and mixed localization strings are unaffected.
    """

    if not isinstance(value, str) or not value:
        return False
    if "\ufffd" in value or "锟斤拷" in value or "烫烫烫" in value or "屯屯屯" in value:
        return True
    if any(ord(char) < 32 and char not in "\t\n\r" for char in value):
        return True
    for encoding in ("latin-1", "cp1252"):
        try:
            repaired = value.encode(encoding).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if repaired and repaired != value and any(ord(char) > 127 for char in repaired):
            return True
    return False


def _detect_json_target_style(raw_bytes: bytes) -> dict[str, Any]:
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = ""
    newline = "\r\n" if "\r\n" in text else ("\r" if "\r" in text else "\n")
    match = re.search(r"\{\s*(?:\r\n|\n|\r)([ \t]+)\"", text)
    indent = match.group(1) if match else None
    return {
        "bom": raw_bytes.startswith(codecs.BOM_UTF8),
        "newline": newline,
        "indent": indent,
        "trailing_newline": text.endswith(("\n", "\r")),
        "ensure_ascii": bool(
            text
            and text.isascii()
            and re.search(r"\\u[0-9a-fA-F]{4}", text)
        ),
    }


def _decode_utf8_target(raw_bytes: bytes) -> str | None:
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _read_target_file_state(
    unit: _Unit, unit_index: int, path: Path
) -> _TargetState:
    relative = unit.draft_relative
    state = _TargetState(
        unit_index=unit_index,
        path=path,
        relative=relative,
        fmt=unit.kind,
        source="invalid",
        exists=True,
        valid_file=False,
    )
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        state.error_code = "target_unreadable"
        state.error_message = str(exc)
        return state
    state.raw_bytes = raw_bytes
    state.bom = raw_bytes.startswith(codecs.BOM_UTF8)
    if unit.kind == "json":
        text = _decode_utf8_target(raw_bytes)
        if text is None:
            state.error_code = "target_encoding_error"
            state.error_message = "existing target JSON is not valid UTF-8"
            return state
        state.raw_text = text
        try:
            payload = json.loads(text, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError, RecursionError) as exc:
            state.error_code = "target_parse_error"
            state.error_message = str(exc)
            return state
        if not isinstance(payload, dict):
            state.error_code = "target_not_object"
            state.error_message = "existing target JSON must be an object"
            return state
        state.raw_entries = list(payload.items())
        state.order = list(payload.keys())
        state.usable = {
            key: value
            for key, value in payload.items()
            if isinstance(value, str) and value.strip()
        }
        state.raw_text = text
        state.raw_bytes = raw_bytes
        state.source = "file"
        state.valid_file = True
        style = _detect_json_target_style(raw_bytes)
        state.bom = style["bom"]
        state.newline = style["newline"]
        state.indent = style["indent"]
        state.trailing_newline = style["trailing_newline"]
        state.ensure_ascii = style["ensure_ascii"]
        return state

    text = _decode_lang_source(raw_bytes, unit.record or {})
    if text is None or not _is_utf8_encodable(text):
        state.error_code = "target_encoding_error"
        state.error_message = "existing target .lang file could not be decoded"
        return state
    contents, endings, records, order = _parse_lang_source(text)
    state.raw_text = text
    state.raw_bytes = raw_bytes
    state.lang_contents = contents
    state.lang_endings = endings
    state.lang_records = records
    state.order = list(order)
    state.raw_entries = [
        (key, str(records[key].get("core", ""))) for key in order
    ]
    state.usable = {
        key: str(records[key].get("core", ""))
        for key in order
        if str(records[key].get("core", "")).strip()
    }
    state.source = "file"
    state.valid_file = True
    return state


def _load_previous_results(output_dir: Path) -> dict[str, Any] | None:
    path = output_dir / "translation_results.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _matching_fallback_entries(
    unit: _Unit,
    results_payload: dict[str, Any] | None,
) -> list[tuple[str, str]]:
    """Return exact modid/target_language/key fallback entries for one unit."""

    if not isinstance(results_payload, dict):
        return []
    raw_results = results_payload.get("results")
    if not isinstance(raw_results, list):
        return []
    source_values = {
        key: _unit_source_value(unit, key) for key in _unit_source_key_order(unit)
    }
    source_values = {
        key: value for key, value in source_values.items() if isinstance(value, str)
    }
    target_path = _unit_target_path(unit).replace("\\", "/")
    entries: list[tuple[str, str]] = []
    positions: dict[str, int] = {}
    for result in raw_results:
        if not isinstance(result, dict):
            continue
        if result.get("modid") != unit.modid:
            continue
        if _normalise_language(result.get("target_language")) != unit.target_language:
            continue
        key = result.get("key")
        if not isinstance(key, str):
            continue
        if result.get("status") not in {"translated", "cached"}:
            continue
        text = result.get("translated_text")
        if not isinstance(text, str):
            continue
        result_format = result.get("format")
        if isinstance(result_format, str) and result_format and result_format != unit.kind:
            continue
        if (
            isinstance(result.get("source_text"), str)
            and key in source_values
            and result["source_text"] != source_values[key]
        ):
            # Stale result from a different source text/run must not inherit.
            continue
        result_target_path = result.get("target_path")
        if (
            isinstance(result_target_path, str)
            and result_target_path
            and target_path
            and result_target_path.replace("\\", "/") != target_path
        ):
            continue
        if key in positions:
            entries[positions[key]] = (key, text)
        else:
            positions[key] = len(entries)
            entries.append((key, text))
    return entries


def _state_from_fallback(
    unit: _Unit,
    unit_index: int,
    entries: list[tuple[str, str]],
) -> _TargetState:
    path = unit.draft_path
    state = _TargetState(
        unit_index=unit_index,
        path=path,
        relative=unit.draft_relative,
        fmt=unit.kind,
        source="translation_results",
        exists=False,
        valid_file=False,
    )
    state.raw_entries = list(entries)
    state.order = [key for key, _value in entries]
    state.usable = {key: value for key, value in entries if value.strip()}
    return state


def _read_target_states(
    units: Sequence[_Unit],
    *,
    output_dir: Path,
) -> dict[int, _TargetState]:
    previous_results = _load_previous_results(output_dir)
    states: dict[int, _TargetState] = {}
    for index, unit in enumerate(units):
        if unit.kind not in {"json", "lang"} or unit.draft_path is None:
            continue
        path = unit.draft_path
        if path.exists():
            states[index] = _read_target_file_state(unit, index, path)
            continue
        fallback = _matching_fallback_entries(unit, previous_results)
        if fallback:
            states[index] = _state_from_fallback(unit, index, fallback)
        else:
            states[index] = _TargetState(
                unit_index=index,
                path=path,
                relative=unit.draft_relative,
                fmt=unit.kind,
                source="none",
                exists=False,
                valid_file=False,
                raw_bytes=None,
            )
    return states


def _load_target_baseline_manifest(output_dir: Path) -> dict[str, list[str]]:
    """Load recorded original-target key sets (provenance for second runs)."""

    path = output_dir / TARGET_BASELINE_FILENAME
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return {}
    raw_targets = payload.get("targets")
    if not isinstance(raw_targets, dict):
        return {}
    targets: dict[str, list[str]] = {}
    for relative, keys in raw_targets.items():
        if not isinstance(relative, str) or not isinstance(keys, list):
            continue
        clean = [key for key in keys if isinstance(key, str)]
        if clean:
            targets[relative] = list(dict.fromkeys(clean))
    return targets


def _load_original_snapshot_keys(
    unit: _Unit,
    *,
    output_dir: Path,
    translatable_count: int,
) -> set[str] | None:
    """Resolve an optional legacy ``original_<target>.<ext>`` snapshot.

    Real manual workflows often keep the pre-translation target next to the
    output reports.  When present it is the authoritative provenance for
    which target keys pre-existed (even when a later cached value happens to
    be textually identical).  The automatically written baseline manifest is
    preferred; this snapshot only seeds it for an existing output directory.
    """

    if unit.draft_path is None:
        return None
    name = f"original_{unit.target_language}.{unit.kind}"
    candidates: list[Path] = []
    if translatable_count == 1:
        candidates.append(output_dir / name)
    candidates.extend(
        [
            output_dir / f"original_{_safe_component(unit.modid, 'unknown_mod')}_{unit.target_language}.{unit.kind}",
            unit.draft_path.parent / name,
        ]
    )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if unit.kind == "json":
            text = _decode_utf8_target(raw)
            if text is None:
                continue
            try:
                payload = json.loads(text, parse_constant=_reject_json_constant)
            except (json.JSONDecodeError, ValueError, RecursionError):
                continue
            if isinstance(payload, dict):
                return {key for key in payload if isinstance(key, str)}
        else:
            text = _decode_lang_source(raw, unit.record or {})
            if text is None:
                continue
            _contents, _endings, _records, order = _parse_lang_source(text)
            return set(order)
    return None


def _write_target_baseline(
    output_dir: Path, plan: _TranslationPlan
) -> None:
    """Persist original-target key provenance after a real (non-dry) run."""

    targets: dict[str, list[str]] = {
        relative: list(keys)
        for relative, keys in plan.baseline_manifest.items()
    }
    changed = False
    for index, keys in plan.recorded_baseline_keys.items():
        state = plan.target_states.get(index)
        if state is None:
            continue
        relative = state.relative or (
            state.path.as_posix() if state.path is not None else None
        )
        if not relative:
            continue
        if keys:
            existing = targets.get(relative)
            ordered = [
                key
                for key in (
                    state.order
                    + [key for key in keys if key not in state.order]
                )
                if key in keys
            ]
            if existing is None or set(existing) != set(keys):
                targets[relative] = ordered
                changed = True
        elif relative not in targets:
            # Keep an explicitly empty baseline for a target that existed but
            # had no usable original values (all placeholder/invalid).
            continue
    baseline_path = output_dir / TARGET_BASELINE_FILENAME
    if not targets:
        return
    if not changed and baseline_path.is_file():
        return
    _write_json_file(
        baseline_path,
        {"version": 1, "targets": {key: targets[key] for key in sorted(targets)}},
    )


def _existing_target_result(
    item: TranslationItem,
    *,
    target_value: str,
    validation: dict[str, Any],
) -> dict[str, Any]:
    result = _result_for_item(
        item,
        translated_text=target_value,
        status="cached",
        cache_hit=False,
        validation=validation,
    )
    result["classification"] = "existing_target"
    return result


def _target_invalid_warning(
    unit: _Unit,
    classification: _KeyClassification,
    state: _TargetState,
) -> dict[str, Any]:
    return {
        "code": "existing_target_invalid",
        "modid": unit.modid,
        "target_language": unit.target_language,
        "key": classification.key,
        "path": state.relative,
        "error_code": classification.target_error_code,
        "message": classification.target_error_message,
        "action": "queued_for_translation",
    }


def _build_translation_plan(
    units: Sequence[_Unit],
    *,
    output_dir: Path,
    options: TranslationOptions,
    cache: TranslationCache,
    validator: TranslationValidator,
    glossary: Mapping[str, str] | None = None,
) -> _TranslationPlan:
    """Read existing targets, classify every source key and select work once.

    Both ``--dry-run`` and the real run consume the returned plan; there is no
    second cache/target classification implementation.
    """

    plan = _TranslationPlan(units=units)
    glossary_context = {
        key: value
        for key, value in (glossary or {}).items()
        if isinstance(key, str) and isinstance(value, str)
    }
    states = _read_target_states(units, output_dir=output_dir)
    plan.target_states = states
    plan.baseline_manifest = _load_target_baseline_manifest(output_dir)
    translatable_indices = [
        index
        for index, unit in enumerate(units)
        if unit.kind in {"json", "lang"}
        and unit.draft_path is not None
        and index in states
    ]
    for index in translatable_indices:
        state = states[index]
        relative = state.relative or (
            state.path.as_posix() if state.path is not None else ""
        )
        if relative in plan.baseline_manifest:
            baseline = set(plan.baseline_manifest[relative])
            plan.baseline_keys[index] = baseline
            plan.recorded_baseline_keys[index] = set(baseline)
            continue
        snapshot = _load_original_snapshot_keys(
            units[index],
            output_dir=output_dir,
            translatable_count=len(translatable_indices),
        )
        if snapshot is not None:
            plan.baseline_keys[index] = set(snapshot)
            plan.recorded_baseline_keys[index] = set(snapshot)
    plan.has_any_target = any(
        state.source in {"file", "translation_results", "invalid"}
        for state in states.values()
    )
    target_warnings: list[dict[str, Any]] = []
    invalid_warnings: list[dict[str, Any]] = []

    for index, state in states.items():
        if state.source != "invalid":
            continue
        target_warnings.append(
            {
                "code": "target_file_invalid",
                "modid": units[index].modid,
                "target_language": units[index].target_language,
                "path": state.relative,
                "error_code": state.error_code or "target_file_invalid",
                "message": state.error_message or "existing target file was ignored",
                "action": "ignored_using_source_keys",
            }
        )

    total_source_keys = 0
    existing_target_source = 0
    placeholder_count = 0
    invalid_count = 0
    cached_count = 0
    extra_valid_count = 0
    final_draft_keys = 0
    total_translatable_items = 0
    planned_candidates: list[_Job] = []

    for index, unit in enumerate(units):
        state = states.get(index)
        if state is None or unit.kind not in {"json", "lang"}:
            continue
        source_keys = _unit_source_key_order(unit)
        source_key_set = set(source_keys)
        total_source_keys += len(source_keys)
        existing_target_source_for_unit = 0
        baseline_keys = plan.baseline_keys.get(index, set())
        unit_classifications: list[_KeyClassification] = []
        jobs = [entry for entry in unit.entries if isinstance(entry, _Job)]
        jobs_by_key = {job.item.key: job for job in jobs}
        total_translatable_items += len(jobs)

        for key in source_keys:
            job = jobs_by_key.get(key)
            source_text = (
                job.item.source_text
                if job is not None
                else _unit_source_value(unit, key)
            )
            target_present = key in state.usable
            target_value = state.usable.get(key)
            target_validation: dict[str, Any] | None = None
            target_error_code: str | None = None
            target_error_message: str | None = None
            target_label: str | None = None
            if target_present and target_value is not None:
                target_validation = validator.validate(
                    source_text if isinstance(source_text, str) else "",
                    target_value,
                    format=unit.kind,
                    target_language=unit.target_language,
                )
                if _is_untranslated_validation(
                    target_validation,
                    source_text if isinstance(source_text, str) else None,
                    target_value,
                ):
                    target_label = "existing_english_placeholder"
                elif _looks_like_mojibake(target_value):
                    target_label = "existing_target_invalid"
                    target_error_code = "mojibake"
                    target_error_message = (
                        "existing target value looks like garbled text (mojibake)"
                    )
                elif target_validation.get("errors") or not target_validation.get(
                    "passed", True
                ):
                    target_label = "existing_target_invalid"
                    target_error_code = _validation_error_code(target_validation)
                    target_error_message = _validation_error_message(target_validation)
                else:
                    target_label = "existing_target"

            cached_entry: dict[str, Any] | None = None
            cache_value: str | None = None
            cache_validation: dict[str, Any] | None = None
            cache_is_valid = False
            if job is not None and not options.force_translate:
                cached_entry = cache.get_entry(
                    job.item.modid,
                    job.item.key,
                    job.item.source_text,
                    job.item.target_language,
                )
                if cached_entry is not None:
                    candidate = cached_entry.get("translated_text")
                    if isinstance(candidate, str) and candidate.strip():
                        cache_validation = validator.validate(
                            job.item.source_text,
                            candidate,
                            format=job.item.format,
                            target_language=job.item.target_language,
                        )
                        if (
                            not cache_validation.get("errors")
                            and cache_validation.get("passed", True)
                            and not _is_untranslated_validation(
                                cache_validation,
                                job.item.source_text,
                                candidate,
                            )
                            and not _looks_like_mojibake(candidate)
                        ):
                            cache_is_valid = True
                            cache_value = candidate
                        else:
                            cache_key = cache.cache_key_for(
                                job.item.modid,
                                job.item.key,
                                job.item.source_text,
                                job.item.target_language,
                            )
                            plan.cache_invalid_keys.append(cache_key)
                    else:
                        cache_key = cache.cache_key_for(
                            job.item.modid,
                            job.item.key,
                            job.item.source_text,
                            job.item.target_language,
                        )
                        plan.cache_invalid_keys.append(cache_key)

            if target_label is not None:
                if target_label == "existing_target":
                    if key in baseline_keys:
                        # Provenance: a key present before any cache/materialised
                        # merge stays existing_target even if its text equals a
                        # later cache entry.
                        label = "existing_target"
                    elif cache_is_valid and cache_value == target_value:
                        label = "cached"
                    else:
                        label = "existing_target"
                else:
                    label = target_label
            elif cache_is_valid:
                label = "cached"
            elif job is not None:
                label = "to_translate"
            else:
                label = "skipped_source"

            classification = _KeyClassification(
                unit_index=index,
                job_id=job.job_id if job is not None else None,
                modid=unit.modid,
                target_language=unit.target_language,
                key=key,
                source_text=source_text if isinstance(source_text, str) else None,
                label=label,
                target_value=target_value,
                target_validation=target_validation,
                target_error_code=target_error_code,
                target_error_message=target_error_message,
                cache_value=cache_value,
                cache_validation=cache_validation,
            )
            plan.classifications.append(classification)
            unit_classifications.append(classification)
            if job is not None:
                plan.by_job[job.job_id] = classification

            if label == "existing_target":
                existing_target_source_for_unit += 1
            elif label == "existing_english_placeholder":
                placeholder_count += 1
            elif label == "existing_target_invalid":
                invalid_count += 1
                invalid_warnings.append(
                    _target_invalid_warning(unit, classification, state)
                )
            elif label == "cached":
                cached_count += 1

            if job is None:
                continue
            if label == "existing_target":
                # Already a usable target; only force retranslates it.
                continue
            if label == "cached":
                # Reused without an API call; force overrides this selection.
                continue
            planned_candidates.append(job)

        existing_target_source += existing_target_source_for_unit

        # Full, read-only existing-translation context for this target file.
        # It reuses exactly the target reader and valid-existing classification
        # above: only valid non-placeholder, non-invalid (and non-mojibake)
        # strings are injected; missing/empty/English/garbled values are not.
        unit_existing: dict[str, str] = {}
        for classification in unit_classifications:
            if (
                isinstance(classification.target_value, str)
                and classification.label in {"existing_target", "cached"}
                and isinstance(classification.target_validation, dict)
                and not classification.target_validation.get("errors")
                and classification.target_validation.get("passed", True)
                and not _is_untranslated_validation(
                    classification.target_validation,
                    classification.source_text,
                    classification.target_value,
                )
                and not _looks_like_mojibake(classification.target_value)
            ):
                unit_existing[classification.key] = classification.target_value
        for extra_key, extra_value in state.usable.items():
            if extra_key in source_key_set or _looks_like_mojibake(extra_value):
                continue
            unit_existing[extra_key] = extra_value
        existing_translations = {
            key: unit_existing[key] for key in state.order if key in unit_existing
        }
        plan.existing_translations_by_mod.setdefault(str(unit.modid or ""), {}).update(
            existing_translations
        )

        if index not in plan.recorded_baseline_keys:
            # First discovery of this target path: remember only genuinely
            # usable target keys that pre-existed.  Placeholder/invalid keys
            # are not "original valid Chinese" and may become cached results
            # after they are repaired.  Target-only extras are kept too.
            derived: set[str] = set()
            for classification in unit_classifications:
                if (
                    classification.target_value is not None
                    and classification.label in {"existing_target", "cached"}
                ):
                    derived.add(classification.key)
            for extra_key in state.usable:
                if (
                    extra_key not in source_key_set
                    and not _looks_like_mojibake(state.usable[extra_key])
                ):
                    derived.add(extra_key)
            plan.recorded_baseline_keys[index] = derived

        # Target-only keys are never source jobs.  They stay in the merged
        # draft (and are counted here) but are deliberately not invented as
        # translation results: stage 4 validates result keys against the
        # original source JAR and would reject a target-only key as unknown.
        for extra_key in state.order:
            if extra_key in source_key_set:
                continue
            raw_value = state.usable.get(extra_key)
            if raw_value is None:
                continue
            if _looks_like_mojibake(raw_value):
                continue
            extra_valid_count += 1

        # Non-string/empty target values are ignored, so only usable target
        # keys can add extra target-only positions to the merged draft.
        final_draft_keys += len(source_key_set | set(state.usable.keys()))

    # Force retranslates every non-empty source job, including both existing
    # targets and cache hits.  Unselected jobs are still reported as reused
    # existing targets when they have a usable old value and are not replaced.
    all_jobs = _ordered_jobs(units)
    if options.force_translate:
        candidate_jobs = list(all_jobs)
    else:
        candidate_jobs = planned_candidates

    # Preserve source order for plans even though classifications are built per
    # unit; both lists contain the same _Job objects.
    candidate_ids = {job.job_id for job in candidate_jobs}
    candidate_jobs = [job for job in all_jobs if job.job_id in candidate_ids]
    if options.limit is None:
        plan.planned_jobs = candidate_jobs
    else:
        plan.planned_jobs = candidate_jobs[: options.limit]
    plan.planned_ids = {job.job_id for job in plan.planned_jobs}

    # Cache hits are always reused (the limit only bounds new work).  Under
    # --force-translate the cache is ignored entirely.
    if not options.force_translate:
        plan.hit_ids = {
            job_id
            for job_id, classification in plan.by_job.items()
            if classification.label == "cached"
        }

    # Jobs whose usable target value is reused without consuming an API slot:
    # normal existing_target jobs, plus target-valid jobs skipped by a forced
    # --limit.  They get a cached-style result with classification=existing_target.
    for job in all_jobs:
        job_id = job.job_id
        if job_id in plan.planned_ids or job_id in plan.hit_ids:
            continue
        classification = plan.by_job.get(job_id)
        if classification is None:
            continue
        if classification.label == "existing_target" or (
            options.force_translate
            and classification.target_value is not None
            and classification.label in {"existing_target", "cached"}
        ):
            plan.existing_target_job_ids.add(job_id)

    plan.selected_ids = (
        set(plan.hit_ids) | set(plan.planned_ids) | set(plan.existing_target_job_ids)
    )

    # Pre-fill cache hits and reused existing targets.  Planned jobs are filled
    # by the shared execution pass.
    for job in all_jobs:
        job_id = job.job_id
        classification = plan.by_job.get(job_id)
        if classification is None:
            continue
        if job_id in plan.hit_ids:
            result = _result_for_item(
                job.item,
                translated_text=classification.cache_value,
                status="cached",
                cache_hit=True,
                validation=classification.cache_validation or _empty_validation(),
            )
            result["classification"] = "cached"
            plan.prefilled_results[job_id] = result
        elif job_id in plan.existing_target_job_ids:
            assert classification.target_value is not None
            result = _existing_target_result(
                job.item,
                target_value=classification.target_value,
                validation=classification.target_validation or _empty_validation(),
            )
            plan.prefilled_results[job_id] = result

    existing_for_conflicts: dict[str, str] = {}
    for modid in sorted(plan.existing_translations_by_mod):
        for key, value in plan.existing_translations_by_mod[modid].items():
            existing_for_conflicts.setdefault(key, value)
    glossary_conflicts: list[dict[str, str]] = []
    for key in sorted(glossary_context):
        existing_value = existing_for_conflicts.get(key)
        glossary_value = glossary_context[key]
        if existing_value is not None and existing_value != glossary_value:
            glossary_conflicts.append(
                {
                    "key": key,
                    "existing_value": existing_value,
                    "glossary_value": glossary_value,
                }
            )
    plan.glossary_conflicts = glossary_conflicts
    plan.warnings = [*target_warnings, *invalid_warnings, *glossary_conflicts]
    plan.counts = {
        "total_source_keys": total_source_keys,
        "existing_target_keys": existing_target_source + extra_valid_count,
        "existing_target_source_keys": existing_target_source,
        "existing_english_placeholder_keys": placeholder_count,
        "existing_invalid_target_keys": invalid_count,
        "cached_keys": cached_count,
        "planned_items": len(plan.planned_jobs),
        "planned_batches": 0,
        "extra_target_keys": extra_valid_count,
        "final_draft_keys": final_draft_keys,
        "total_translatable_items": total_translatable_items,
        "selected_items": len(plan.selected_ids),
    }
    return plan


def _execute_planned_jobs(
    plan: _TranslationPlan,
    *,
    cache: TranslationCache,
    backend: TranslationBackend,
    validator: TranslationValidator,
    options: TranslationOptions,
    settings: ApiConfig,
    backend_name: str,
    model_name: str,
) -> tuple[
    dict[int, dict[str, Any]],
    dict[int, tuple[TranslationItem, str, str]],
    set[int],
]:
    """Execute only the planned new jobs; cache hits/reused targets are prefilled."""

    result_map: dict[int, dict[str, Any]] = dict(plan.prefilled_results)
    pending_cache: dict[int, tuple[TranslationItem, str, str]] = {}
    new_jobs = plan.planned_jobs

    # A cache entry that failed validation is treated as corrupt in the real
    # run (which may back up the old cache on save); dry-run never mutates it.
    for cache_key in plan.cache_invalid_keys:
        cache.invalidate(cache_key, corrupt=True)

    if backend_name == "deepseek" and isinstance(backend, DeepSeekTranslator):
        _run_deepseek_batches(
            new_jobs,
            backend=backend,
            settings=settings,
            validator=validator,
            result_map=result_map,
            pending_cache=pending_cache,
            model_name=model_name,
            plan=plan,
            force_translate=options.force_translate,
        )
    else:
        for job in new_jobs:
            item = job.item
            try:
                backend_result = backend.translate(item)
                translated_text = backend_result.translated_text
                if not isinstance(translated_text, str):
                    raise TypeError("backend returned a non-string translated_text")
            except Exception as exc:
                result_map[job.job_id] = _result_for_item(
                    item,
                    translated_text=None,
                    status="failed",
                    cache_hit=False,
                    validation={"passed": False, "errors": [], "warnings": []},
                    error=_utf8_safe_text(f"translation backend failed: {exc}"),
                )
                continue

            validation = validator.validate(
                item.source_text,
                translated_text,
                format=item.format,
                target_language=item.target_language,
            )
            if validation["passed"]:
                result_map[job.job_id] = _result_for_item(
                    item,
                    translated_text=translated_text,
                    status="translated",
                    cache_hit=False,
                    validation=validation,
                )
                pending_cache[job.job_id] = (
                    item,
                    translated_text,
                    now_iso(),
                )
            else:
                stored_text = _utf8_safe_text(translated_text)
                result_map[job.job_id] = _result_for_item(
                    item,
                    translated_text=stored_text,
                    status="failed",
                    cache_hit=False,
                    validation=validation,
                )
    return result_map, pending_cache, set(plan.selected_ids)


def _plan_needs_api_call(
    plan: _TranslationPlan,
    *,
    options: TranslationOptions,
    settings: ApiConfig,
) -> bool:
    """Read-only precheck over the shared plan (no second classification)."""

    if not plan.planned_jobs or options.limit == 0:
        return False
    if settings.max_total_tokens is not None and settings.max_total_tokens <= 0:
        return False
    if (
        settings.max_estimated_cost_cny is not None
        and settings.max_estimated_cost_cny <= 0
    ):
        return False
    return True


def _dump_json_with_target_style(
    payload: dict[str, Any], state: _TargetState
) -> bytes:
    indent: int | str | None = None
    if state.indent is not None:
        indent = 2 if state.indent == "  " else state.indent

    def dump(ensure_ascii: bool) -> str:
        if indent is not None:
            return json.dumps(payload, ensure_ascii=ensure_ascii, indent=indent)
        return json.dumps(
            payload, ensure_ascii=ensure_ascii, separators=(",", ":")
        )

    text = dump(state.ensure_ascii)
    newline = state.newline or "\n"
    if newline != "\n":
        text = text.replace("\n", newline)
    if state.trailing_newline:
        text += newline
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:
        # A pre-existing invalid target JSON string may contain a lone
        # surrogate.  Keep it representable as a JSON escape instead of
        # failing the atomic write or corrupting the old target.
        text = dump(True)
        if newline != "\n":
            text = text.replace("\n", newline)
        if state.trailing_newline:
            text += newline
        raw = text.encode("utf-8")
    if state.bom:
        raw = codecs.BOM_UTF8 + raw
    return raw


def _merged_json_payload(
    unit: _Unit,
    state: _TargetState,
    translations: dict[str, str],
) -> dict[str, Any]:
    """Merge source order/new translations with the complete old target."""

    source_payload = unit.json_payload or {}
    source_keys = list(source_payload.keys())
    source_set = set(source_keys)
    raw_map = {key: value for key, value in state.raw_entries}
    merged: dict[str, Any] = {}

    # Existing target keys stay in their original positions.  For a source key
    # whose old target value was ignored (empty/whitespace/non-string), the
    # source/translated value replaces it; values for target-only keys are
    # preserved only when they are accepted non-empty strings.
    for key in state.order:
        if key in source_set:
            if key in translations:
                merged[key] = translations[key]
            elif key in state.usable:
                merged[key] = state.usable[key]
            else:
                merged[key] = source_payload[key]
        elif key in state.usable:
            merged[key] = raw_map.get(key)

    # New source keys (missing from the target) follow target order, retaining
    # their source-file order; failed/unselected values stay English placeholders.
    for key in source_keys:
        if key in merged:
            continue
        if key in translations:
            merged[key] = translations[key]
        else:
            merged[key] = source_payload[key]
    return merged


def _render_merged_json_draft(
    unit: _Unit,
    state: _TargetState,
    translations: dict[str, str],
) -> bytes:
    payload = _merged_json_payload(unit, state, translations)
    if state.source == "translation_results" or (
        state.source == "file" and state.valid_file
    ):
        return _dump_json_with_target_style(payload, state)
    default_state = _TargetState(
        unit_index=state.unit_index,
        path=state.path,
        relative=state.relative,
        fmt=state.fmt,
    )
    return _dump_json_with_target_style(payload, default_state)


def _replace_lang_line_value(
    contents: list[str],
    record: dict[str, Any],
    value: str,
) -> None:
    line_index = int(record["last"])
    if not (0 <= line_index < len(contents)):
        return
    eq_index = int(record["last_eq"])
    line = contents[line_index]
    left = str(record.get("left", ""))
    right = str(record.get("right", ""))
    contents[line_index] = line[: eq_index + 1] + left + value + right


def _render_merged_lang_target_draft(
    unit: _Unit,
    state: _TargetState,
    translations: dict[str, str],
) -> bytes:
    contents = list(state.lang_contents)
    endings = list(state.lang_endings)
    records = state.lang_records
    source_keys = _unit_source_key_order(unit)
    source_set = set(source_keys)
    to_append: list[str] = []

    for key in source_keys:
        source_value = _unit_source_value(unit, key)
        translation = translations.get(key)
        record = records.get(key)
        if record is not None:
            core = state.usable.get(key)
            if translation is not None:
                if core == translation:
                    continue
                _replace_lang_line_value(contents, record, translation)
            elif core is not None:
                # Valid, placeholder or invalid non-empty old target: keep it
                # verbatim when no new successful translation participates.
                continue
            elif source_value is not None:
                # Empty target value was ignored; keep the draft complete.
                _replace_lang_line_value(contents, record, source_value)
        else:
            if source_value is None:
                continue
            to_append.append(f"{key}={translation if translation is not None else source_value}")

    if to_append:
        newline = next((ending for ending in endings if ending), None)
        if newline is None:
            newline = "\r\n" if "\r\n" in (state.raw_text or "") else "\n"
        if contents and not endings[-1]:
            endings[-1] = newline
        for line in to_append:
            contents.append(line)
            endings.append(newline)

    text = "".join(content + ending for content, ending in zip(contents, endings))
    if state.bom:
        text = "\ufeff" + text
    return text.encode("utf-8")


def _render_lang_with_fallback_or_source(
    unit: _Unit,
    state: _TargetState,
    translations: dict[str, str],
) -> bytes:
    merged_translations = dict(translations)
    source_keys = _unit_source_key_order(unit)
    source_set = set(source_keys)
    if state.source == "translation_results":
        for key in source_keys:
            if key not in merged_translations and key in state.usable:
                merged_translations[key] = state.usable[key]
    rendered = _render_lang_draft(unit, merged_translations)
    if state.source != "translation_results":
        return rendered
    extras = [
        (key, value)
        for key, value in state.raw_entries
        if key not in source_set and isinstance(value, str) and value.strip()
    ]
    if not extras:
        return rendered
    text = rendered.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    if text and not text.endswith(("\n", "\r")):
        text += newline
    for key, value in extras:
        text += f"{key}={value}{newline}"
    return text.encode("utf-8")


def _render_merged_draft(
    unit: _Unit,
    state: _TargetState,
    translations: dict[str, str],
) -> bytes:
    if unit.kind == "json":
        return _render_merged_json_draft(unit, state, translations)
    if state.source == "file" and state.valid_file:
        return _render_merged_lang_target_draft(unit, state, translations)
    return _render_lang_with_fallback_or_source(unit, state, translations)


def _finalize_drafts(
    units: Sequence[_Unit],
    plan: _TranslationPlan,
    selected_ids: set[int],
    result_map: dict[int, dict[str, Any]],
    *,
    output_dir: Path,
    overwrite_target: bool = False,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Merge by key, compare bytes, then backup + atomically write if changed."""

    generated: list[str] = []
    statuses: list[dict[str, Any]] = []
    backups = _BackupManager(output_dir)

    for index, unit in enumerate(units):
        if unit.kind not in {"json", "lang"} or unit.draft_path is None:
            continue
        state = plan.target_states.get(index)
        if state is None:
            continue
        target_path = unit.draft_path

        translations: dict[str, str] = {}
        new_success = False
        for entry in unit.entries:
            if not isinstance(entry, _Job):
                continue
            job_id = entry.job_id
            if job_id not in selected_ids:
                continue
            result = result_map.get(job_id)
            if (
                result is not None
                and result.get("status") in {"translated", "cached"}
                and isinstance(result.get("translated_text"), str)
            ):
                translations[entry.item.key] = result["translated_text"]
                if job_id in plan.hit_ids or job_id in plan.planned_ids:
                    new_success = True

        fallback_recover = (
            state.source == "translation_results" and bool(state.usable)
        )
        should_consider = new_success or fallback_recover
        relative = unit.draft_relative or target_path.as_posix()

        if not should_consider:
            if target_path.exists():
                statuses.append({"path": relative, "status": "unchanged"})
            continue

        expected = _render_merged_draft(unit, state, translations)
        exists = target_path.exists()
        existing: bytes | None = None
        if exists:
            try:
                existing = target_path.read_bytes()
            except OSError:
                existing = None

        if exists and existing == expected:
            statuses.append({"path": relative, "status": "unchanged"})
            continue

        backup_path: str | None = None
        if exists:
            saved = backups.backup(target_path)
            try:
                backup_path = saved.relative_to(output_dir).as_posix()
            except ValueError:
                backup_path = saved.as_posix()

        _atomic_write_bytes(target_path, expected)
        if exists:
            status = (
                "merged"
                if state.source == "file" and state.valid_file
                else "updated"
            )
        else:
            status = "generated"
        generated.append(relative)
        record: dict[str, Any] = {"path": relative, "status": status}
        if backup_path is not None:
            record["backup_path"] = backup_path
        statuses.append(record)

    return generated, statuses


def _materialize_results(
    units: Sequence[_Unit],
    plan: _TranslationPlan,
    result_map: dict[int, dict[str, Any]],
) -> tuple[list[TranslationItem], list[dict[str, Any]]]:
    jobs: list[TranslationItem] = []
    results: list[dict[str, Any]] = []
    selected_ids = plan.selected_ids
    for index, unit in enumerate(units):
        for entry in unit.entries:
            if isinstance(entry, _Job):
                if entry.job_id in selected_ids:
                    result = result_map[entry.job_id]
                    classification = plan.by_job.get(entry.job_id)
                    if classification is not None:
                        result["classification"] = classification.label
                    jobs.append(entry.item)
                    results.append(result)
            else:
                item = dict(entry)
                item.setdefault("classification", "skipped")
                results.append(item)

    # Only the actual planned queue is persisted as jobs; cache hits and reused
    # existing targets are results, never new API work.
    planned_jobs = [job.item for job in plan.planned_jobs]
    return planned_jobs, results


ProgressIdentity = tuple[str, str, str]


def _load_progress_keys(
    path: Path,
    *,
    backend: str,
    model: str,
    prompt_version: str,
    target_language: str,
) -> tuple[list[ProgressIdentity], list[ProgressIdentity]]:
    """Load a matching checkpoint's identities; corrupt/foreign files are ignored.

    Detailed ``completed_items``/``failed_items`` carry (modid,
    target_language, key) identities so equal key names in different mods or
    target languages cannot overwrite each other.  The plain
    ``completed_keys``/``failed_keys`` arrays remain for readability and are
    used as a legacy fallback when detailed items are absent.
    """

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return [], []
    if not isinstance(payload, dict):
        return [], []
    if (
        payload.get("version") != 1
        or payload.get("backend") != backend
        or payload.get("model") != model
        or payload.get("prompt_version") != prompt_version
    ):
        return [], []
    header_target = payload.get("target_language")
    if header_target not in (None, target_language):
        return [], []

    def parse_items(value: Any) -> list[ProgressIdentity] | None:
        if not isinstance(value, list):
            return None
        identities: list[ProgressIdentity] = []
        for item in value:
            if not isinstance(item, dict):
                return None
            modid = item.get("modid")
            target = item.get("target_language", target_language)
            key = item.get("key")
            if (
                not isinstance(modid, str)
                or not isinstance(target, str)
                or not isinstance(key, str)
                or not target
            ):
                return None
            identities.append((modid, target, key))
        return identities

    detailed_completed = parse_items(payload.get("completed_items"))
    detailed_failed = parse_items(payload.get("failed_items"))
    if detailed_completed is not None and detailed_failed is not None:
        return (
            list(dict.fromkeys(detailed_completed)),
            list(dict.fromkeys(detailed_failed)),
        )

    completed = payload.get("completed_keys")
    failed = payload.get("failed_keys")
    if not isinstance(completed, list) or not isinstance(failed, list):
        return [], []
    if not all(isinstance(value, str) for value in completed + failed):
        return [], []
    # Legacy plain lists do not contain a modid; use wildcard "" identities.
    return (
        list(dict.fromkeys(("", target_language, value) for value in completed)),
        list(dict.fromkeys(("", target_language, value) for value in failed)),
    )


def _progress_matches(
    candidate: ProgressIdentity, identity: ProgressIdentity
) -> bool:
    """Exact match, or a legacy wildcard-modid plain-key match."""

    if candidate == identity:
        return True
    return (
        candidate[0] == ""
        and candidate[2] == identity[2]
        and candidate[1] in {"", identity[1]}
    )


def _merge_progress_keys(
    units: Sequence[_Unit],
    selected_ids: set[int],
    result_map: dict[int, dict[str, Any]],
    previous_completed: Sequence[ProgressIdentity],
    previous_failed: Sequence[ProgressIdentity],
    *,
    target_language: str,
) -> tuple[list[ProgressIdentity], list[ProgressIdentity]]:
    """Merge earlier checkpoints with this run's last-known status per identity."""

    completed = list(previous_completed)
    failed = list(previous_failed)
    for job in _ordered_jobs(units):
        if job.job_id not in selected_ids:
            continue
        result = result_map.get(job.job_id)
        if result is None:
            continue
        identity: ProgressIdentity = (
            str(job.item.modid or ""),
            target_language,
            job.item.key,
        )
        status = result.get("status")
        if status in {"translated", "cached"}:
            failed = [
                item
                for item in failed
                if not _progress_matches(item, identity)
            ]
            if not any(
                _progress_matches(item, identity) for item in completed
            ):
                completed.append(identity)
        elif status == "failed":
            completed = [
                item
                for item in completed
                if not _progress_matches(item, identity)
            ]
            if not any(_progress_matches(item, identity) for item in failed):
                failed.append(identity)
    return completed, failed


def _failed_translations_payload(
    results: Sequence[dict[str, Any]],
    *,
    model: str,
    prompt_version: str,
) -> dict[str, Any]:
    """Optional retention file for failed/validation-rejected translations."""

    items: list[dict[str, Any]] = []
    for result in results:
        if result.get("status") != "failed":
            continue
        items.append(
            {
                "modid": result.get("modid"),
                "source_language": result.get("source_language"),
                "target_language": result.get("target_language"),
                "jar": result.get("jar"),
                "source_path": result.get("source_path"),
                "format": result.get("format"),
                "key": result.get("key"),
                "source_text": result.get("source_text"),
                "translated_text": result.get("translated_text"),
                "error_code": result.get("error_code"),
                "error_message": result.get("error_message")
                or _failure_message(result),
                "http_status": result.get("http_status"),
                "retry_count": result.get("retry_count", 0),
                "request_id": result.get("request_id"),
                "model": result.get("model", model),
                "batch_size": result.get("batch_size"),
                "validation": result.get("validation"),
            }
        )
    return {
        "version": 1,
        "backend": "deepseek",
        "model": model,
        "prompt_version": prompt_version,
        "items": items,
    }


def _merge_previous_failed_items(
    current_items: list[dict[str, Any]],
    previous_path: Path,
    *,
    failed_identities: Sequence[ProgressIdentity],
    model: str,
    prompt_version: str,
) -> list[dict[str, Any]]:
    """Carry forward prior failed details for identities still failed/unselected.

    This keeps failed_translations.json consistent with translation_progress's
    merged failed set when a later --limit run does not retry every old failure.
    """

    if not failed_identities:
        return current_items
    try:
        payload = json.loads(previous_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return current_items
    if (
        not isinstance(payload, dict)
        or payload.get("backend") != "deepseek"
        or payload.get("model") != model
        or payload.get("prompt_version") != prompt_version
    ):
        return current_items
    previous_items = payload.get("items")
    if not isinstance(previous_items, list):
        return current_items
    default_target = payload.get("target_language")
    current_ids = {
        (
            str(item.get("modid") or ""),
            str(item.get("target_language") or ""),
            str(item.get("key") or ""),
        )
        for item in current_items
    }
    merged = list(current_items)
    for previous in previous_items:
        if not isinstance(previous, dict):
            continue
        key = previous.get("key")
        modid = previous.get("modid")
        target = previous.get("target_language") or default_target
        if not isinstance(key, str) or not isinstance(modid, str) or not isinstance(target, str):
            continue
        identity: ProgressIdentity = (modid, target, key)
        if identity in current_ids:
            continue
        if not any(
            _progress_matches(failed_identity, identity)
            for failed_identity in failed_identities
        ):
            continue
        merged.append(previous)
        current_ids.add(identity)
    return merged


def _dry_run_plan(
    plan: _TranslationPlan,
    *,
    options: TranslationOptions,
    backend_name: str,
    model_name: str,
    prompt_version: str,
    settings: ApiConfig,
    target_language: str,
) -> int:
    """Print the shared plan's batches/counts; never write or call the API."""

    planned = plan.planned_jobs
    batch_size = max(1, settings.batch_size)
    batches = [
        planned[index : index + batch_size]
        for index in range(0, len(planned), batch_size)
    ]
    plan.counts["planned_batches"] = len(batches)
    print("Dry run: no requests sent; no files written.")
    print(f"Backend: {backend_name}")
    print(f"Model: {model_name}")
    print(f"Prompt version: {prompt_version}")
    print(f"Target language: {target_language}")
    print(f"Batch size: {settings.batch_size}")
    print(f"Max concurrency: {settings.max_concurrency}")
    for item in plan.warnings:
        code, identity, detail = _warning_display_parts(item)
        print(f"Warning: {code} / {identity}: {detail}")
    print(f"Total source keys: {plan.counts['total_source_keys']}")
    print(f"Existing target keys: {plan.counts['existing_target_keys']}")
    print(
        "Existing English placeholder keys: "
        f"{plan.counts['existing_english_placeholder_keys']}"
    )
    print(
        "Existing invalid target keys: "
        f"{plan.counts['existing_invalid_target_keys']}"
    )
    print(f"Cached keys: {plan.counts['cached_keys']}")
    print(
        "Additional preserved target-only keys: "
        f"{plan.counts['extra_target_keys']}"
    )
    print(f"Total translatable items: {plan.counts['total_translatable_items']}")
    print(f"Selected items: {plan.counts['selected_items']}")
    print(f"Cache hits: {len(plan.hit_ids)}")
    print(
        "Limit: "
        f"{options.limit if options.limit is not None else 'none'}"
    )
    print(f"Planned items: {len(planned)}")
    print(f"Planned keys: {len(planned)}")
    print(f"Planned batches: {len(batches)}")
    print(f"Final draft keys: {plan.counts['final_draft_keys']}")
    print(
        "Planned job IDs: "
        + (", ".join(str(job.job_id) for job in planned) if planned else "none")
    )
    for index, batch in enumerate(batches, start=1):
        identities = ", ".join(
            f"{job.item.modid}:{job.item.key}" for job in batch
        )
        print(f"Batch {index}: {len(batch)} item(s) - {identities}")
    return 0


def _write_translation_outputs(
    output_dir: Path,
    *,
    source_language: str | None,
    target_language: str,
    options: TranslationOptions,
    model_name: str,
    prompt_version: str,
    backend_name: str = "mock",
    jobs: Sequence[TranslationItem],
    results: Sequence[dict[str, Any]],
    summary: dict[str, int],
    generated_drafts: Sequence[str],
    api_usage: dict[str, Any] | None = None,
    stopped_reason: str | None = None,
    plan: _TranslationPlan | None = None,
    draft_statuses: Sequence[dict[str, Any]] = (),
    warnings: Sequence[dict[str, Any]] = (),
) -> tuple[dict[str, Any], dict[str, Any], str]:
    jobs_payload = {
        "version": 1,
        "source_language": source_language,
        "target_language": target_language,
        "model_name": model_name,
        "prompt_version": prompt_version,
        "total_items": len(results),
        "translatable_items": len(jobs),
        "skipped_items": summary["skipped"],
        "jobs": [item.to_dict() for item in jobs],
    }
    results_payload = {
        "version": 1,
        "source_language": source_language,
        "target_language": target_language,
        "model_name": model_name,
        "prompt_version": prompt_version,
        "summary": summary,
        "results": list(results),
    }
    if backend_name != "mock":
        results_payload["backend"] = backend_name
        results_payload["stopped_reason"] = stopped_reason
        if api_usage is not None:
            results_payload["api_usage"] = api_usage
    target_classification: dict[str, int] | None = None
    if plan is not None and plan.has_any_target:
        target_classification = {
            key: int(plan.counts.get(key, 0))
            for key in (
                "total_source_keys",
                "existing_target_keys",
                "existing_english_placeholder_keys",
                "existing_invalid_target_keys",
                "cached_keys",
                "planned_items",
                "extra_target_keys",
                "final_draft_keys",
            )
        }
    if target_classification is not None:
        results_payload["target_classification"] = target_classification
        jobs_payload["target_classification"] = target_classification
    if plan is not None and (
        plan.has_any_target or plan.hit_ids or plan.existing_target_job_ids
    ):
        jobs_payload["planned_job_ids"] = [
            job.job_id for job in plan.planned_jobs
        ]
    if draft_statuses and (
        (plan is not None and plan.has_any_target)
        or any(str(item.get("status")) != "generated" for item in draft_statuses)
    ):
        results_payload["draft_statuses"] = list(draft_statuses)
    if warnings:
        results_payload["warnings"] = list(warnings)
        jobs_payload["warnings"] = list(warnings)
    markdown = render_translation_summary(
        results_payload,
        results,
        generated_drafts,
        jobs,
        api_usage=api_usage,
        warnings=warnings,
        draft_statuses=draft_statuses,
    )
    _write_json_file(output_dir / "translation_jobs.json", jobs_payload)
    _write_json_file(output_dir / "translation_results.json", results_payload)
    _write_text_file(output_dir / "translation_summary.md", markdown)
    return jobs_payload, results_payload, markdown


def run_translation_command(
    options: TranslationOptions,
    *,
    backend: TranslationBackend | None = None,
) -> int:
    """Execute one stage-2/3 translation command and return its CLI exit code."""

    target_language = _normalise_language(options.target_language)
    if target_language is None:
        raise TranslationCommandError("--target-language must be a non-empty language code")
    source_override = _normalise_language(options.source_language)
    language_filter = _normalise_language(options.language)
    explicit_source = source_override or language_filter
    if options.limit is not None and options.limit < 0:
        raise TranslationCommandError("--limit must be >= 0")

    config, backend_name, model_name, prompt_version = _resolve_runtime(
        options, backend
    )
    effective_pricing = (
        backend.pricing
        if isinstance(backend, DeepSeekTranslator)
        else config.pricing
    )
    if (
        backend_name == "deepseek"
        and config.max_estimated_cost_cny is not None
        and (
            not effective_pricing.completely_configured()
            or effective_pricing.currency.upper() != "CNY"
        )
    ):
        raise ApiConfigError(
            "API_CONFIG_ERROR: max_estimated_cost_cny requires all three "
            "pricing rates and currency=CNY"
        )

    warnings: list[str] = []
    scan_input: Path | None = None
    source_report_path: Path | None = None
    if options.rescan:
        report, scan_input, source_report_path = _rescan(options, warnings)
    else:
        report = load_scan_report(options.input_path)
        source_report_path = Path(options.input_path)

    output_dir = Path(options.output_dir)
    cache_path = _read_cache_path(options, output_dir)
    _validate_translation_paths(
        options,
        report,
        cache_path=cache_path,
        scan_input=scan_input,
        source_report_path=source_report_path,
        managed_cache_roots=(
            app_cache_dir(),
            demo_cache_file().parent,
        ),
    )

    # Demo/mock results must never be mistaken for a real translation.  A
    # completed mock run writes a small marker; when the next real run sees
    # it, all keys are planned again (force) even though placeholder drafts
    # already exist.  The marker is cleared only after a full real run with no
    # failed items, so partial/limited real runs keep protecting the rest.
    if (
        backend_name == "deepseek"
        and demo_marker_active(output_dir)
        and not options.force_translate
    ):
        options = replace(options, force_translate=True)
        print(
            "info: 检测到演示模式结果；本次 DeepSeek 真实翻译将重新翻译，"
            "不会复用演示占位内容或演示缓存。"
        )

    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)

    units = _build_units(
        report,
        options,
        target_language=target_language,
        explicit_source=explicit_source,
        language_filter=language_filter,
        output_dir=output_dir,
    )
    cache_resolved = _resolved(cache_path)
    for unit in units:
        if unit.draft_path is not None and _resolved(unit.draft_path) == cache_resolved:
            raise TranslationCommandError(
                "cache file path must not coincide with a translation draft path"
            )

    total_jobs = _assign_job_ids(units)

    cache = TranslationCache(
        cache_path,
        model_name=model_name,
        prompt_version=prompt_version,
        backend=backend_name,
    )
    validator = TranslationValidator(
        strict_placeholders=options.strict_placeholders
    )
    plan = _build_translation_plan(
        units,
        output_dir=output_dir,
        options=options,
        cache=cache,
        validator=validator,
        glossary=config.glossary,
    )
    for item in plan.warnings:
        code, identity, detail = _warning_display_parts(item)
        print(
            f"warning: {code} / {identity}: {detail}",
            file=sys.stderr,
        )
    plan.counts["planned_batches"] = (
        (len(plan.planned_jobs) + max(1, config.batch_size) - 1)
        // max(1, config.batch_size)
    )

    # --dry-run only plans: no API key is needed and no files are written.
    if options.dry_run:
        return _dry_run_plan(
            plan,
            options=options,
            backend_name=backend_name,
            model_name=model_name,
            prompt_version=prompt_version,
            settings=config,
            target_language=target_language,
        )

    # Resolve the API key before any output/rescan writes.  Cache-only paths
    # with no translatable jobs need no key (and no request can happen).
    api_key: str | None = None
    if backend_name == "deepseek":
        if (
            not isinstance(backend, DeepSeekTranslator)
            and _plan_needs_api_call(
                plan,
                options=options,
                settings=config,
            )
        ):
            api_key = resolve_api_key(
                config,
                explicit_key=options.api_key,
                allow_interactive=True,
            )

    # All path/draft checks happen before any rescan output or directory is
    # written, so a rejected cache path leaves no partial files behind.
    if options.rescan:
        write_scan_reports(report, output_dir, warnings=warnings)

    output_dir.mkdir(parents=True, exist_ok=True)

    owns_backend = False
    if backend is not None:
        active_backend: TranslationBackend = backend
    elif backend_name == "deepseek":
        active_backend = DeepSeekTranslator(
            api_key=api_key or "",
            config=config,
            model=model_name,
            prompt_version=prompt_version,
        )
        owns_backend = True
    else:
        active_backend = MockTranslator(
            model_name=model_name, prompt_version=prompt_version
        )
    try:
        result_map, pending_cache, selected_ids = _execute_planned_jobs(
            plan,
            cache=cache,
            backend=active_backend,
            validator=validator,
            options=options,
            settings=config,
            backend_name=backend_name,
            model_name=model_name,
        )

        generated_drafts, draft_statuses = _finalize_drafts(
            units,
            plan,
            selected_ids,
            result_map,
            output_dir=output_dir,
            overwrite_target=options.overwrite_target,
        )

        for job_id, pending in pending_cache.items():
            result = result_map.get(job_id)
            if result is None or result.get("status") != "translated":
                continue
            item, translated_text, created_at = pending
            cache.put(
                item.modid,
                item.key,
                item.source_text,
                item.target_language,
                translated_text,
                created_at=created_at,
            )

        jobs, results = _materialize_results(units, plan, result_map)
        apply_duplicate_translation_warnings(results)
        summary = _build_merged_summary(results)
        top_source = _top_source_language(explicit_source, jobs, results)

        usage_payload: dict[str, Any] | None = None
        if backend_name == "deepseek" and isinstance(
            active_backend, DeepSeekTranslator
        ):
            usage_payload = active_backend.usage_snapshot()
        stopped_reason = (
            usage_payload.get("stopped_reason") if usage_payload else None
        )

        jobs_payload, results_payload, _markdown = _write_translation_outputs(
            output_dir,
            source_language=top_source,
            target_language=target_language,
            options=options,
            model_name=model_name,
            prompt_version=prompt_version,
            backend_name=backend_name,
            jobs=jobs,
            results=results,
            summary=summary,
            generated_drafts=generated_drafts,
            api_usage=usage_payload,
            stopped_reason=stopped_reason,
            plan=plan,
            draft_statuses=draft_statuses,
            warnings=plan.warnings,
        )
        _write_target_baseline(output_dir, plan)
        cache.save()

        # Result markers live next to the other internal state files and
        # contain only backend/model metadata (never an API key or text).
        try:
            if backend_name == "mock":
                write_demo_marker(
                    output_dir,
                    model_name=model_name,
                    prompt_version=prompt_version,
                    item_count=len(jobs),
                )
            elif not demo_marker_active(output_dir):
                write_real_marker(
                    output_dir,
                    model_name=model_name,
                    prompt_version=prompt_version,
                    item_count=len(jobs),
                )
            elif (
                options.force_translate
                and options.limit is None
                and int(summary.get("failed") or 0) == 0
            ):
                clear_demo_marker(output_dir)
                write_real_marker(
                    output_dir,
                    model_name=model_name,
                    prompt_version=prompt_version,
                    item_count=len(jobs),
                )
        except OSError:
            # Do not fail an otherwise successful translation because a
            # metadata marker could not be written; the GUI still shows the
            # result state and the next run's cache/namespace checks remain.
            pass

        if backend_name == "deepseek" and usage_payload is not None:
            _write_json_file(output_dir / API_USAGE_FILENAME, usage_payload)
            progress_path = output_dir / PROGRESS_FILENAME
            previous_completed, previous_failed = _load_progress_keys(
                progress_path,
                backend=backend_name,
                model=model_name,
                prompt_version=prompt_version,
                target_language=target_language,
            )
            completed_identities, failed_identities = _merge_progress_keys(
                units,
                selected_ids,
                result_map,
                previous_completed,
                previous_failed,
                target_language=target_language,
            )
            completed_items = [
                {"modid": modid, "target_language": language, "key": key}
                for modid, language, key in completed_identities
            ]
            failed_items = [
                {"modid": modid, "target_language": language, "key": key}
                for modid, language, key in failed_identities
            ]
            completed_keys = list(
                dict.fromkeys(key for _m, _t, key in completed_identities)
            )
            failed_keys = list(
                dict.fromkeys(key for _m, _t, key in failed_identities)
            )
            progress_payload = {
                "version": 1,
                "backend": backend_name,
                "model": model_name,
                "prompt_version": prompt_version,
                "target_language": target_language,
                "completed_keys": completed_keys,
                "failed_keys": failed_keys,
                "completed_items": completed_items,
                "failed_items": failed_items,
                "updated_at": now_iso(),
            }
            _write_json_file(progress_path, progress_payload)
            failed_translations_payload = _failed_translations_payload(
                results,
                model=model_name,
                prompt_version=prompt_version,
            )
            failed_translations_payload["target_language"] = target_language
            failed_translations_payload["items"] = _merge_previous_failed_items(
                failed_translations_payload["items"],
                output_dir / FAILED_TRANSLATIONS_FILENAME,
                failed_identities=failed_identities,
                model=model_name,
                prompt_version=prompt_version,
            )
            _write_json_file(
                output_dir / FAILED_TRANSLATIONS_FILENAME,
                failed_translations_payload,
            )
    finally:
        if owns_backend and hasattr(active_backend, "close"):
            active_backend.close()

    print(
        "Translation finished: {translated} translated, {cached} cached, "
        "{skipped} skipped, {failed} failed.".format(
            translated=summary["translated"],
            cached=summary["cached"],
            skipped=summary["skipped"],
            failed=summary["failed"],
        )
    )
    print(f"Report: {(output_dir / 'translation_results.json').as_posix()}")
    success = summary["translated"] + summary["cached"]
    return 0 if success > 0 else 1


__all__ = [
    "TranslationCommandError",
    "TranslationOptions",
    "load_scan_report",
    "render_translation_summary",
    "run_translation_command",
]
