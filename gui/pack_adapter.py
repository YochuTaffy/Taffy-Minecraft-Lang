"""Selection-driven temporary adapter for the existing resource-pack builder.

The GUI never builds a ZIP itself.  It copies only checked readable JSON files
into ``<temp>/translated/<modid>/<language>.json`` and invokes the existing
``main.py pack`` service (which reuses ``src/resource_pack_builder.py``).
This module also builds the player-facing selection/verification report and
checks that the original readable files were not touched.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from src.modid_resolver import valid_modid
from src.validator import extract_color_codes, extract_placeholders

from .display_names import is_valid_language, sanitize_filename_part
from .translation_manifest import (
    MANIFEST_FILENAME,
    STATUS_LABELS,
    entry_packability,
    internal_path,
    readable_path,
)


DEFAULT_PACK_NAME = "mc-lang-pack"
CONFLICT_MESSAGE = "多个翻译文件对应同一个模组 ID，最终语言文件路径冲突。"
CONFLICT_POLICIES = ("block", "keep_first", "keep_last")


class PackSelectionError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "PACK_SELECTION_INVALID",
        details: Any = None,
    ) -> None:
        self.code = code
        self.details = details
        super().__init__(message)


def pack_identity(pack_name: str | None) -> dict[str, str]:
    """Return display description and safe ZIP filename; empty falls back."""

    raw = str(pack_name or "").strip()
    if not raw:
        raw = DEFAULT_PACK_NAME
    stem = sanitize_filename_part(raw)
    if not stem:
        stem = DEFAULT_PACK_NAME
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if stem.split(".")[0].upper() in reserved:
        stem = "_" + stem
    # Keep filenames short enough for Windows path limits while retaining the
    # full original text in pack.mcmeta description.
    if len(stem) > 100:
        stem = stem[:100].rstrip(" .")
    return {
        "display_name": raw,
        "zip_filename": f"{stem}.zip",
        "pack_description": raw,
        "zip_stem": stem,
    }


def detect_modid_conflicts(
    entries: Sequence[Mapping[str, Any]], selected_ids: Iterable[str]
) -> list[dict[str, Any]]:
    selected = set(str(item) for item in selected_ids)
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for entry in entries:
        if str(entry.get("file_id")) not in selected:
            continue
        modid = str(entry.get("mod_id") or "")
        language = str(entry.get("language") or "")
        groups.setdefault((modid, language), []).append(entry)
    conflicts: list[dict[str, Any]] = []
    for (modid, language), items in sorted(groups.items()):
        if len(items) > 1:
            conflicts.append(
                {
                    "mod_id": modid,
                    "language": language,
                    "file_ids": [str(item.get("file_id")) for item in items],
                    "readable_files": [
                        str(item.get("readable_file")) for item in items
                    ],
                    "target": f"translated/{modid}/{language}.json",
                }
            )
    return conflicts


def apply_conflict_policy(
    entries: Sequence[Mapping[str, Any]],
    selected_ids: Iterable[str],
    policy: str = "block",
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    """Return selected ids after policy, conflicts and dropped ids.

    ``block`` returns the original ids and the conflict list; callers must
    refuse to pack.  ``keep_first``/``keep_last`` deterministically keep one
    entry per (modid, language) and report the dropped ids.
    """

    selected = [str(item) for item in selected_ids]
    conflicts = detect_modid_conflicts(entries, selected)
    if not conflicts or policy == "block":
        return selected, conflicts, []
    if policy not in CONFLICT_POLICIES:
        raise PackSelectionError("未知的重复模组 ID 处理方式。")
    by_id = {str(item.get("file_id")): item for item in entries}
    drop: set[str] = set()
    for conflict in conflicts:
        ids = [fid for fid in conflict["file_ids"] if fid in selected]
        if policy == "keep_first":
            keep = ids[0]
        else:
            keep = ids[-1]
        drop.update(fid for fid in ids if fid != keep)
    kept = [fid for fid in selected if fid not in drop]
    return kept, conflicts, [fid for fid in selected if fid in drop]


@dataclass
class AdapterContext:
    root: Path
    selected_ids: list[str]
    selected_entries: list[dict[str, Any]]
    unselected_entries: list[dict[str, Any]]
    disabled_entries: list[dict[str, Any]]
    mappings: list[dict[str, Any]]
    adapter_dir: Path
    _tempdir: tempfile.TemporaryDirectory[str] | None = None
    languages: list[str] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    dropped_ids: list[str] = field(default_factory=list)
    _cleaned: bool = False

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        if self._tempdir is not None:
            try:
                self._tempdir.cleanup()
            except OSError:
                pass
        else:
            shutil.rmtree(self.adapter_dir, ignore_errors=True)

    def __enter__(self) -> "AdapterContext":
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


def _read_language(path: Path) -> tuple[bool, dict[str, Any] | None, bytes | None]:
    try:
        data = path.read_bytes()
    except OSError:
        return False, None, None
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False, None, data
    if not isinstance(payload, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in payload.items()
    ):
        return False, None, data
    return True, payload, data


def build_selection_adapter(
    root: str | os.PathLike[str],
    entries: Sequence[Mapping[str, Any]],
    selected_ids: Iterable[str],
    *,
    conflict_policy: str = "block",
    temp_parent: str | os.PathLike[str] | None = None,
) -> AdapterContext:
    """Create ``translated/<modid>/<language>.json`` copies for checked entries."""

    root_path = Path(root)
    requested = [str(item) for item in selected_ids]
    if not requested:
        raise PackSelectionError("请先勾选至少一个翻译文件。", code="PACK_NO_SELECTION")
    by_id = {str(item.get("file_id")): dict(item) for item in entries}
    selected_entries: list[dict[str, Any]] = []
    disabled_entries: list[dict[str, Any]] = []
    for entry in entries:
        ok, reason = entry_packability(root_path, entry)
        if not ok:
            disabled_entries.append(
                {
                    "file_id": entry.get("file_id"),
                    "display_name": entry.get("display_name"),
                    "mod_id": entry.get("mod_id"),
                    "language": entry.get("language"),
                    "status": entry.get("status"),
                    "reason": reason,
                }
            )
    for fid in requested:
        if fid not in by_id:
            raise PackSelectionError(f"选择的翻译条目不存在：{fid}")
        entry = by_id[fid]
        ok, reason = entry_packability(root_path, entry)
        if not ok:
            raise PackSelectionError(reason or "条目不可打包", code="PACK_ENTRY_INVALID")
        selected_entries.append(entry)

    kept_ids, conflicts, dropped_ids = apply_conflict_policy(
        entries, requested, conflict_policy
    )
    if conflicts and conflict_policy == "block":
        raise PackSelectionError(
            CONFLICT_MESSAGE,
            code="PACK_MODID_CONFLICT",
            details={"conflicts": conflicts},
        )
    kept_set = set(kept_ids)
    selected_entries = [entry for entry in selected_entries if str(entry.get("file_id")) in kept_set]
    for conflict in conflicts:
        for fid in conflict["file_ids"]:
            if fid in set(dropped_ids):
                entry = by_id.get(fid) or {}
                disabled_entries.append(
                    {
                        "file_id": fid,
                        "display_name": entry.get("display_name"),
                        "mod_id": entry.get("mod_id"),
                        "language": entry.get("language"),
                        "status": entry.get("status"),
                        "reason": "重复模组 ID 冲突，已按策略只保留一个条目",
                    }
                )

    parent = Path(temp_parent) if temp_parent is not None else None
    if parent is not None:
        parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.TemporaryDirectory(
        prefix="mc-lang-packer-pack-",
        dir=str(parent) if parent is not None else None,
    )
    adapter_dir = Path(temp.name)
    mappings: list[dict[str, Any]] = []
    try:
        for entry in selected_entries:
            modid = str(entry["mod_id"])
            language = str(entry["language"])
            readable = readable_path(root_path, entry)
            if readable is None or not readable.is_file():
                raise PackSelectionError("可读翻译文件缺失，无法打包。", code="PACK_ENTRY_INVALID")
            valid, payload, data = _read_language(readable)
            if not valid or payload is None or data is None:
                raise PackSelectionError(
                    f"可读翻译文件 JSON 损坏：{entry.get('readable_file')}",
                    code="PACK_JSON_INVALID",
                )
            if len(payload) != int(entry.get("key_count") or 0):
                raise PackSelectionError(
                    "翻译文件内容与清单记录不一致，请刷新翻译列表后重试。",
                    code="PACK_KEY_COUNT_MISMATCH",
                )
            adapted_rel = f"translated/{modid}/{language}.json"
            adapted_path = adapter_dir / adapted_rel
            adapted_path.parent.mkdir(parents=True, exist_ok=True)
            adapted_path.write_bytes(data)
            snapshot = {
                "exists": True,
                "size": len(data),
                "sha256": _sha256_bytes(data),
                "mtime_ns": readable.stat().st_mtime_ns,
            }
            mappings.append(
                {
                    "file_id": entry.get("file_id"),
                    "readable_file": entry.get("readable_file"),
                    "source_readable_file": readable.resolve().as_posix(),
                    "source_display_name": entry.get("display_name"),
                    "mod_id": modid,
                    "language": language,
                    "key_count": len(payload),
                    "adapted_file": adapted_rel,
                    "pack_path": f"assets/{modid}/lang/{language}.json",
                    "status": "pending",
                    "source_sha256": snapshot["sha256"],
                    "source_size": snapshot["size"],
                    "source_mtime_ns": snapshot["mtime_ns"],
                    "source_snapshot": snapshot,
                    "core_modid": modid,
                }
            )
        targeted = {
            str(item.get("file_id"))
            for item in mappings
        }
        unselected_entries = [
            {
                "file_id": entry.get("file_id"),
                "display_name": entry.get("display_name"),
                "mod_id": entry.get("mod_id"),
                "language": entry.get("language"),
                "status": entry.get("status"),
                "reason": (
                    "未勾选"
                    if str(entry.get("file_id")) not in set(dropped_ids)
                    else "重复模组 ID 冲突，已按策略排除"
                ),
            }
            for entry in entries
            if str(entry.get("file_id")) not in targeted
            and str(entry.get("file_id")) not in set(dropped_ids)
        ]
        context = AdapterContext(
            root=root_path,
            selected_ids=[str(item.get("file_id")) for item in mappings],
            selected_entries=selected_entries,
            unselected_entries=unselected_entries,
            disabled_entries=disabled_entries,
            mappings=mappings,
            adapter_dir=adapter_dir,
            _tempdir=temp,
            languages=sorted({str(item.get("language")) for item in mappings}),
            conflicts=conflicts,
            dropped_ids=dropped_ids,
        )
        return context
    except BaseException:
        try:
            temp.cleanup()
        except OSError:
            pass
        raise


def _results_source_context(root: Path) -> dict[str, Any]:
    """Load optional translation_results for source key/placeholder checks."""

    path = root / "translation_results.json"
    if not path.is_file():
        return {"available": False, "path": path, "keys": {}, "source_texts": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"available": False, "path": path, "keys": {}, "source_texts": {}}
    keys_by_group: dict[tuple[str, str], set[str]] = {}
    source_texts: dict[tuple[str, str, str], str] = {}
    if isinstance(payload, dict):
        for item in payload.get("results") or []:
            if not isinstance(item, Mapping):
                continue
            modid = item.get("modid")
            language = item.get("target_language") or payload.get("target_language")
            key = item.get("key")
            if not isinstance(modid, str) or not isinstance(language, str) or not isinstance(key, str):
                continue
            language = language.strip().lower()
            keys_by_group.setdefault((modid, language), set()).add(key)
            source_text = item.get("source_text")
            if isinstance(source_text, str):
                source_texts[(modid, language, key)] = source_text
    return {
        "available": True,
        "path": path,
        "keys": keys_by_group,
        "source_texts": source_texts,
    }


def verify_original_files_preserved(context: AdapterContext) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for mapping in context.mappings:
        path = Path(mapping["source_readable_file"])
        snapshot = mapping["source_snapshot"]
        exists = path.is_file()
        sha = _sha256_file(path) if exists else None
        size = path.stat().st_size if exists else None
        mtime_ns = path.stat().st_mtime_ns if exists else None
        results.append(
            {
                "file_id": mapping["file_id"],
                "path": mapping["source_readable_file"],
                "exists": exists,
                "size_unchanged": size == snapshot["size"],
                "sha256_unchanged": sha == snapshot["sha256"],
                "mtime_unchanged": mtime_ns == snapshot["mtime_ns"],
                "sha256": sha,
                "size": size,
            }
        )
    return results


def _verify_zip(
    zip_path: Path,
    *,
    mappings: Sequence[Mapping[str, Any]],
    core_report: Mapping[str, Any],
    pack_description: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "zip_path": zip_path.as_posix(),
        "exists": zip_path.is_file(),
        "valid": False,
        "entries": [],
        "expected_entries": [],
        "unexpected_entries": [],
        "missing_entries": [],
        "pack_mcmeta": None,
        "readable_filenames_present": [],
        "all_selected_present": False,
    }
    if not zip_path.is_file():
        return result
    expected = sorted({"pack.mcmeta", *(str(item["pack_path"]) for item in mappings)})
    result["expected_entries"] = expected
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            names = archive.namelist()
            result["entries"] = list(names)
            result["missing_entries"] = sorted(set(expected) - set(names))
            result["unexpected_entries"] = sorted(set(names) - set(expected))
            result["readable_filenames_present"] = sorted(
                name
                for name in names
                if any(
                    str(item.get("readable_file") or "") in name
                    and str(item.get("readable_file") or "")
                    for item in mappings
                )
            )
            try:
                meta = json.loads(archive.read("pack.mcmeta").decode("utf-8-sig"))
            except (KeyError, UnicodeDecodeError, json.JSONDecodeError):
                meta = None
            result["pack_mcmeta"] = meta
            pack_obj = meta.get("pack") if isinstance(meta, dict) else None
            description_ok = (
                isinstance(pack_obj, dict)
                and pack_obj.get("description") == pack_description
            )
            format_ok = (
                isinstance(pack_obj, dict)
                and pack_obj.get("pack_format") == core_report.get("pack_format")
            )
            result["description_matches_pack_name"] = description_ok
            result["pack_format_matches_core_report"] = format_ok
            result["all_selected_present"] = not result["missing_entries"]
            result["valid"] = (
                not result["missing_entries"]
                and not result["unexpected_entries"]
                and not result["readable_filenames_present"]
                and description_ok
                and format_ok
            )
    except (OSError, zipfile.BadZipFile) as exc:
        result["error"] = str(exc)
    return result


def _selection_checks(
    root: Path,
    mappings: Sequence[Mapping[str, Any]],
    *,
    enabled: bool = True,
) -> dict[str, Any]:
    results_context = _results_source_context(root)
    json_validation: list[dict[str, Any]] = []
    placeholder_mismatches: list[dict[str, Any]] = []
    missing_by_entry: list[dict[str, Any]] = []
    extra_by_entry: list[dict[str, Any]] = []
    compared_placeholders = 0
    uncompared_placeholders = 0
    for mapping in mappings:
        readable = Path(mapping["source_readable_file"])
        valid, payload, _data = _read_language(readable)
        entry_result = {
            "file_id": mapping["file_id"],
            "readable_file": mapping["readable_file"],
            "json_valid": bool(valid),
            "key_count": len(payload) if payload is not None else 0,
        }
        json_validation.append(entry_result)
        if not valid or payload is None:
            continue
        modid = str(mapping["mod_id"])
        language = str(mapping["language"])
        results_keys = results_context["keys"].get((modid, language))
        if results_keys is not None:
            missing = sorted(results_keys - set(payload))
            extra = sorted(set(payload) - results_keys)
            if missing:
                missing_by_entry.append(
                    {"file_id": mapping["file_id"], "keys": missing}
                )
            if extra:
                extra_by_entry.append({"file_id": mapping["file_id"], "keys": extra})
        if results_context["available"]:
            for key, translated in payload.items():
                source_text = results_context["source_texts"].get(
                    (modid, language, key)
                )
                if source_text is None:
                    uncompared_placeholders += 1
                    continue
                compared_placeholders += 1
                if enabled:
                    source_placeholders = extract_placeholders(source_text)
                    translated_placeholders = extract_placeholders(translated)
                    source_colors = extract_color_codes(source_text)
                    translated_colors = extract_color_codes(translated)
                    if (
                        source_placeholders != translated_placeholders
                        or source_colors != translated_colors
                    ):
                        placeholder_mismatches.append(
                            {
                                "file_id": mapping["file_id"],
                                "mod_id": modid,
                                "language": language,
                                "key": key,
                                "source_placeholders": source_placeholders,
                                "translated_placeholders": translated_placeholders,
                                "source_color_codes": source_colors,
                                "translated_color_codes": translated_colors,
                            }
                        )
        else:
            uncompared_placeholders += len(payload)
    return {
        "json_validation": json_validation,
        "all_json_valid": all(item["json_valid"] for item in json_validation),
        "source_key_check_available": results_context["available"],
        "placeholder_check_available": bool(
            results_context["available"] and compared_placeholders
        ),
        "placeholder_check_enabled": bool(enabled),
        "compared_placeholder_keys": compared_placeholders,
        "uncompared_placeholder_keys": uncompared_placeholders,
        "placeholder_mismatches": placeholder_mismatches,
        "placeholder_consistency": len(placeholder_mismatches) == 0,
        "missing_keys": missing_by_entry,
        "extra_keys": extra_by_entry,
        "missing_key_count": sum(len(item["keys"]) for item in missing_by_entry),
        "extra_key_count": sum(len(item["keys"]) for item in extra_by_entry),
    }


def build_pack_report(
    context: AdapterContext,
    core_report: Mapping[str, Any],
    *,
    pack_identity_info: Mapping[str, str],
    enabled_checks: bool = True,
    extra: Mapping[str, Any] | None = None,
    zip_path: str | os.PathLike[str] | None = None,
    resource_pack_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Augment the existing builder report with selection/adaptation fields."""

    root = context.root
    report: dict[str, Any] = dict(core_report)
    if zip_path is None:
        raw_zip = core_report.get("zip_path")
        zip_path = Path(str(raw_zip)) if raw_zip else (
            Path(str(core_report.get("resource_pack_dir") or "")).parent
            / pack_identity_info["zip_filename"]
        )
    else:
        zip_path = Path(zip_path)
    if resource_pack_dir is not None and not report.get("resource_pack_dir"):
        report["resource_pack_dir"] = Path(resource_pack_dir).as_posix()
    mappings = copy.deepcopy(context.mappings)
    core_mods = {
        str(item.get("modid")): item
        for item in core_report.get("mods", [])
        if isinstance(item, Mapping)
    }
    for mapping in mappings:
        mod = core_mods.get(str(mapping["mod_id"]))
        packed = bool(
            mod
            and mod.get("status") == "packed"
            and mapping["pack_path"] in (mod.get("json_files") or [])
        )
        mapping["status"] = "packed" if packed else "failed"
        mapping["adapted_abs"] = (context.adapter_dir / mapping["adapted_file"]).as_posix()
        mapping.pop("source_snapshot", None)
    report["translation_directory"] = root.resolve().as_posix()
    report["adapter_directory"] = context.adapter_dir.as_posix()
    report["pack_name"] = pack_identity_info["display_name"]
    report["pack_description"] = pack_identity_info["pack_description"]
    report["zip_filename"] = pack_identity_info["zip_filename"]
    report["selected_entries"] = mappings
    report["unselected_entries"] = copy.deepcopy(context.unselected_entries)
    report["disabled_entries"] = copy.deepcopy(context.disabled_entries)
    report["modid_conflicts"] = copy.deepcopy(context.conflicts)
    report["dropped_conflict_file_ids"] = list(context.dropped_ids)
    report["selection"] = {
        "selected_file_ids": list(context.selected_ids),
        "selected_count": len(mappings),
        "languages": list(context.languages),
        "conflict_policy": "block" if not context.dropped_ids else "resolved",
    }
    checks = _selection_checks(root, mappings, enabled=enabled_checks)
    report["json_validation"] = checks["json_validation"]
    report["placeholder_consistency"] = {
        "enabled": enabled_checks,
        "available": checks["placeholder_check_available"],
        "consistent": checks["placeholder_consistency"],
        "compared_keys": checks["compared_placeholder_keys"],
        "uncompared_keys": checks["uncompared_placeholder_keys"],
        "mismatches": checks["placeholder_mismatches"],
    }
    report["missing_keys"] = checks["missing_keys"]
    report["extra_keys"] = checks["extra_keys"]
    report["key_checks"] = {
        "enabled": enabled_checks,
        "source_available": checks["source_key_check_available"],
        "missing_key_count": checks["missing_key_count"],
        "extra_key_count": checks["extra_key_count"],
    }
    preserved = verify_original_files_preserved(context)
    report["source_files_preserved"] = preserved
    report["all_source_files_preserved"] = all(
        item["exists"]
        and item["size_unchanged"]
        and item["sha256_unchanged"]
        and item["mtime_unchanged"]
        for item in preserved
    )
    report["zip_verification"] = _verify_zip(
        zip_path,
        mappings=mappings,
        core_report=core_report,
        pack_description=pack_identity_info["pack_description"],
    )
    if extra:
        report.update(dict(extra))
    report["generated_at"] = report.get("generated_at")
    return report


def write_pack_report(
    output_dir: str | os.PathLike[str], report: Mapping[str, Any]
) -> Path:
    target = Path(output_dir) / "pack_report.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=".pack_report.", suffix=".tmp", dir=str(target.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp_path, target)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def build_pack_failure_report(
    context: AdapterContext,
    core_report: Mapping[str, Any] | None,
    *,
    pack_identity_info: Mapping[str, str],
    error_message: str,
    cancelled: bool = False,
    zip_path: str | os.PathLike[str] | None = None,
    resource_pack_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    base: dict[str, Any] = dict(core_report or {})
    base.setdefault("target_language", (context.languages[0] if context.languages else None))
    base.setdefault("mods", [])
    base.setdefault("warnings", [])
    base.setdefault("summary", {})
    base.setdefault("pack_format", None)
    report = build_pack_report(
        context,
        base,
        pack_identity_info=pack_identity_info,
        enabled_checks=True,
        zip_path=zip_path,
        resource_pack_dir=resource_pack_dir,
    )
    report["success"] = False
    report["cancelled"] = bool(cancelled)
    report["error"] = error_message
    return report
