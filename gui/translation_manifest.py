"""Self-contained translation manifest, readable JSON export and legacy recovery.

Stage-2's canonical output under ``translated/<modid>/<language>.json`` is
never moved or replaced.  This module adds the player-facing manifest and
readable root-level JSON copies, and keeps both in sync with file operations.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from src.jar_scanner import LANGUAGE_PATTERN
from src.modid_resolver import valid_modid

from .display_names import (
    DISPLAY_NAME_CONFIDENCE,
    DISPLAY_NAME_SOURCE_PRIORITY,
    DISPLAY_NAME_SOURCES,
    LEGACY_DISPLAY_NAME_SOURCE_ALIASES,
    FilenameHints,
    LocalDisplayMetadata,
    build_readable_filename,
    clean_filename_name_candidate,
    extract_filename_hints,
    extract_display_name_from_lang,
    has_cjk,
    is_valid_language,
    normalize_display_text,
    read_local_display_metadata,
    resolve_display_name,
    sanitize_filename_part,
    validate_filename_name_candidate,
)


MANIFEST_FILENAME = "_translation_manifest.json"
MANIFEST_VERSION = 1
MANIFEST_STATUSES = (
    "completed",
    "failed",
    "deleted",
    "mod_id_unconfirmed",
    "historical",
)
ARCHIVED_REASONS = ("replaced_by_new_readable_file",)
ARCHIVED_STATUSES = ("completed", "deleted")
ARCHIVE_CHECK_METHODS = ("refresh", "task_start", "manual")
STATUS_LABELS = {
    "completed": "翻译完成",
    "failed": "翻译失败",
    "deleted": "已删除",
    "mod_id_unconfirmed": "模组 ID 未确认",
    "historical": "历史翻译",
}
ENTRY_REQUIRED_FIELDS = (
    "file_id",
    "readable_file",
    "internal_file",
    "mod_id",
    "display_name",
    "english_name",
    "display_name_source",
    "display_name_confidence",
    "metadata_file",
    "version",
    "language",
    "key_count",
    "status",
    "json_valid",
    "source_mod",
    "source_mod_path",
    "scan_report_path",
    "translation_results_path",
    "created_at",
    "updated_at",
    "deleted_at",
    "file_size",
    "sha256",
)

# Root files that are never readable translation candidates during recovery.
_ROOT_RESERVED_FILES = frozenset(
    {
        MANIFEST_FILENAME,
        "translation_results.json",
        "translation_jobs.json",
        "translation_progress.json",
        "translation_cache.json",
        "failed_translations.json",
        "original_zh_cn.json",
        "translation_target_baseline.json",
        "api_usage.json",
        "scan_report.json",
        "pack_report.json",
        "pack_review_items.json",
        "pack_failures.json",
        "config.json",
    }
)
_READABLE_SUFFIX_RE = re.compile(
    r"^(?P<prefix>.+)__(?P<lang>[a-z0-9_]+)(?: \(\d+\))?\.json$"
)
_TWO_PART_NAMESPACE_CATEGORIES = frozenset(
    {
        "item",
        "block",
        "entity",
        "itemgroup",
        "tooltip",
        "effect",
        "enchantment",
        "biome",
        "fluid",
        "gui",
        "screen",
        "menu",
        "message",
        "advancement",
        "advancements",
        "subtitle",
        "subtitles",
        "death",
        "commands",
        "key",
        "config",
        "category",
        "tab",
        "creative_tab",
        "dimension",
        "structure",
        "attribute",
        "mob_effect",
        "potion",
        "status_effect",
        "block_entity",
        "pack",
        "info",
        "text",
        "button",
        "jei",
        "emi",
        "rei",
        "ftbquests",
        "quest",
        "book",
    }
)


class ManifestError(RuntimeError):
    """Manifest could not be read, validated or atomically written."""


class ManifestWriteError(ManifestError):
    pass


class ReadableFileTargetExistsError(ManifestError):
    """The rename/archive target already exists; never overwrite silently."""

    def __init__(self, target_name: str, file_id: str | None = None) -> None:
        self.target_name = target_name
        self.file_id = file_id
        super().__init__(f"可读翻译文件目标已存在：{target_name}，未覆盖该文件。")


def manifest_file(root: str | os.PathLike[str]) -> Path:
    return Path(root) / MANIFEST_FILENAME


def now_iso(now: datetime | None = None) -> str:
    value = now or datetime.now().astimezone()
    if value.tzinfo is None:
        value = value.astimezone()
    # Automatic timestamps keep microseconds so two rapid updates remain
    # distinguishable; caller-supplied deterministic timestamps keep the
    # clean seconds precision shown in the manifest example.
    return value.isoformat(timespec="seconds" if now is not None else "microseconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


def _posix_abs(path: str | os.PathLike[str] | None) -> str | None:
    if path is None or not str(path).strip():
        return None
    try:
        return Path(path).resolve().as_posix()
    except (OSError, RuntimeError):
        return Path(path).as_posix()


def _resolve_entry_path(root: Path, value: str | None) -> Path | None:
    if not value or not str(value).strip():
        return None
    candidate = Path(str(value))
    if candidate.is_absolute():
        return candidate
    return root / candidate


def readable_path(root: str | os.PathLike[str], entry: Mapping[str, Any]) -> Path | None:
    return _resolve_entry_path(Path(root), entry.get("readable_file"))


def internal_path(root: str | os.PathLike[str], entry: Mapping[str, Any]) -> Path | None:
    return _resolve_entry_path(Path(root), entry.get("internal_file"))


def _read_json_language(path: Path) -> tuple[bool, dict[str, Any] | None, bytes | None]:
    try:
        data = path.read_bytes()
    except OSError:
        return False, None, None
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False, None, data
    valid = isinstance(payload, dict) and all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in payload.items()
    )
    return valid, payload if valid else None, data


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def default_entry() -> dict[str, Any]:
    return {
        "file_id": "",
        "readable_file": "",
        "internal_file": "",
        "mod_id": None,
        "display_name": "",
        "english_name": "",
        "display_name_source": "fallback_english",
        "display_name_confidence": None,
        "metadata_file": None,
        "version": None,
        "language": None,
        "key_count": 0,
        "status": "mod_id_unconfirmed",
        "json_valid": False,
        "source_mod": None,
        "source_mod_path": None,
        "scan_report_path": None,
        "translation_results_path": None,
        "created_at": "",
        "updated_at": "",
        "deleted_at": None,
        "file_size": 0,
        "sha256": None,
        "readable_file_size": 0,
        "readable_file_sha256": None,
        "previous_readable_file": None,
        "previous_readable_file_size": None,
        "previous_readable_file_sha256": None,
        "readable_file_renamed_at": None,
        "archived_readable_file": None,
        "archived_readable_file_size": None,
        "archived_readable_file_sha256": None,
        "archived_at": None,
        "archived_reason": None,
        "archived_readable_file_status": None,
        "archived_readable_file_deleted_at": None,
        "archived_readable_file_deletion_method": None,
        "archived_readable_file_deleted_sha256": None,
        "filename_name_candidate": None,
        "filename_name_raw": None,
        "filename_name_confirmed": False,
        "display_name_source_raw": None,
        "english_name_source": None,
        "modid_source": None,
        "error_message": None,
        "tags": [],
        "internal_file_present": False,
    }


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _legacy_source_alias(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text in LEGACY_DISPLAY_NAME_SOURCE_ALIASES:
        return LEGACY_DISPLAY_NAME_SOURCE_ALIASES[text]
    folded = text.casefold()
    for alias, normalized in LEGACY_DISPLAY_NAME_SOURCE_ALIASES.items():
        if alias.casefold() == folded:
            return normalized
    return None


def normalize_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    result = default_entry()
    result.update(dict(entry))
    if result["status"] not in MANIFEST_STATUSES:
        raise ManifestError(f"非法的 manifest 状态：{result['status']!r}")

    raw_source = result.get("display_name_source")
    legacy_target = _legacy_source_alias(raw_source)
    if legacy_target is not None:
        result["display_name_source"] = legacy_target
        result["display_name_source_raw"] = raw_source
    elif raw_source == "local_metadata":
        existing_raw = result.get("display_name_source_raw")
        result["display_name_source_raw"] = (
            existing_raw if _legacy_source_alias(existing_raw) else None
        )
    else:
        result["display_name_source_raw"] = None
    if result["display_name_source"] not in DISPLAY_NAME_SOURCES:
        raise ManifestError(
            f"非法的 display_name_source：{raw_source!r}"
        )
    result["display_name_confidence"] = DISPLAY_NAME_CONFIDENCE[
        result["display_name_source"]
    ]

    # Current readable file size/hash are canonical; file_size/sha256 stay as
    # compatibility aliases.  Old manifests only carry the alias fields.
    current_size = entry.get("readable_file_size")
    if current_size is None:
        current_size = entry.get("file_size")
    current_size = _int_or_none(current_size) or 0
    current_sha = entry.get("readable_file_sha256")
    if current_sha is None:
        current_sha = entry.get("sha256")
    current_sha = str(current_sha) if isinstance(current_sha, str) and current_sha else None
    result["readable_file_size"] = current_size
    result["readable_file_sha256"] = current_sha
    result["file_size"] = current_size
    result["sha256"] = current_sha

    for prefix in ("previous_readable_file", "archived_readable_file"):
        value = result.get(prefix)
        result[prefix] = str(value) if isinstance(value, str) and value.strip() else None
        size_key = f"{prefix}_size"
        sha_key = f"{prefix}_sha256"
        result[size_key] = _int_or_none(result.get(size_key))
        raw_sha = result.get(sha_key)
        result[sha_key] = (
            str(raw_sha) if isinstance(raw_sha, str) and raw_sha.strip() else None
        )
    for key in (
        "readable_file_renamed_at",
        "archived_at",
        "archived_reason",
        "archived_readable_file_status",
        "archived_readable_file_deleted_at",
        "archived_readable_file_deletion_method",
    ):
        value = result.get(key)
        result[key] = str(value) if isinstance(value, str) and value.strip() else None
    raw_deleted_sha = result.get("archived_readable_file_deleted_sha256")
    result["archived_readable_file_deleted_sha256"] = (
        str(raw_deleted_sha)
        if isinstance(raw_deleted_sha, str) and raw_deleted_sha.strip()
        else None
    )
    if result.get("archived_readable_file") is None:
        result["archived_readable_file_size"] = None
        result["archived_readable_file_sha256"] = None
        result["archived_at"] = None
        result["archived_reason"] = None
        result["archived_readable_file_status"] = None
        result["archived_readable_file_deleted_at"] = None
        result["archived_readable_file_deletion_method"] = None
        result["archived_readable_file_deleted_sha256"] = None
    else:
        if result.get("archived_readable_file_status") is None:
            result["archived_readable_file_status"] = "completed"
        if result.get("archived_reason") is None:
            result["archived_reason"] = "replaced_by_new_readable_file"

    candidate = result.get("filename_name_candidate")
    if isinstance(candidate, str) and validate_filename_name_candidate(candidate):
        result["filename_name_candidate"] = clean_filename_name_candidate(candidate)
    else:
        result["filename_name_candidate"] = None
        result["filename_name_raw"] = None
    raw = result.get("filename_name_raw")
    result["filename_name_raw"] = (
        str(raw) if result["filename_name_candidate"] and isinstance(raw, str) and raw else None
    )
    result["filename_name_confirmed"] = bool(result.get("filename_name_confirmed"))

    if result["status"] == "deleted":
        if not result.get("deleted_at"):
            result["deleted_at"] = result.get("updated_at") or now_iso()
    else:
        result["deleted_at"] = None
    if result["display_name_source"] == "fallback_english":
        if not result.get("english_name"):
            result["english_name"] = result.get("display_name") or result.get("mod_id") or ""
        if not result.get("display_name"):
            result["display_name"] = result["english_name"]
    try:
        result["key_count"] = int(result.get("key_count") or 0)
    except (TypeError, ValueError):
        result["key_count"] = 0
    result["json_valid"] = bool(result.get("json_valid"))
    result["internal_file_present"] = bool(result.get("internal_file_present"))
    if not isinstance(result.get("tags"), list):
        result["tags"] = list(result.get("tags") or [])
    for key in ("english_name_source", "modid_source"):
        value = result.get(key)
        result[key] = str(value) if isinstance(value, str) and value.strip() else None
    return result


def validate_manifest(manifest: Mapping[str, Any]) -> None:
    if not isinstance(manifest, Mapping):
        raise ManifestError("manifest 顶层必须是 JSON 对象。")
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        raise ManifestError("manifest_version 不受支持。")
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        raise ManifestError("manifest 缺少 entries 数组。")
    seen: set[str] = set()
    for marker, raw in enumerate(entries):
        if not isinstance(raw, Mapping):
            raise ManifestError(f"entries[{marker}] 不是对象。")
        status = raw.get("status")
        if status not in MANIFEST_STATUSES:
            raise ManifestError(f"entries[{marker}] 状态非法：{status!r}")
        source = raw.get("display_name_source")
        if source not in DISPLAY_NAME_SOURCES and _legacy_source_alias(source) is None:
            raise ManifestError(f"entries[{marker}] 显示名来源非法：{source!r}")
        archived_reason = raw.get("archived_reason")
        if archived_reason is not None and archived_reason not in ARCHIVED_REASONS:
            raise ManifestError(f"entries[{marker}] 归档原因非法：{archived_reason!r}")
        archived_status = raw.get("archived_readable_file_status")
        if archived_status is not None and archived_status not in ARCHIVED_STATUSES:
            raise ManifestError(f"entries[{marker}] 归档状态非法：{archived_status!r}")
        if status != "deleted" and raw.get("deleted_at") is not None:
            raise ManifestError(f"entries[{marker}] 非删除状态不能有 deleted_at。")
        file_id = raw.get("file_id")
        if not isinstance(file_id, str) or not file_id:
            raise ManifestError(f"entries[{marker}] 缺少 file_id。")
        if file_id in seen:
            raise ManifestError(f"file_id 重复：{file_id!r}")
        seen.add(file_id)


def write_manifest_atomic(
    root: str | os.PathLike[str], manifest: Mapping[str, Any]
) -> Path:
    """Write manifest via same-directory temp file + validation + os.replace."""

    root_path = Path(root)
    target = manifest_file(root_path)
    root_path.mkdir(parents=True, exist_ok=True)
    try:
        payload_text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        # Validate serialized bytes before touching the destination.
        json.loads(payload_text)
        validate_manifest(manifest)
    except (TypeError, ValueError, ManifestError) as exc:
        raise ManifestWriteError(f"无法序列化翻译清单：{exc}") from exc
    fd, temporary = tempfile.mkstemp(
        prefix=f".{MANIFEST_FILENAME}.", suffix=".tmp", dir=str(root_path)
    )
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload_text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        # Validate the file actually written, not only the in-memory string.
        check = json.loads(temp_path.read_text(encoding="utf-8"))
        validate_manifest(check)
        os.replace(temp_path, target)
        return target
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _mark_entry_deleted(entry: dict[str, Any], when: str) -> None:
    if entry.get("status") != "deleted":
        entry["status"] = "deleted"
        entry["deleted_at"] = when
        entry["updated_at"] = when
        entry["json_valid"] = False


def sync_manifest_with_files(
    root: str | os.PathLike[str],
    manifest: dict[str, Any],
    *,
    when: str | None = None,
    skip_file_ids: set[str] | None = None,
    archive_check_method: str = "refresh",
) -> bool:
    """Refresh file size/hash/status info without touching traceability paths."""

    root_path = Path(root)
    stamp = when or now_iso()
    method = (
        archive_check_method
        if archive_check_method in ARCHIVE_CHECK_METHODS
        else "refresh"
    )
    changed = False
    for entry in manifest.get("entries", []):
        if skip_file_ids and str(entry.get("file_id")) in skip_file_ids:
            continue
        readable = readable_path(root_path, entry)
        internal = internal_path(root_path, entry)
        readable_exists = readable is not None and readable.is_file()
        if readable_exists:
            valid, payload, data = _read_json_language(readable)
            assert readable is not None and data is not None
            size = len(data)
            sha = _sha256_bytes(data)
            before_signature = (
                entry.get("readable_file_size"),
                entry.get("readable_file_sha256"),
            )
            if payload is not None:
                entry["key_count"] = len(payload)
            entry["json_valid"] = bool(valid)
            if entry.get("status") != "deleted" and entry["json_valid"]:
                if before_signature != (size, sha):
                    entry["updated_at"] = stamp
                    changed = True
            entry["readable_file_size"] = size
            entry["readable_file_sha256"] = sha
            entry["file_size"] = size
            entry["sha256"] = sha
            if entry.get("status") != "deleted":
                entry["deleted_at"] = None
        else:
            if entry.get("status") != "deleted":
                # The readable file is gone (deleted externally or by the GUI).
                _mark_entry_deleted(entry, stamp)
                changed = True
            entry["json_valid"] = False
            if entry.get("deleted_at") is None:
                entry["deleted_at"] = stamp
                changed = True
            # Keep the last measured current-file size/hash (and both aliases).
            entry.setdefault("readable_file_size", entry.get("file_size") or 0)
            entry.setdefault("readable_file_sha256", entry.get("sha256"))
            entry["file_size"] = entry.get("readable_file_size")
            entry["sha256"] = entry.get("readable_file_sha256")
        # Stage-2 internal file may be deleted independently; pack eligibility
        # can rebuild it from the readable file, so no status change here.
        internal_present = internal is not None and internal.is_file()
        if bool(entry.get("internal_file_present")) != internal_present:
            entry["internal_file_present"] = internal_present
            if not internal_present:
                entry["updated_at"] = stamp
            changed = True
        # Archived old files are checked only by explicit sync/refresh/task
        # operations; never background polling.  A missing archive record is
        # marked deleted on its own fields and never turns the current entry
        # (which has a valid readable_file) into deleted.
        archived_name = entry.get("archived_readable_file")
        if archived_name:
            archive_path = _resolve_entry_path(root_path, archived_name)
            archive_exists = archive_path is not None and archive_path.is_file()
            if entry.get("archived_readable_file_status") != "deleted":
                if archive_exists:
                    if entry.get("archived_readable_file_status") != "completed":
                        entry["archived_readable_file_status"] = "completed"
                        changed = True
                else:
                    entry["archived_readable_file_status"] = "deleted"
                    entry["archived_readable_file_deleted_at"] = stamp
                    entry["archived_readable_file_deletion_method"] = method
                    entry["archived_readable_file_deleted_sha256"] = entry.get(
                        "archived_readable_file_sha256"
                    )
                    entry["updated_at"] = stamp
                    changed = True
    return changed


def load_manifest(
    root: str | os.PathLike[str],
    *,
    sync: bool = True,
    write_changes: bool = True,
    when: str | None = None,
    archive_check_method: str = "refresh",
) -> dict[str, Any] | None:
    """Read manifest from the given directory, never rejecting moved trace paths."""

    root_path = Path(root)
    path = manifest_file(root_path)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"无法读取 {MANIFEST_FILENAME}：{exc}") from exc
    if not isinstance(raw, dict):
        raise ManifestError(f"{MANIFEST_FILENAME} 顶层必须是 JSON 对象。")
    manifest = dict(raw)
    raw_entries = [
        item for item in raw.get("entries", []) if isinstance(item, Mapping)
    ]
    legacy_normalized = any(
        isinstance(item.get("display_name_source"), str)
        and _legacy_source_alias(item.get("display_name_source")) is not None
        for item in raw_entries
    )
    manifest["entries"] = [
        normalize_entry(item) for item in raw_entries
    ]
    validate_manifest(manifest)
    if sync:
        changed = sync_manifest_with_files(
            root_path,
            manifest,
            when=when,
            archive_check_method=archive_check_method,
        )
        if (changed or legacy_normalized) and write_changes:
            manifest["updated_at"] = when or now_iso()
            write_manifest_atomic(root_path, manifest)
    return manifest


def summarize_entries(entries: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts = {
        "total": len(entries),
        "completed": 0,
        "failed": 0,
        "deleted": 0,
        "mod_id_unconfirmed": 0,
        "historical": 0,
    }
    for entry in entries:
        status = entry.get("status")
        if status in counts:
            counts[status] += 1
    return counts


def entry_packability(
    root: str | os.PathLike[str],
    entry: Mapping[str, Any],
    *,
    check_files: bool = True,
) -> tuple[bool, str | None]:
    """Return (selectable, human-readable reason when not selectable)."""

    status = entry.get("status")
    if status == "failed":
        return False, "翻译失败，需重新翻译成功后才能打包"
    if status == "deleted":
        return False, "可读文件已删除"
    if status == "mod_id_unconfirmed":
        return False, "模组 ID 未确认，禁止自动打包"
    if status == "historical":
        return False, "历史翻译需手动恢复并确认后才能打包"
    if status != "completed":
        return False, "状态不可打包"
    modid = entry.get("mod_id")
    if not valid_modid(modid):
        return False, "模组 ID 未确认，禁止自动打包"
    if not is_valid_language(entry.get("language")):
        return False, "语言代码无效"
    if not entry.get("json_valid"):
        return False, "JSON 损坏或未通过校验"
    if not check_files:
        return True, None
    root_path = Path(root)
    readable = readable_path(root_path, entry)
    if readable is None or not readable.is_file():
        return False, "可读翻译文件缺失"
    valid, payload, _data = _read_json_language(readable)
    if not valid or payload is None:
        return False, "JSON 损坏或未通过校验"
    if len(payload) != int(entry.get("key_count") or 0):
        # Manifest may be stale; do not silently pack a mismatched file.
        return False, "文件内容与清单记录不一致（键数变化），请刷新列表"
    internal = internal_path(root_path, entry)
    if internal is None or not internal.is_file():
        # Recoverable from the readable JSON.
        return True, None
    return True, None


def filter_and_sort_entries(
    entries: Sequence[Mapping[str, Any]],
    query: str = "",
    sort_by: str = "name",
    *,
    reverse: bool = False,
) -> list[dict[str, Any]]:
    needle = (query or "").strip().casefold()
    result = [dict(item) for item in entries]
    if needle:
        result = [
            item
            for item in result
            if needle
            in " ".join(
                str(item.get(field) or "")
                for field in (
                    "display_name",
                    "english_name",
                    "readable_file",
                    "mod_id",
                    "file_id",
                )
            ).casefold()
        ]
    status_order = {name: index for index, name in enumerate(MANIFEST_STATUSES)}

    def sort_key(item: Mapping[str, Any]):
        if sort_by == "mod_id":
            return (str(item.get("mod_id") or "").casefold(), str(item.get("language") or ""))
        if sort_by == "status":
            return (
                status_order.get(str(item.get("status")), 99),
                str(item.get("display_name") or "").casefold(),
            )
        if sort_by in {"mtime", "modified", "updated_at"}:
            return (str(item.get("updated_at") or ""), str(item.get("mod_id") or ""))
        if sort_by in {"key_count", "keys"}:
            return (int(item.get("key_count") or 0), str(item.get("mod_id") or ""))
        return (
            str(item.get("display_name") or "").casefold(),
            str(item.get("english_name") or "").casefold(),
            str(item.get("mod_id") or ""),
        )

    result.sort(key=sort_key, reverse=bool(reverse))
    return result


def _existing_readable_names(root: Path, entries: Iterable[Mapping[str, Any]]) -> set[str]:
    return {
        str(entry.get("readable_file") or "").casefold()
        for entry in entries
        if entry.get("readable_file")
    }


def _filesystem_extra_names(root: Path, owned: set[str]) -> set[str]:
    extras: set[str] = set()
    if not root.is_dir():
        return extras
    try:
        for child in root.iterdir():
            if not child.is_file() or child.suffix.lower() != ".json":
                continue
            name = child.name.casefold()
            if name in _ROOT_RESERVED_FILES or name in owned:
                continue
            extras.add(name)
    except OSError:
        pass
    return extras


def _allocate_readable_filename(
    display_name: str,
    modid: str,
    language: str,
    *,
    claimed: set[str],
    reserved_extra: set[str],
    preferred: str | None = None,
) -> str:
    """Allocate a unique filename with modid clue and numeric fallback."""

    if preferred and preferred.casefold() not in claimed and preferred.casefold() not in reserved_extra:
        claimed.add(preferred.casefold())
        return preferred
    candidates: list[str] = []
    base = build_readable_filename(display_name, modid, language)
    candidates.append(base)
    disambiguated = build_readable_filename(
        display_name, modid, language, disambiguate=True
    )
    if disambiguated not in candidates:
        candidates.append(disambiguated)
    for name in candidates:
        if name.casefold() not in claimed and name.casefold() not in reserved_extra:
            claimed.add(name.casefold())
            return name
    index = 2
    while True:
        candidate = build_readable_filename(
            display_name, modid, language, disambiguate=True, index=index
        )
        if candidate.casefold() not in claimed and candidate.casefold() not in reserved_extra:
            claimed.add(candidate.casefold())
            return candidate
        index += 1


def _allocate_file_id(modid: str | None, language: str | None, used: set[str]) -> str:
    prefix = f"{modid or 'legacy'}__{language or 'unknown'}__"
    index = 1
    while True:
        candidate = f"{prefix}{index:03d}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        index += 1


def _source_metadata_from_existing(entry: Mapping[str, Any]) -> dict[str, Any]:
    chinese = (
        entry.get("display_name")
        if entry.get("display_name_source") == "local_metadata"
        else None
    )
    return {
        "chinese_name": chinese,
        "english_name": entry.get("english_name"),
        "metadata_file": entry.get("metadata_file"),
        "version": entry.get("version"),
    }


def _display_kwargs(
    modid: str,
    *,
    local_metadata: LocalDisplayMetadata | None,
    modrinth_info: Mapping[str, Any] | None,
    lang: Mapping[str, Any] | None,
    existing: Mapping[str, Any] | None,
    filename_hints: FilenameHints | None = None,
) -> dict[str, Any]:
    metadata: Any = local_metadata
    override = None
    if existing:
        if existing.get("display_name_source") == "user_override":
            override = existing.get("display_name")
        if metadata is None or (
            not metadata.chinese_name and not metadata.english_name and not metadata.version
        ):
            fallback_meta = _source_metadata_from_existing(existing)
            if local_metadata is not None:
                fallback_meta["version"] = fallback_meta.get("version") or local_metadata.version
                fallback_meta["english_name"] = (
                    fallback_meta.get("english_name") or local_metadata.english_name
                )
                fallback_meta["metadata_file"] = (
                    fallback_meta.get("metadata_file") or local_metadata.metadata_file
                )
            metadata = fallback_meta
    if existing is not None and filename_hints is None:
        filename_hints = extract_filename_hints(existing.get("source_mod"))
    hints = filename_hints or FilenameHints()
    base = resolve_display_name(
        modid,
        metadata=metadata,
        modrinth=modrinth_info,
        lang=lang,
        user_override=override,
        filename_hints=hints,
    )
    if hints.source_filename is None and existing is not None:
        # Source filenames can be unavailable after moving a directory; keep
        # the previously resolved candidate instead of treating it as removed.
        candidate = existing.get("filename_name_candidate")
        raw = existing.get("filename_name_raw")
        base["filename_name_candidate"] = candidate
        base["filename_name_raw"] = raw
    else:
        candidate = base.get("filename_name_candidate")
        raw = base.get("filename_name_raw")

    def _priority(source: Any) -> int:
        try:
            return DISPLAY_NAME_SOURCE_PRIORITY.index(str(source))
        except ValueError:
            return len(DISPLAY_NAME_SOURCE_PRIORITY)

    def _preserve_english(
        fields: dict[str, Any], original: Mapping[str, Any], source_name: Any
    ) -> dict[str, Any]:
        if (
            original.get("english_name")
            and original.get("english_name") != original.get("mod_id")
            and base.get("english_name_source") in ("filename_candidate", "modid_fallback")
        ):
            fields["english_name"] = original["english_name"]
            fields["english_name_source"] = original.get("english_name_source") or "preserved"
            if fields.get("display_name_source") == "fallback_english":
                fields["display_name"] = fields["english_name"]
        return fields

    if existing is None:
        fields = dict(base)
        confirmed = False
    else:
        old_source = existing.get("display_name_source")
        old_display = existing.get("display_name") or base.get("display_name") or ""
        old_confirmed = bool(existing.get("filename_name_confirmed"))
        old_candidate = existing.get("filename_name_candidate")
        candidate_changed = old_candidate != candidate
        new_source = base["display_name_source"]
        old_priority = _priority(old_source)
        new_priority = _priority(new_source)
        if old_source == "user_override":
            fields = dict(base)
            fields["display_name"] = old_display or base["display_name"]
            fields["display_name_source"] = "user_override"
            fields["display_name_confidence"] = 1.0
            confirmed = old_confirmed if not candidate_changed else False
            fields = _preserve_english(fields, existing, old_source)
        elif old_source == "filename_hint":
            if new_source in ("local_metadata", "modrinth", "extracted_from_lang"):
                fields = dict(base)
                confirmed = False
                fields = _preserve_english(fields, existing, old_source)
            elif new_source == "filename_hint":
                fields = dict(base)
                fields["display_name"] = old_display or base["display_name"]
                fields["display_name_source"] = "filename_hint"
                fields["display_name_confidence"] = 0.55
                if candidate_changed or old_candidate is None:
                    confirmed = False
                else:
                    confirmed = old_confirmed
                fields = _preserve_english(fields, existing, old_source)
            else:
                # The old filename hint disappeared; fall back to the freshly
                # resolved English source.
                fields = dict(base)
                confirmed = False
                fields = _preserve_english(fields, existing, old_source)
        elif old_source in ("local_metadata", "modrinth", "extracted_from_lang"):
            if new_priority <= old_priority:
                fields = dict(base)
                confirmed = False
                fields = _preserve_english(fields, existing, old_source)
            else:
                fields = dict(base)
                fields["display_name"] = old_display
                fields["display_name_source"] = old_source
                fields["display_name_confidence"] = DISPLAY_NAME_CONFIDENCE[old_source]
                fields["metadata_file"] = fields.get("metadata_file") or existing.get("metadata_file")
                fields["version"] = fields.get("version") or existing.get("version")
                if existing.get("english_name"):
                    fields["english_name"] = existing["english_name"]
                    fields["english_name_source"] = existing.get("english_name_source") or "preserved"
                confirmed = old_confirmed if not candidate_changed else False
        elif old_source == "fallback_english":
            fields = dict(base)
            confirmed = (
                old_confirmed
                if (not candidate_changed and new_source == "fallback_english")
                else False
            )
            fields = _preserve_english(fields, existing, old_source)
        else:
            fields = dict(base)
            confirmed = False
            fields = _preserve_english(fields, existing, old_source)

    fields["filename_name_candidate"] = candidate
    fields["filename_name_raw"] = raw if candidate else None
    fields["filename_name_confirmed"] = bool(confirmed)
    raw_alias = None
    if existing is not None and fields.get("display_name_source") == "local_metadata":
        old_raw = existing.get("display_name_source_raw")
        if _legacy_source_alias(old_raw):
            raw_alias = old_raw
    fields["display_name_source_raw"] = raw_alias
    return fields


def _filename_hints_for_source(
    source: Mapping[str, Any] | None,
    existing: Mapping[str, Any] | None = None,
) -> FilenameHints:
    """Use the original filename (never the modId) for PCL bracket hints."""

    name: str | None = None
    if source:
        if source.get("source_mod"):
            name = str(source["source_mod"])
        elif source.get("source_mod_path"):
            name = Path(str(source["source_mod_path"])).name
    if not name and existing:
        name = existing.get("source_mod")
        if not name and existing.get("source_mod_path"):
            name = Path(str(existing["source_mod_path"])).name
    return extract_filename_hints(name)


def _load_json_dict(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _scan_jar_records(scan_report: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(scan_report, Mapping):
        return []
    jars = scan_report.get("jars")
    return [dict(item) for item in jars or [] if isinstance(item, Mapping)]


def _local_metadata_for_jar(
    jar_path: str | os.PathLike[str] | None,
    modid: str,
    cache: dict[tuple[str, str], LocalDisplayMetadata | None],
) -> LocalDisplayMetadata | None:
    if not jar_path:
        return None
    path = Path(jar_path)
    key = (str(path), str(modid))
    if key in cache:
        return cache[key]
    result: LocalDisplayMetadata | None = None
    if path.is_file():
        try:
            result = read_local_display_metadata(path, str(modid))
        except Exception:
            result = None
        if result is not None and not (
            result.chinese_name or result.english_name or result.version
        ):
            result = None
    cache[key] = result
    return result


def _modrinth_info_for_record(record: Mapping[str, Any]) -> dict[str, Any] | None:
    candidates = record.get("modid_candidates") or []
    chosen = next(
        (
            item
            for item in candidates
            if isinstance(item, Mapping) and item.get("selected")
        ),
        None,
    )
    if chosen is None:
        chosen = next(
            (
                item
                for item in candidates
                if isinstance(item, Mapping)
                and item.get("source") == "modrinth_download"
            ),
            None,
        )
    if chosen is None or chosen.get("source") != "modrinth_download":
        return None
    info = dict(chosen)
    for key in (
        "display_name_zh",
        "title_zh",
        "localized_title",
        "chinese_name",
        "cn_name",
        "name_zh",
        "translations",
    ):
        if key in record and key not in info:
            info[key] = record[key]
    if not info.get("english_name"):
        info["english_name"] = info.get("title") or info.get("display_name")
    return info


def _source_paths_for_record(
    record: Mapping[str, Any], source_map: Mapping[str, str] | None
) -> tuple[str | None, str | None, str | None]:
    raw_path = record.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        return None, None, None
    original = (source_map or {}).get(raw_path)
    source_path = original or raw_path
    try:
        abs_source = Path(source_path).resolve().as_posix()
    except (OSError, RuntimeError):
        abs_source = Path(source_path).as_posix()
    return Path(abs_source).name, abs_source, raw_path


def _extract_sources(
    root: Path,
    *,
    scan_report_path: str | os.PathLike[str] | None,
    translation_results: Mapping[str, Any] | None,
    source_map: Mapping[str, str] | None,
) -> dict[str, Any]:
    """Assemble metadata/source lookup maps for export and recovery."""

    scan_report = None
    scan_path = None
    candidates: list[Path] = []
    if scan_report_path:
        candidates.append(Path(scan_report_path))
    candidates.extend(
        [
            root / ".mc-lang-packer" / "scan_report.json",
            root / ".mc-lang-packer" / "scan-output" / "scan_report.json",
            root / "scan_report.json",
        ]
    )
    for candidate in candidates:
        payload = _load_json_dict(candidate)
        if payload is not None and isinstance(payload.get("jars"), list):
            scan_report = payload
            scan_path = candidate
            break
    records = _scan_jar_records(scan_report)
    records_by_modid: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        modid = record.get("modid")
        if isinstance(modid, str) and modid:
            records_by_modid.setdefault(modid, []).append(record)
    results_by_modid: dict[str, list[dict[str, Any]]] = {}
    results_keys: dict[tuple[str, str], set[str]] = {}
    results_jars: dict[str, set[str]] = {}
    result_payload = translation_results if isinstance(translation_results, Mapping) else None
    if result_payload is not None:
        for item in result_payload.get("results") or []:
            if not isinstance(item, Mapping):
                continue
            modid = item.get("modid")
            key = item.get("key")
            if not isinstance(modid, str) or not modid:
                continue
            results_by_modid.setdefault(modid, []).append(dict(item))
            language = str(
                item.get("target_language")
                or result_payload.get("target_language")
                or ""
            ).strip().lower()
            if language and isinstance(key, str):
                results_keys.setdefault((modid, language), set()).add(key)
            jar = item.get("jar")
            if isinstance(jar, str) and jar:
                results_jars.setdefault(modid, set()).add(jar)
    return {
        "scan_report": scan_report,
        "scan_report_path": scan_path,
        "records_by_modid": records_by_modid,
        "results_by_modid": results_by_modid,
        "results_keys": results_keys,
        "results_jars": results_jars,
    }


def _source_for_modid(
    modid: str,
    language: str | None,
    sources: Mapping[str, Any],
    source_map: Mapping[str, str] | None,
) -> dict[str, Any]:
    record = None
    for candidate in sources["records_by_modid"].get(modid, []):
        record = candidate
        break
    scan_record_path = record.get("path") if record else None
    if record:
        source_mod, source_mod_path, _raw = _source_paths_for_record(record, source_map)
    else:
        jars = sorted(sources["results_jars"].get(modid, set()))
        raw = jars[0] if jars else None
        mapped = (source_map or {}).get(raw) if raw else None
        source_path = mapped or raw
        source_mod_path = _posix_abs(source_path) if source_path else None
        source_mod = Path(source_mod_path).name if source_mod_path else None
    return {
        "record": record,
        "source_mod": source_mod,
        "source_mod_path": source_mod_path,
        "scan_record_path": scan_record_path,
    }


def _metadata_for_modid(
    modid: str,
    source: Mapping[str, Any],
    sources: Mapping[str, Any],
    cache: dict[tuple[str, str], LocalDisplayMetadata | None],
    source_map: Mapping[str, str] | None,
) -> LocalDisplayMetadata | None:
    candidates: list[str] = []
    if source.get("source_mod_path"):
        candidates.append(str(source["source_mod_path"]))
    record = source.get("record") or {}
    if isinstance(record.get("path"), str):
        candidates.append((source_map or {}).get(record["path"], record["path"]))
    for jar in sorted(sources["results_jars"].get(modid, set())):
        candidates.append((source_map or {}).get(jar, jar))
    for candidate in candidates:
        if not candidate:
            continue
        metadata = _local_metadata_for_jar(candidate, modid, cache)
        if metadata is not None:
            return metadata
    return None


def _common_provenance(
    root: Path,
    *,
    scan_report_path: str | os.PathLike[str] | None,
    translation_results_path: str | os.PathLike[str] | None,
) -> tuple[str | None, str | None]:
    scan_value = (
        _posix_abs(scan_report_path)
        if scan_report_path
        else _posix_abs(root / ".mc-lang-packer" / "scan_report.json")
    )
    if scan_value and not Path(scan_value).is_file():
        alt_scan = _posix_abs(root / ".mc-lang-packer" / "scan-output" / "scan_report.json")
        if alt_scan and Path(alt_scan).is_file():
            scan_value = alt_scan
    if scan_value and not Path(scan_value).is_file():
        alt = _posix_abs(root / "scan_report.json")
        if alt and Path(alt).is_file():
            scan_value = alt
    results_value = _posix_abs(
        translation_results_path or (root / "translation_results.json")
    )
    return scan_value, results_value


def _readable_equivalent(
    root: Path,
    language: str | None,
    sha256: str,
    excluded: set[str],
) -> str | None:
    if not is_valid_language(language) or not root.is_dir():
        return None
    for child in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
        if not child.is_file() or child.suffix.lower() != ".json":
            continue
        if child.name in _ROOT_RESERVED_FILES or child.name.casefold() in excluded:
            continue
        match = _READABLE_SUFFIX_RE.match(child.name)
        if not match or match.group("lang").lower() != str(language).lower():
            continue
        if _sha256_file(child) == sha256:
            return child.name
    return None


def _root_readable_candidates(root: Path, excluded: set[str]) -> list[Path]:
    result: list[Path] = []
    if not root.is_dir():
        return result
    for child in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
        if not child.is_file() or child.suffix.lower() != ".json":
            continue
        if child.name in _ROOT_RESERVED_FILES or child.name.casefold() in excluded:
            continue
        if child.name.startswith("."):
            continue
        if _READABLE_SUFFIX_RE.match(child.name) is None:
            continue
        result.append(child)
    return result


def infer_modid_from_lang_prefixes(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Infer a modid from consistent key namespaces (never from the file name)."""

    namespaces: dict[str, int] = {}
    unprefixed = 0
    total = 0
    for key in payload:
        if not isinstance(key, str):
            unprefixed += 1
            total += 1
            continue
        total += 1
        parts = key.split(".")
        namespace: str | None = None
        if len(parts) >= 3:
            namespace = parts[1].strip()
        elif len(parts) == 2 and parts[0].strip().lower() in _TWO_PART_NAMESPACE_CATEGORIES:
            namespace = parts[1].strip()
        if (
            namespace
            and namespace != "minecraft"
            and valid_modid(namespace)
        ):
            namespaces[namespace] = namespaces.get(namespace, 0) + 1
        else:
            unprefixed += 1
    ratio = (unprefixed / total) if total else 1.0
    result: dict[str, Any] = {
        "mod_id": None,
        "namespaces": dict(namespaces),
        "unprefixed_count": unprefixed,
        "total": total,
        "unprefixed_ratio": ratio,
        "reason": "",
    }
    if total == 0:
        result["reason"] = "empty_json"
        return result
    if len(namespaces) > 1:
        result["reason"] = "multiple_namespaces"
        return result
    if len(namespaces) == 0:
        result["reason"] = "no_namespace_prefix"
        return result
    if unprefixed > 5 or ratio > 0.30:
        result["reason"] = "too_many_unprefixed_keys"
        return result
    result["mod_id"] = next(iter(namespaces))
    result["reason"] = "consistent_namespace"
    return result


def _modid_from_results_keys(
    payload: Mapping[str, Any],
    language: str | None,
    results_keys: Mapping[tuple[str, str], set[str]],
) -> tuple[str | None, str]:
    file_keys = {key for key in payload if isinstance(key, str)}
    if not file_keys:
        return None, "empty_json"
    scored: list[tuple[float, str]] = []
    for (modid, lang), keys in results_keys.items():
        if language and is_valid_language(language) and lang != language.lower():
            continue
        if not keys:
            continue
        union = file_keys | keys
        intersection = file_keys & keys
        score = len(intersection) / len(union) if union else 0.0
        if score >= 0.80:
            scored.append((score, modid))
    if not scored:
        return None, "no_matching_results_keys"
    scored.sort(reverse=True)
    top_score = scored[0][0]
    top_modids = {modid for score, modid in scored if abs(score - top_score) < 1e-9}
    if len(top_modids) != 1:
        return None, "ambiguous_results_keys"
    return next(iter(top_modids)), "results_key_match"


def _single_scan_modid(scan_report: Mapping[str, Any] | None) -> str | None:
    if not isinstance(scan_report, Mapping):
        return None
    modids = {
        item.get("modid")
        for item in scan_report.get("jars") or []
        if isinstance(item, Mapping)
        and isinstance(item.get("modid"), str)
        and valid_modid(item.get("modid"))
    }
    if len(modids) == 1:
        return next(iter(modids))
    return None


def _combine_recovery_modid(
    *,
    results_modid: str | None,
    prefix_modid: str | None,
    scan_modid: str | None,
) -> tuple[str | None, list[str], str]:
    signals: list[tuple[str, str]] = []
    if results_modid:
        signals.append(("results", results_modid))
    if prefix_modid:
        signals.append(("key_prefix", prefix_modid))
    if scan_modid:
        signals.append(("scan_report", scan_modid))
    values = {value for _label, value in signals}
    if len(values) == 1:
        chosen = next(iter(values))
        return chosen, [label for label, _value in signals], "confirmed"
    if not values:
        return None, [], "no_evidence"
    return None, [f"{label}:{value}" for label, value in signals], "conflicting_evidence"


def _build_recovered_entry(
    *,
    root: Path,
    modid: str | None,
    language: str | None,
    readable_file: str,
    internal_file: str,
    payload: Mapping[str, Any] | None,
    json_valid: bool,
    data: bytes | None,
    local_metadata: LocalDisplayMetadata | None,
    modrinth_info: Mapping[str, Any] | None,
    source: Mapping[str, Any] | None,
    scan_report_path: str | None,
    translation_results_path: str | None,
    created_at: str,
    updated_at: str,
    used_ids: set[str],
    status_override: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    entry = default_entry()
    source = source or {}
    filename_hints = _filename_hints_for_source(source)
    if modid is not None and valid_modid(modid):
        display = _display_kwargs(
            modid,
            local_metadata=local_metadata,
            modrinth_info=modrinth_info,
            lang=payload,
            existing=None,
            filename_hints=filename_hints,
        )
        entry.update(
            {
                "mod_id": modid,
                "display_name": display["display_name"],
                "english_name": display["english_name"],
                "display_name_source": display["display_name_source"],
                "display_name_confidence": display["display_name_confidence"],
                "metadata_file": display["metadata_file"],
                "version": display["version"],
                "english_name_source": display.get("english_name_source"),
                "filename_name_candidate": display.get("filename_name_candidate"),
                "filename_name_raw": display.get("filename_name_raw"),
                "filename_name_confirmed": False,
                "display_name_source_raw": None,
                "modid_source": (source.get("record") or {}).get("modid_source"),
            }
        )
        default_status = "completed" if json_valid else "failed"
    else:
        entry.update(
            {
                "mod_id": None,
                "display_name": "未确认模组",
                "english_name": "Unknown Mod",
                "display_name_source": "fallback_english",
                "display_name_confidence": None,
                "metadata_file": None,
                "version": None,
            }
        )
        default_status = "mod_id_unconfirmed"
    if language is not None and not is_valid_language(language):
        language = None
        if default_status == "completed":
            default_status = "failed"
            error_message = error_message or "语言代码无效"
    readable_abs = readable_path(root, {"readable_file": readable_file})
    sha = _sha256_bytes(data) if data is not None else (
        _sha256_file(readable_abs) if readable_abs is not None else None
    )
    readable_size = len(data) if data is not None else 0
    entry.update(
        {
            "file_id": _allocate_file_id(modid, language, used_ids),
            "readable_file": readable_file,
            "internal_file": internal_file,
            "language": language,
            "key_count": len(payload) if payload is not None else 0,
            "status": status_override or default_status,
            "json_valid": bool(json_valid),
            "source_mod": source.get("source_mod"),
            "source_mod_path": source.get("source_mod_path"),
            "scan_report_path": scan_report_path,
            "translation_results_path": translation_results_path,
            "created_at": created_at,
            "updated_at": updated_at,
            "deleted_at": None,
            "file_size": readable_size,
            "sha256": sha,
            "readable_file_size": readable_size,
            "readable_file_sha256": sha,
            "error_message": error_message,
            "internal_file_present": bool(
                internal_file
                and internal_path(root, {"internal_file": internal_file}).is_file()
            ),
        }
    )
    if not json_valid and not entry.get("error_message"):
        entry["error_message"] = "可读 JSON 缺失或损坏"
    return normalize_entry(entry)


def recover_manifest(
    root: str | os.PathLike[str],
    *,
    scan_report_path: str | os.PathLike[str] | None = None,
    translation_results_path: str | os.PathLike[str] | None = None,
    source_map: Mapping[str, str] | None = None,
    when: str | None = None,
) -> dict[str, Any] | None:
    """Rebuild a manifest for an old directory without one (no filename guessing)."""

    root_path = Path(root)
    stamp = when or now_iso()
    results_payload = _load_json_dict(
        Path(translation_results_path)
        if translation_results_path
        else root_path / "translation_results.json"
    )
    sources = _extract_sources(
        root_path,
        scan_report_path=scan_report_path,
        translation_results=results_payload,
        source_map=source_map,
    )
    scan_value, results_value = _common_provenance(
        root_path,
        scan_report_path=scan_report_path,
        translation_results_path=translation_results_path,
    )
    metadata_cache: dict[tuple[str, str], LocalDisplayMetadata | None] = {}
    used_ids: set[str] = set()
    claimed_names: set[str] = set()
    entries: list[dict[str, Any]] = []
    internal_drafts: dict[str, dict[str, Any]] = {}
    internal_dir = root_path / "translated"
    if internal_dir.is_dir():
        for mod_dir in sorted(internal_dir.iterdir(), key=lambda item: item.name.casefold()):
            if not mod_dir.is_dir():
                continue
            for draft in sorted(mod_dir.glob("*.json"), key=lambda item: item.name.casefold()):
                lang = draft.stem.lower()
                try:
                    raw_bytes = draft.read_bytes()
                except OSError:
                    continue
                valid, payload, _data = _read_json_language(draft)
                internal_drafts[draft.relative_to(root_path).as_posix()] = {
                    "mod_dir": mod_dir.name,
                    "modid": mod_dir.name if valid_modid(mod_dir.name) else None,
                    "language": lang if is_valid_language(lang) else None,
                    "raw_language": lang,
                    "path": draft,
                    "rel": draft.relative_to(root_path).as_posix(),
                    "bytes": raw_bytes,
                    "json_valid": valid,
                    "payload": payload,
                }

    # Match existing root readable files with identical internal drafts first.
    internal_matched_files: dict[str, str] = {}
    for key, draft in internal_drafts.items():
        if not draft["json_valid"] or draft["language"] is None:
            continue
        sha = _sha256_bytes(draft["bytes"])
        found = _readable_equivalent(
            root_path, draft["language"], sha, claimed_names
        )
        if found:
            internal_matched_files[key] = found
            claimed_names.add(found.casefold())

    # Reserve existing root readable files for the root-only pass.
    leftover_roots = [
        child
        for child in _root_readable_candidates(root_path, claimed_names)
        if child.name.casefold() not in {name.casefold() for name in internal_matched_files.values()}
    ]
    reserved_root_names = {child.name.casefold() for child in leftover_roots}

    for key in sorted(internal_drafts, key=lambda item: item.casefold()):
        draft = internal_drafts[key]
        modid = draft["modid"]
        language = draft["language"]
        payload = draft["payload"]
        source = _source_for_modid(modid or "", language, sources, source_map) if modid else {}
        metadata = (
            _metadata_for_modid(modid, source, sources, metadata_cache, source_map)
            if modid
            else None
        )
        modrinth_info = _modrinth_info_for_record(source.get("record") or {}) if source else None
        readable_file = internal_matched_files.get(key)
        if readable_file is None:
            display_for_name = (
                resolve_display_name(
                    modid or "",
                    metadata=metadata,
                    modrinth=modrinth_info,
                    lang=payload,
                    filename_hints=_filename_hints_for_source(source),
                )
                if modid
                else {"display_name": "未确认模组"}
            )
            readable_file = _allocate_readable_filename(
                display_for_name["display_name"],
                modid or "unknown_mod",
                language or "unknown",
                claimed=claimed_names,
                reserved_extra=reserved_root_names,
            )
            try:
                _write_bytes_atomic(root_path / readable_file, draft["bytes"])
            except OSError as exc:
                raise ManifestError(f"无法导出可读翻译文件：{exc}") from exc
        internal_file = draft["rel"]
        status = None
        error_message = None
        if modid is None:
            status = "mod_id_unconfirmed"
            error_message = "无法确认真实模组 ID，禁止自动打包"
        elif not draft["json_valid"]:
            status = "failed"
            error_message = "阶段 2 内部 JSON 损坏"
        entry = _build_recovered_entry(
            root=root_path,
            modid=modid,
            language=language,
            readable_file=readable_file,
            internal_file=internal_file,
            payload=payload,
            json_valid=draft["json_valid"],
            data=draft["bytes"],
            local_metadata=metadata,
            modrinth_info=modrinth_info,
            source=source,
            scan_report_path=scan_value,
            translation_results_path=results_value,
            created_at=stamp,
            updated_at=stamp,
            used_ids=used_ids,
            status_override=status,
            error_message=error_message,
        )
        entries.append(entry)

    # Root-only readable JSONs: infer modid from key prefixes/results/scan report.
    scan_modid = _single_scan_modid(sources["scan_report"])
    for child in sorted(leftover_roots, key=lambda item: item.name.casefold()):
        valid, payload, data = _read_json_language(child)
        match = _READABLE_SUFFIX_RE.match(child.name)
        language = match.group("lang").lower() if match else None
        if language is not None and not is_valid_language(language):
            language = None
        prefix_info = (
            infer_modid_from_lang_prefixes(payload)
            if payload is not None
            else {"mod_id": None, "reason": "invalid_json"}
        )
        results_modid, results_reason = (
            _modid_from_results_keys(payload, language, sources["results_keys"])
            if payload is not None
            else (None, "invalid_json")
        )
        modid, evidence_labels, combine_reason = _combine_recovery_modid(
            results_modid=results_modid,
            prefix_modid=prefix_info.get("mod_id"),
            scan_modid=scan_modid,
        )
        source = _source_for_modid(modid or "", language, sources, source_map) if modid else {}
        metadata = (
            _metadata_for_modid(modid, source, sources, metadata_cache, source_map)
            if modid
            else None
        )
        modrinth_info = _modrinth_info_for_record(source.get("record") or {}) if source else None
        internal_file = (
            f"translated/{modid}/{language}.json"
            if modid and language
            else ""
        )
        used_ids_before = set(used_ids)
        if modid:
            entry = _build_recovered_entry(
                root=root_path,
                modid=modid,
                language=language,
                readable_file=child.name,
                internal_file=internal_file,
                payload=payload,
                json_valid=valid,
                data=data,
                local_metadata=metadata,
                modrinth_info=modrinth_info,
                source=source,
                scan_report_path=scan_value,
                translation_results_path=results_value,
                created_at=stamp,
                updated_at=stamp,
                used_ids=used_ids,
                status_override=None if valid else "failed",
                error_message=None if valid else "可读 JSON 损坏",
            )
        else:
            reason = (
                combine_reason
                if combine_reason != "no_evidence"
                else prefix_info.get("reason") or results_reason or "no_evidence"
            )
            entry = _build_recovered_entry(
                root=root_path,
                modid=None,
                language=language,
                readable_file=child.name,
                internal_file=internal_file,
                payload=payload,
                json_valid=valid,
                data=data,
                local_metadata=None,
                modrinth_info=None,
                source=None,
                scan_report_path=scan_value,
                translation_results_path=results_value,
                created_at=stamp,
                updated_at=stamp,
                used_ids=used_ids,
                status_override="mod_id_unconfirmed",
                error_message=(
                    "无法确认真实模组 ID，禁止自动打包"
                    + (f"（{', '.join(evidence_labels)}）" if evidence_labels else f"（{reason}）")
                ),
            )
        entries.append(entry)
        claimed_names.add(child.name.casefold())

    if not entries:
        return None
    entries.sort(
        key=lambda item: (
            str(item.get("mod_id") or "").casefold(),
            str(item.get("language") or "").casefold(),
            str(item.get("readable_file") or "").casefold(),
        )
    )
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "generated_at": stamp,
        "updated_at": stamp,
        "translation_directory": root_path.resolve().as_posix(),
        "entries": entries,
    }
    validate_manifest(manifest)
    return manifest


def load_or_recover_manifest(
    root: str | os.PathLike[str],
    *,
    scan_report_path: str | os.PathLike[str] | None = None,
    translation_results_path: str | os.PathLike[str] | None = None,
    source_map: Mapping[str, str] | None = None,
    when: str | None = None,
    write_recovered: bool = True,
    archive_check_method: str = "refresh",
) -> dict[str, Any] | None:
    root_path = Path(root)
    if manifest_file(root_path).is_file():
        return load_manifest(
            root_path,
            sync=True,
            when=when,
            archive_check_method=archive_check_method,
        )
    manifest = recover_manifest(
        root_path,
        scan_report_path=scan_report_path,
        translation_results_path=translation_results_path,
        source_map=source_map,
        when=when,
    )
    if manifest is not None and write_recovered:
        write_manifest_atomic(root_path, manifest)
    return manifest


def _failed_result_modids(
    results_entries: Sequence[Mapping[str, Any]],
    failed_payload: Mapping[str, Any] | None,
) -> set[str]:
    failed: set[str] = set()
    for item in results_entries:
        status = item.get("status")
        validation = item.get("validation")
        validation_failed = isinstance(validation, Mapping) and validation.get("passed") is False
        if status == "failed" or validation_failed:
            modid = item.get("modid")
            if isinstance(modid, str) and modid:
                failed.add(modid)
    if isinstance(failed_payload, Mapping):
        for key in ("failed_translations", "items", "failures"):
            value = failed_payload.get(key)
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, Mapping):
                        modid = item.get("modid")
                        if isinstance(modid, str) and modid:
                            failed.add(modid)
        modid = failed_payload.get("modid")
        if isinstance(modid, str) and modid:
            failed.add(modid)
    return failed


def _display_info_for_modid(
    modid: str,
    *,
    root: Path,
    sources: Mapping[str, Any],
    metadata_cache: dict[tuple[str, str], LocalDisplayMetadata | None],
    source_map: Mapping[str, str] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    source = _source_for_modid(modid, None, sources, source_map)
    metadata = _metadata_for_modid(modid, source, sources, metadata_cache, source_map)
    modrinth = _modrinth_info_for_record(source.get("record") or {}) if source else None
    return source, {"metadata": metadata, "modrinth": modrinth}


def export_translation_manifest(
    root: str | os.PathLike[str],
    *,
    scan_report_path: str | os.PathLike[str] | None = None,
    translation_results_path: str | os.PathLike[str] | None = None,
    target_language: str | None = None,
    translation_failed: bool = False,
    source_map: Mapping[str, str] | None = None,
    when: str | None = None,
) -> dict[str, Any] | None:
    """Export readable JSONs and atomically create/update the manifest.

    Does nothing (returns existing manifest or None) when no recoverable
    results/drafts exist, so an empty manifest is never created at task start.
    """

    root_path = Path(root)
    stamp = when or now_iso()
    existing_manifest = load_manifest(root_path, sync=True, when=stamp)
    existing_entries: list[dict[str, Any]] = (
        [dict(item) for item in existing_manifest["entries"]]
        if existing_manifest is not None
        else []
    )
    results_path = Path(
        translation_results_path or (root_path / "translation_results.json")
    )
    results_payload = _load_json_dict(results_path)
    failed_payload = _load_json_dict(root_path / "failed_translations.json")
    sources = _extract_sources(
        root_path,
        scan_report_path=scan_report_path,
        translation_results=results_payload,
        source_map=source_map,
    )
    scan_value, results_value = _common_provenance(
        root_path,
        scan_report_path=scan_report_path,
        translation_results_path=translation_results_path,
    )
    metadata_cache: dict[tuple[str, str], LocalDisplayMetadata | None] = {}
    failed_modids = _failed_result_modids(
        (results_payload or {}).get("results", []) if isinstance(results_payload, Mapping) else [],
        failed_payload,
    )
    summary = results_payload.get("summary") if isinstance(results_payload, Mapping) else None
    if isinstance(summary, Mapping) and int(summary.get("failed") or 0) > 0:
        # Per-result statuses usually identify the mod; if not, be conservative
        # and mark current entries failed so they cannot be packed accidentally.
        if not failed_modids:
            translation_failed = True

    # Group results by (modid, language).
    result_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if isinstance(results_payload, Mapping):
        top_lang = target_language or results_payload.get("target_language") or ""
        for item in results_payload.get("results") or []:
            if not isinstance(item, Mapping):
                continue
            modid = str(item.get("modid") or "").strip()
            language = str(
                item.get("target_language") or top_lang or ""
            ).strip().lower()
            if not modid or not language:
                continue
            result_groups.setdefault((modid, language), []).append(dict(item))

    current: list[dict[str, Any]] = []
    current_bytes: dict[tuple[str, str], bytes | None] = {}
    handled_modlangs: set[tuple[str, str]] = set()

    for (modid, language), group_results in sorted(result_groups.items()):
        handled_modlangs.add((modid, language))
        draft_path = root_path / "translated" / modid / f"{language}.json"
        valid, payload, data = (
            _read_json_language(draft_path) if draft_path.is_file() else (False, None, None)
        )
        mod_failed = bool(translation_failed) or modid in failed_modids or not valid
        if not draft_path.is_file():
            mod_failed = True
        source, info = _display_info_for_modid(
            modid,
            root=root_path,
            sources=sources,
            metadata_cache=metadata_cache,
            source_map=source_map,
        )
        existing = next(
            (
                item
                for item in existing_entries
                if item.get("mod_id") == modid and item.get("language") == language
            ),
            None,
        )
        display = _display_kwargs(
            modid,
            local_metadata=info["metadata"],
            modrinth_info=info["modrinth"],
            lang=payload,
            existing=existing,
            filename_hints=_filename_hints_for_source(source, existing),
        )
        entry = _make_export_entry(
            modid=modid,
            language=language,
            source=source,
            display=display,
            existing=existing,
            scan_value=scan_value,
            results_value=results_value,
            payload=payload,
            data=data,
            json_valid=valid,
            status="failed" if mod_failed else "completed",
            error_message=(
                "翻译失败或仅生成部分结果，需重新翻译成功后才能打包"
                if mod_failed
                else None
            ),
            stamp=stamp,
        )
        current.append(entry)
        entry["internal_file_present"] = draft_path.is_file()
        current_bytes[(modid, language)] = data if valid else None

    # Drafts with no corresponding result entries are recoverable but failed.
    internal_dir = root_path / "translated"
    if internal_dir.is_dir():
        for mod_dir in sorted(internal_dir.iterdir(), key=lambda item: item.name.casefold()):
            if not mod_dir.is_dir():
                continue
            modid = mod_dir.name
            for draft in sorted(mod_dir.glob("*.json"), key=lambda item: item.name.casefold()):
                language = draft.stem.lower()
                group = (modid, language)
                if group in handled_modlangs:
                    continue
                handled_modlangs.add(group)
                if not valid_modid(modid) or not is_valid_language(language):
                    continue
                valid, payload, data = _read_json_language(draft)
                source, info = _display_info_for_modid(
                    modid,
                    root=root_path,
                    sources=sources,
                    metadata_cache=metadata_cache,
                    source_map=source_map,
                )
                existing = next(
                    (
                        item
                        for item in existing_entries
                        if item.get("mod_id") == modid and item.get("language") == language
                    ),
                    None,
                )
                display = _display_kwargs(
                    modid,
                    local_metadata=info["metadata"],
                    modrinth_info=info["modrinth"],
                    lang=payload,
                    existing=existing,
                    filename_hints=_filename_hints_for_source(source, existing),
                )
                key_count = len(payload) if isinstance(payload, dict) else 0

                if not valid or payload is None or key_count <= 0:
                    missing_result_status = "failed"
                    missing_result_error = "翻译失败或仅生成部分结果，需重新翻译成功后才能打包"
                elif (
                    existing is not None
                    and existing.get("status") == "completed"
                    and existing.get("json_valid") is True
                    and int(existing.get("key_count") or 0) > 0
                ):
                    missing_result_status = "historical"
                    missing_result_error = (
                        "当前翻译报告未记录此条目；保留历史翻译，"
                        "需手动恢复并确认后才能参与当前打包"
                    )
                else:
                    missing_result_status = "historical"
                    missing_result_error = (
                        "当前翻译报告未记录此条目；来源待确认，"
                        "需手动恢复并确认后才能参与当前打包"
                    )

                entry = _make_export_entry(
                    modid=modid,
                    language=language,
                    source=source,
                    display=display,
                    existing=existing,
                    scan_value=scan_value,
                    results_value=results_value,
                    payload=payload,
                    data=data,
                    json_valid=valid,
                    status=missing_result_status,
                    error_message=missing_result_error,
                    stamp=stamp,
                )
                current.append(entry)
                entry["internal_file_present"] = draft.is_file()
                current_bytes[(modid, language)] = data if valid else None

    if not current:
        return existing_manifest

    # Merge with existing entries, preserving untouched records and deletion
    # history.  Match by (mod_id, language) for current entries.
    entries: list[dict[str, Any]] = [dict(item) for item in existing_entries]
    match_by_modlang: dict[tuple[str, str], int] = {}
    for index, item in enumerate(entries):
        key = (str(item.get("mod_id") or ""), str(item.get("language") or ""))
        if key not in match_by_modlang:
            match_by_modlang[key] = index
    for entry in current:
        key = (str(entry.get("mod_id") or ""), str(entry.get("language") or ""))
        if key in match_by_modlang:
            index = match_by_modlang[key]
            old = entries[index]
            entry["file_id"] = old.get("file_id") or entry["file_id"]
            entry["created_at"] = old.get("created_at") or entry["created_at"]
            entries[index] = entry
        else:
            entries.append(entry)

    # Allocate readable filenames for current entries.  An existing, still
    # valid readable file is NEVER auto-renamed or deleted just because the
    # display name changed (for example after a PCL filename hint is found):
    # renaming/archiving is an explicit player action.
    all_owned = _existing_readable_names(root_path, entries)
    reserved_extra = _filesystem_extra_names(root_path, all_owned)
    claimed: set[str] = set()
    current_ids = {entry["file_id"] for entry in current}
    # Reserve existing names of untouched entries.
    for entry in entries:
        if entry["file_id"] in current_ids:
            continue
        name = str(entry.get("readable_file") or "")
        if name:
            claimed.add(name.casefold())
    preserved_current_names: set[str] = set()
    for entry in current:
        old = next(
            (item for item in existing_entries if item.get("file_id") == entry.get("file_id")),
            None,
        )
        old_name = str((old or {}).get("readable_file") or "")
        if old_name and (root_path / old_name).is_file():
            preserved_current_names.add(old_name.casefold())
            claimed.add(old_name.casefold())
    used_ids = {str(item.get("file_id")) for item in entries}
    for entry in current:
        if not entry.get("file_id") or entry["file_id"] not in used_ids:
            entry["file_id"] = _allocate_file_id(
                entry.get("mod_id"), entry.get("language"), used_ids
            )
        old = next(
            (item for item in existing_entries if item.get("file_id") == entry["file_id"]),
            None,
        )
        old_name = str((old or {}).get("readable_file") or "")
        old_path = root_path / old_name if old_name else None
        if (
            old_path is not None
            and old_path.is_file()
            and old_name.casefold() in preserved_current_names
        ):
            entry["readable_file"] = old_name
        else:
            entry["readable_file"] = _allocate_readable_filename(
                str(entry.get("display_name") or ""),
                str(entry.get("mod_id") or "unknown_mod"),
                str(entry.get("language") or "unknown"),
                claimed=claimed,
                reserved_extra=reserved_extra,
            )

    # Write/refresh readable files.  Identical bytes are left untouched so
    # mtimes survive idempotent re-translation/packaging.
    for entry in current:
        data = current_bytes.get((entry.get("mod_id"), entry.get("language")))
        old_entry = next(
            (
                item
                for item in existing_entries
                if item.get("file_id") == entry.get("file_id")
            ),
            None,
        )
        target = root_path / str(entry["readable_file"])
        if data is not None and entry.get("json_valid"):
            try:
                existing_data = target.read_bytes() if target.is_file() else None
            except OSError:
                existing_data = None
            wrote = False
            if existing_data != data:
                try:
                    _write_bytes_atomic(target, data)
                    wrote = True
                except OSError as exc:
                    raise ManifestError(f"无法写入可读翻译文件 {target.name}：{exc}") from exc
            entry["file_size"] = len(data)
            entry["sha256"] = _sha256_bytes(data)
            entry["readable_file_size"] = entry["file_size"]
            entry["readable_file_sha256"] = entry["sha256"]
            if (
                wrote
                or old_entry is None
                or old_entry.get("readable_file") != entry["readable_file"]
            ):
                entry["updated_at"] = stamp
        else:
            entry["json_valid"] = False
            if target.is_file():
                entry["file_size"] = target.stat().st_size
                entry["sha256"] = _sha256_file(target)
            else:
                entry["file_size"] = 0
                entry["sha256"] = None
            entry["readable_file_size"] = entry["file_size"]
            entry["readable_file_sha256"] = entry["sha256"]
            entry["updated_at"] = stamp
        entry["deleted_at"] = None
        internal_candidate = internal_path(root_path, entry)
        entry["internal_file_present"] = bool(
            internal_candidate is not None and internal_candidate.is_file()
        )

    # Sync untouched entries (and reflect internally deleted files).
    manifest_preview = {
        "manifest_version": MANIFEST_VERSION,
        "generated_at": (
            existing_manifest.get("generated_at")
            if existing_manifest is not None
            else stamp
        ),
        "updated_at": stamp,
        "translation_directory": (
            existing_manifest.get("translation_directory")
            if existing_manifest is not None
            and existing_manifest.get("translation_directory")
            else root_path.resolve().as_posix()
        ),
        "entries": entries,
    }
    sync_manifest_with_files(
        root_path,
        manifest_preview,
        when=stamp,
        skip_file_ids={str(entry.get("file_id")) for entry in current},
    )
    validate_manifest(manifest_preview)
    write_manifest_atomic(root_path, manifest_preview)
    return manifest_preview


def _make_export_entry(
    *,
    modid: str,
    language: str,
    source: Mapping[str, Any],
    display: Mapping[str, Any],
    existing: Mapping[str, Any] | None,
    scan_value: str | None,
    results_value: str | None,
    payload: Mapping[str, Any] | None,
    data: bytes | None,
    json_valid: bool,
    status: str,
    error_message: str | None,
    stamp: str,
) -> dict[str, Any]:
    entry = default_entry()
    old = dict(existing or {})
    data_size = len(data) if data is not None else 0
    data_sha = _sha256_bytes(data) if data is not None else None
    entry.update(
        {
            "file_id": old.get("file_id") or "",
            "readable_file": old.get("readable_file") or "",
            "internal_file": f"translated/{modid}/{language}.json",
            "mod_id": modid,
            "display_name": display["display_name"],
            "english_name": display["english_name"],
            "display_name_source": display["display_name_source"],
            "display_name_confidence": display["display_name_confidence"],
            "display_name_source_raw": display.get("display_name_source_raw"),
            "english_name_source": display.get("english_name_source")
            or old.get("english_name_source"),
            "filename_name_candidate": display.get("filename_name_candidate"),
            "filename_name_raw": display.get("filename_name_raw"),
            "filename_name_confirmed": bool(display.get("filename_name_confirmed")),
            "modid_source": (source.get("record") or {}).get("modid_source")
            or old.get("modid_source"),
            "metadata_file": display.get("metadata_file"),
            "version": display.get("version"),
            "language": language,
            "key_count": len(payload) if payload is not None else 0,
            "status": status,
            "json_valid": bool(json_valid),
            "source_mod": source.get("source_mod")
            or (existing or {}).get("source_mod"),
            "source_mod_path": source.get("source_mod_path")
            or (existing or {}).get("source_mod_path"),
            "scan_report_path": scan_value
            or (existing or {}).get("scan_report_path"),
            "translation_results_path": results_value
            or (existing or {}).get("translation_results_path"),
            "created_at": old.get("created_at") or stamp,
            "updated_at": stamp,
            "deleted_at": None,
            "file_size": data_size,
            "sha256": data_sha,
            "readable_file_size": data_size,
            "readable_file_sha256": data_sha,
            # History is carried forward untouched by export/retranslation.
            "previous_readable_file": old.get("previous_readable_file"),
            "previous_readable_file_size": old.get("previous_readable_file_size"),
            "previous_readable_file_sha256": old.get("previous_readable_file_sha256"),
            "readable_file_renamed_at": old.get("readable_file_renamed_at"),
            "archived_readable_file": old.get("archived_readable_file"),
            "archived_readable_file_size": old.get("archived_readable_file_size"),
            "archived_readable_file_sha256": old.get("archived_readable_file_sha256"),
            "archived_at": old.get("archived_at"),
            "archived_reason": old.get("archived_reason"),
            "archived_readable_file_status": old.get("archived_readable_file_status"),
            "archived_readable_file_deleted_at": old.get(
                "archived_readable_file_deleted_at"
            ),
            "archived_readable_file_deletion_method": old.get(
                "archived_readable_file_deletion_method"
            ),
            "archived_readable_file_deleted_sha256": old.get(
                "archived_readable_file_deleted_sha256"
            ),
            "error_message": error_message,
            "internal_file_present": False,
        }
    )
    if old:
        entry["tags"] = list(old.get("tags") or [])
    return normalize_entry(entry)


def _entry_or_raise(manifest: Mapping[str, Any], file_id: str) -> dict[str, Any]:
    entry = next(
        (item for item in manifest.get("entries", []) if item.get("file_id") == file_id),
        None,
    )
    if entry is None:
        raise ManifestError(f"未找到翻译条目：{file_id}")
    return entry


def _sanitize_manual_readable_name(value: Any) -> str:
    text = str(value or "").replace("\\", "/").split("/")[-1].strip()
    if not text:
        raise ManifestError("新可读文件名不能为空。")
    if text.lower().endswith(".json"):
        text = text[:-5]
    cleaned = sanitize_filename_part(text)
    if not cleaned:
        raise ManifestError("新可读文件名无效。")
    return cleaned + ".json"


def _choose_readable_target(
    root_path: Path,
    manifest: Mapping[str, Any],
    entry: Mapping[str, Any],
    display_text: str,
    *,
    on_conflict: str = "cancel",
    new_readable_name: str | None = None,
) -> str:
    """Pick the target readable name without ever overwriting a file."""

    modid = str(entry.get("mod_id") or "unknown_mod")
    language = str(entry.get("language") or "unknown")
    old_name = str(entry.get("readable_file") or "")
    if new_readable_name is not None:
        target_name = _sanitize_manual_readable_name(new_readable_name)
    else:
        target_name = build_readable_filename(display_text, modid, language)
    if old_name and target_name.casefold() == old_name.casefold():
        return old_name
    other_names = {
        str(item.get(key) or "").casefold()
        for item in manifest.get("entries", [])
        if item.get("file_id") != entry.get("file_id")
        for key in ("readable_file", "archived_readable_file")
        if item.get(key)
    }
    if target_name.casefold() not in other_names and not (root_path / target_name).exists():
        return target_name
    if on_conflict == "auto_suffix" and new_readable_name is None:
        candidates: list[str] = [
            build_readable_filename(display_text, modid, language),
            build_readable_filename(display_text, modid, language, disambiguate=True),
        ]
        index = 2
        while True:
            candidate = build_readable_filename(
                display_text, modid, language, disambiguate=True, index=index
            )
            if candidate not in candidates:
                candidates.append(candidate)
            index += 1
            if index > 10000:
                break
        for candidate in candidates:
            if (
                candidate.casefold() not in other_names
                and not (root_path / candidate).exists()
            ):
                return candidate
        raise ManifestError("无法找到不冲突的可读文件名。")
    raise ReadableFileTargetExistsError(target_name, str(entry.get("file_id") or ""))


def _apply_display_update(
    root: str | os.PathLike[str],
    file_id: str,
    new_display_name: str,
    *,
    source: str,
    confirmed: bool,
    archive_old: bool = False,
    rename_readable: bool = True,
    on_conflict: str = "cancel",
    new_readable_name: str | None = None,
    when: str | None = None,
) -> dict[str, Any]:
    """Shared explicit display-name change with safe rename/archive history."""

    root_path = Path(root)
    text = normalize_display_text(new_display_name)
    if not text:
        raise ManifestError("显示名不能为空。")
    if source not in DISPLAY_NAME_SOURCES:
        raise ManifestError(f"非法的显示名来源：{source}")
    stamp = when or now_iso()
    manifest = load_manifest(root_path, sync=True, when=stamp)
    if manifest is None:
        raise ManifestError("翻译清单不存在。")
    entry = _entry_or_raise(manifest, file_id)
    if entry.get("status") == "deleted":
        raise ManifestError("已删除的翻译条目不能修改显示名。")
    old_path = readable_path(root_path, entry)
    if old_path is None or not old_path.is_file():
        raise ManifestError("可读翻译文件不存在，无法修改显示名。")
    if archive_old and not rename_readable:
        raise ManifestError("归档旧文件需要生成新的可读文件。")
    old_name = str(entry.get("readable_file") or "")
    old_bytes = old_path.read_bytes()
    old_size = len(old_bytes)
    old_sha = _sha256_bytes(old_bytes)
    if rename_readable:
        target_name = _choose_readable_target(
            root_path,
            manifest,
            entry,
            text,
            on_conflict=on_conflict,
            new_readable_name=new_readable_name,
        )
    else:
        target_name = old_name
    moving = bool(target_name) and target_name.casefold() != old_name.casefold()
    if archive_old and not moving:
        raise ManifestError("新的可读文件名与当前文件相同，无法另存旧文件。")
    new_path = root_path / target_name
    if moving:
        try:
            _write_bytes_atomic(new_path, old_bytes)
        except OSError as exc:
            raise ManifestError(f"无法写入新的可读翻译文件：{exc}") from exc
    entry["display_name"] = text
    entry["display_name_source"] = source
    entry["display_name_confidence"] = DISPLAY_NAME_CONFIDENCE[source]
    entry["filename_name_confirmed"] = bool(confirmed)
    raw_alias = None
    if source == "local_metadata":
        previous_raw = entry.get("display_name_source_raw")
        if _legacy_source_alias(previous_raw):
            raw_alias = previous_raw
    entry["display_name_source_raw"] = raw_alias
    entry["updated_at"] = stamp
    entry["deleted_at"] = None
    if moving:
        entry["readable_file"] = target_name
        entry["readable_file_size"] = old_size
        entry["readable_file_sha256"] = old_sha
        entry["file_size"] = old_size
        entry["sha256"] = old_sha
        if archive_old:
            # Archive only updates archived_*; previous_* is untouched.
            entry["archived_readable_file"] = old_name
            entry["archived_readable_file_size"] = old_size
            entry["archived_readable_file_sha256"] = old_sha
            entry["archived_at"] = stamp
            entry["archived_reason"] = "replaced_by_new_readable_file"
            entry["archived_readable_file_status"] = "completed"
            entry["archived_readable_file_deleted_at"] = None
            entry["archived_readable_file_deletion_method"] = None
            entry["archived_readable_file_deleted_sha256"] = None
        else:
            # Rename only updates previous_*; archived_* is untouched.
            entry["previous_readable_file"] = old_name
            entry["previous_readable_file_size"] = old_size
            entry["previous_readable_file_sha256"] = old_sha
            entry["readable_file_renamed_at"] = stamp
    else:
        entry["readable_file_size"] = old_size
        entry["readable_file_sha256"] = old_sha
        entry["file_size"] = old_size
        entry["sha256"] = old_sha
    manifest["updated_at"] = stamp
    if not manifest.get("translation_directory"):
        manifest["translation_directory"] = root_path.resolve().as_posix()
    validate_manifest(manifest)
    try:
        write_manifest_atomic(root_path, manifest)
    except BaseException:
        if moving:
            try:
                new_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    if moving and not archive_old:
        try:
            old_path.unlink(missing_ok=True)
        except OSError:
            pass
    return entry


def set_display_name(
    root: str | os.PathLike[str],
    file_id: str,
    new_display_name: str,
    *,
    when: str | None = None,
    on_conflict: str = "cancel",
    new_readable_name: str | None = None,
    archive_old: bool = False,
) -> dict[str, Any]:
    """Apply a manual override (user_override, 1.0) to display and filename.

    An existing target is never overwritten silently: default ``on_conflict``
    raises :class:`ReadableFileTargetExistsError`; pass ``auto_suffix`` after
    the player chooses numeric disambiguation.  ``archive_old=True`` keeps the
    old readable file and records it in ``archived_*`` instead of renaming.
    """

    return _apply_display_update(
        root,
        file_id,
        new_display_name,
        source="user_override",
        confirmed=False,
        archive_old=archive_old,
        rename_readable=True,
        on_conflict=on_conflict,
        new_readable_name=new_readable_name,
        when=when,
    )


def confirm_filename_name(
    root: str | os.PathLike[str],
    file_id: str,
    *,
    rename_readable: bool = False,
    archive_old: bool = False,
    on_conflict: str = "cancel",
    new_readable_name: str | None = None,
    when: str | None = None,
) -> dict[str, Any]:
    """Confirm/use the current filename candidate (source stays filename_hint)."""

    root_path = Path(root)
    manifest = load_manifest(root_path, sync=True, when=when)
    if manifest is None:
        raise ManifestError("翻译清单不存在。")
    entry = _entry_or_raise(manifest, file_id)
    candidate = entry.get("filename_name_candidate")
    if not isinstance(candidate, str) or not validate_filename_name_candidate(candidate):
        raise ManifestError("没有有效的文件名候选可供确认。")
    return _apply_display_update(
        root_path,
        file_id,
        candidate,
        source="filename_hint",
        confirmed=True,
        archive_old=archive_old,
        rename_readable=rename_readable,
        on_conflict=on_conflict,
        new_readable_name=new_readable_name,
        when=when,
    )


def use_filename_candidate(
    root: str | os.PathLike[str],
    file_id: str,
    *,
    archive_old: bool = False,
    on_conflict: str = "cancel",
    new_readable_name: str | None = None,
    when: str | None = None,
) -> dict[str, Any]:
    """Apply and confirm the filename candidate, optionally renaming the file."""

    return confirm_filename_name(
        root,
        file_id,
        rename_readable=True,
        archive_old=archive_old,
        on_conflict=on_conflict,
        new_readable_name=new_readable_name,
        when=when,
    )


def keep_old_filename_display(
    root: str | os.PathLike[str],
    file_id: str,
    *,
    when: str | None = None,
) -> dict[str, Any]:
    """Keep the old display name as user_override so rescans cannot replace it."""

    root_path = Path(root)
    stamp = when or now_iso()
    manifest = load_manifest(root_path, sync=True, when=stamp)
    if manifest is None:
        raise ManifestError("翻译清单不存在。")
    entry = _entry_or_raise(manifest, file_id)
    if entry.get("status") == "deleted":
        raise ManifestError("已删除的翻译条目不能保留显示名。")
    entry["display_name_source"] = "user_override"
    entry["display_name_confidence"] = 1.0
    entry["filename_name_confirmed"] = False
    entry["display_name_source_raw"] = None
    entry["updated_at"] = stamp
    manifest["updated_at"] = stamp
    validate_manifest(manifest)
    write_manifest_atomic(root_path, manifest)
    return entry


def rename_readable_file(
    root: str | os.PathLike[str],
    file_id: str,
    *,
    on_conflict: str = "cancel",
    new_readable_name: str | None = None,
    when: str | None = None,
) -> dict[str, Any]:
    """Explicitly rename the current readable file to match display_name."""

    manifest = load_manifest(root, sync=True, when=when)
    if manifest is None:
        raise ManifestError("翻译清单不存在。")
    entry = _entry_or_raise(manifest, file_id)
    return _apply_display_update(
        root,
        file_id,
        str(entry.get("display_name") or ""),
        source=str(entry.get("display_name_source") or "fallback_english"),
        confirmed=bool(entry.get("filename_name_confirmed")),
        archive_old=False,
        rename_readable=True,
        on_conflict=on_conflict,
        new_readable_name=new_readable_name,
        when=when,
    )


def archive_readable_file(
    root: str | os.PathLike[str],
    file_id: str,
    new_display_name: str | None = None,
    *,
    on_conflict: str = "cancel",
    new_readable_name: str | None = None,
    when: str | None = None,
) -> dict[str, Any]:
    """Keep the old readable file (archived_*) and generate a new one."""

    root_path = Path(root)
    manifest = load_manifest(root_path, sync=True, when=when)
    if manifest is None:
        raise ManifestError("翻译清单不存在。")
    entry = _entry_or_raise(manifest, file_id)
    text = normalize_display_text(new_display_name) if new_display_name is not None else str(entry.get("display_name") or "")
    if not text:
        raise ManifestError("显示名不能为空。")
    if text == entry.get("filename_name_candidate") and validate_filename_name_candidate(text):
        source = "filename_hint"
        confirmed = True
    elif text == entry.get("display_name"):
        source = str(entry.get("display_name_source") or "fallback_english")
        confirmed = bool(entry.get("filename_name_confirmed"))
    else:
        source = "user_override"
        confirmed = False
    return _apply_display_update(
        root_path,
        file_id,
        text,
        source=source,
        confirmed=confirmed,
        archive_old=True,
        rename_readable=True,
        on_conflict=on_conflict,
        new_readable_name=new_readable_name,
        when=when,
    )


def mark_archived_readable_deleted(
    root: str | os.PathLike[str],
    file_id: str,
    *,
    when: str | None = None,
    method: str = "manual",
) -> dict[str, Any]:
    """Manually mark the most recent archived old file as deleted."""

    root_path = Path(root)
    stamp = when or now_iso()
    manifest = load_manifest(root_path, sync=False, when=stamp)
    if manifest is None:
        raise ManifestError("翻译清单不存在。")
    entry = _entry_or_raise(manifest, file_id)
    if not entry.get("archived_readable_file"):
        raise ManifestError("该条目没有归档的旧可读文件。")
    if entry.get("archived_readable_file_status") == "deleted":
        return entry
    entry["archived_readable_file_status"] = "deleted"
    entry["archived_readable_file_deleted_at"] = stamp
    entry["archived_readable_file_deletion_method"] = method
    entry["archived_readable_file_deleted_sha256"] = entry.get(
        "archived_readable_file_sha256"
    )
    entry["updated_at"] = stamp
    manifest["updated_at"] = stamp
    validate_manifest(manifest)
    write_manifest_atomic(root_path, manifest)
    return entry


def delete_readable_entry(
    root: str | os.PathLike[str],
    file_id: str,
    *,
    when: str | None = None,
) -> dict[str, Any]:
    """Delete only the readable JSON and keep a manifest deletion record."""

    root_path = Path(root)
    manifest = load_manifest(root_path, sync=True, when=when)
    if manifest is None:
        raise ManifestError("翻译清单不存在。")
    entry = next((item for item in manifest["entries"] if item.get("file_id") == file_id), None)
    if entry is None:
        raise ManifestError(f"未找到翻译条目：{file_id}")
    if entry.get("status") == "deleted":
        return entry
    stamp = when or now_iso()
    path = readable_path(root_path, entry)
    old_size = int(entry.get("file_size") or 0)
    old_sha = entry.get("sha256")
    if path is not None and path.is_file():
        try:
            data = path.read_bytes()
            old_size = len(data)
            old_sha = _sha256_bytes(data)
        except OSError as exc:
            raise ManifestError(f"无法读取待删除的翻译文件：{exc}") from exc
        try:
            path.unlink()
        except OSError as exc:
            raise ManifestError(f"无法删除翻译文件：{exc}") from exc
    entry["status"] = "deleted"
    entry["deleted_at"] = stamp
    entry["updated_at"] = stamp
    entry["file_size"] = old_size
    entry["sha256"] = old_sha
    entry["readable_file_size"] = old_size
    entry["readable_file_sha256"] = old_sha
    entry["json_valid"] = False
    manifest["updated_at"] = stamp
    validate_manifest(manifest)
    write_manifest_atomic(root_path, manifest)
    return entry


def set_entry_modid(
    root: str | os.PathLike[str],
    file_id: str,
    new_modid: str,
    *,
    when: str | None = None,
) -> dict[str, Any]:
    """Apply a manual modId correction and sync manifest/internal adaptation source."""

    root_path = Path(root)
    modid = str(new_modid or "").strip()
    if not valid_modid(modid):
        raise ManifestError("模组 ID 格式不合法，应为小写字母、数字和下划线，以字母开头。")
    manifest = load_manifest(root_path, sync=True, when=when)
    if manifest is None:
        raise ManifestError("翻译清单不存在。")
    entry = next((item for item in manifest["entries"] if item.get("file_id") == file_id), None)
    if entry is None:
        raise ManifestError(f"未找到翻译条目：{file_id}")
    if entry.get("status") == "deleted":
        raise ManifestError("已删除的翻译条目不能修改模组 ID。")
    if not is_valid_language(entry.get("language")):
        raise ManifestError("语言代码无效，无法修正模组 ID。")
    stamp = when or now_iso()
    readable = readable_path(root_path, entry)
    if readable is None or not readable.is_file():
        raise ManifestError("可读翻译文件不存在，无法修正模组 ID。")
    old_internal = internal_path(root_path, entry)
    new_internal_rel = f"translated/{modid}/{entry['language']}.json"
    new_internal = root_path / new_internal_rel
    try:
        _write_bytes_atomic(new_internal, readable.read_bytes())
    except OSError as exc:
        raise ManifestError(f"无法同步阶段 2 内部文件：{exc}") from exc
    entry["mod_id"] = modid
    entry["modid_source"] = "user_override"
    entry["internal_file"] = new_internal_rel
    entry["updated_at"] = stamp
    # A manual correction resolves an unconfirmed/modid conflict entry.
    if entry.get("status") == "mod_id_unconfirmed" and entry.get("json_valid"):
        entry["status"] = "completed"
        entry["error_message"] = None
    manifest["updated_at"] = stamp
    validate_manifest(manifest)
    write_manifest_atomic(root_path, manifest)
    return entry


def entry_details(root: str | os.PathLike[str], entry: Mapping[str, Any]) -> dict[str, Any]:
    """Return the full info payload used by the GUI information dialog."""

    root_path = Path(root)
    readable = readable_path(root_path, entry)
    internal = internal_path(root_path, entry)
    archived = _resolve_entry_path(root_path, entry.get("archived_readable_file"))
    candidate = entry.get("filename_name_candidate")
    source = str(entry.get("display_name_source") or "")
    confirmed = bool(entry.get("filename_name_confirmed"))
    display = entry.get("display_name")
    needs_confirmation = bool(
        source == "filename_hint"
        and candidate
        and (not confirmed or display != candidate)
    )
    candidate_changed = bool(
        source == "filename_hint"
        and candidate
        and not confirmed
        and display != candidate
    )
    if candidate_changed:
        filename_warning = "文件名候选已变化，当前显示的是旧候选，请重新确认。"
    elif needs_confirmation:
        filename_warning = "文件名候选尚未由用户确认"
    else:
        filename_warning = ""
    target_name = None
    if valid_modid(entry.get("mod_id")) and is_valid_language(entry.get("language")) and display:
        target_name = build_readable_filename(
            str(display), str(entry["mod_id"]), str(entry["language"])
        )
    candidate_target_name = None
    if (
        valid_modid(entry.get("mod_id"))
        and is_valid_language(entry.get("language"))
        and isinstance(candidate, str)
        and validate_filename_name_candidate(candidate)
    ):
        candidate_target_name = build_readable_filename(
            candidate, str(entry["mod_id"]), str(entry["language"])
        )
    details = dict(entry)
    details.update(
        {
            "readable_path": readable.as_posix() if readable else None,
            "internal_path": internal.as_posix() if internal else None,
            "readable_exists": bool(readable and readable.is_file()),
            "internal_exists": bool(internal and internal.is_file()),
            "status_label": STATUS_LABELS.get(str(entry.get("status")), str(entry.get("status"))),
            "display_name_source_label": str(entry.get("display_name_source")),
            "display_name_source_raw": entry.get("display_name_source_raw"),
            "filename_needs_confirmation": "是" if needs_confirmation else "否",
            "filename_name_needs_confirmation": needs_confirmation,
            "filename_warning": filename_warning,
            "filename_candidate_changed": candidate_changed,
            "readable_target_name": target_name,
            "readable_target_differs": bool(
                target_name
                and str(entry.get("readable_file") or "")
                and target_name.casefold() != str(entry.get("readable_file") or "").casefold()
            ),
            "filename_candidate_target_name": candidate_target_name,
            "filename_target_differs": bool(
                candidate_target_name
                and str(entry.get("readable_file") or "")
                and candidate_target_name.casefold()
                != str(entry.get("readable_file") or "").casefold()
            ),
            "archived_path": archived.as_posix() if archived else None,
            "archived_exists": bool(archived and archived.is_file()),
            "archived_status_label": {
                "completed": "仍存在",
                "deleted": "已删除",
            }.get(str(entry.get("archived_readable_file_status")), "—"),
            "filename_confirmed_label": "是" if confirmed else "否",
            "modid_source_label": entry.get("modid_source") or "—",
            "translation_source": entry.get("source_mod") or entry.get("source_mod_path"),
        }
    )
    for field in ("source_mod_path", "scan_report_path", "translation_results_path"):
        value = details.get(field)
        details[f"{field}_available"] = bool(value) and Path(str(value)).exists()
    return details
