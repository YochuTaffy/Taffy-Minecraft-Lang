"""Offline tests for readable export, manifest persistence and legacy recovery."""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from pathlib import Path

import pytest

from gui.display_names import (
    DISPLAY_NAME_CONFIDENCE,
    build_readable_filename,
    extract_filename_hints,
    extract_display_name_from_lang,
    read_local_display_metadata,
    resolve_display_name,
    validate_filename_name_candidate,
)
from gui.translation_manifest import (
    _sha256_file,
    MANIFEST_FILENAME,
    ManifestError,
    ManifestWriteError,
    ReadableFileTargetExistsError,
    archive_readable_file,
    confirm_filename_name,
    delete_readable_entry,
    entry_details,
    entry_packability,
    export_translation_manifest,
    filter_and_sort_entries,
    infer_modid_from_lang_prefixes,
    internal_path,
    keep_old_filename_display,
    load_manifest,
    load_or_recover_manifest,
    manifest_file,
    mark_archived_readable_deleted,
    readable_path,
    recover_manifest,
    rename_readable_file,
    set_display_name,
    set_entry_modid,
    summarize_entries,
    sync_manifest_with_files,
    use_filename_candidate,
    write_manifest_atomic,
    MANIFEST_VERSION,
)
from src.jar_scanner import scan_paths
from src.modid_resolver import inspect_jar_metadata


def _jar(path: Path, modid: str, *, display: str = "Test Mod", cn_name: str | None = None, version: str = "1.4.5", fabric: bool = False, mcmod: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {}
    if fabric:
        payload = {"schemaVersion": 1, "id": modid, "name": display, "version": version}
        if cn_name:
            payload["cn_name"] = cn_name
        files["fabric.mod.json"] = json.dumps(payload, ensure_ascii=False)
    elif mcmod:
        payload = [{"modid": modid, "name": display, "version": version}]
        if cn_name:
            payload[0]["cn_name"] = cn_name
        files["mcmod.info"] = json.dumps(payload, ensure_ascii=False)
    else:
        lines = ['modLoader="javafml"', "[[mods]]", f'modId="{modid}"', f'displayName="{display}"', f'version="{version}"']
        if cn_name:
            lines.append(f'cn_name="{cn_name}"')
        files["META-INF/mods.toml"] = "\n".join(lines) + "\n"
    files[f"assets/{modid}/lang/en_us.json"] = json.dumps({"a": "A"})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return path


def _results(modid: str, jar: Path, keys: dict[str, str], *, failed_key: str | None = None, language: str = "zh_cn") -> list[dict]:
    rows = []
    for key, value in keys.items():
        rows.append(
            {
                "modid": modid,
                "source_language": "en_us",
                "target_language": language,
                "jar": jar.as_posix(),
                "source_path": f"assets/{modid}/lang/en_us.json",
                "target_path": f"assets/{modid}/lang/{language}.json",
                "format": "json",
                "key": key,
                "source_text": f"Source {key}",
                "translated_text": value,
                "status": "failed" if key == failed_key else "translated",
                "cache_hit": False,
                "validation": {"passed": key != failed_key, "errors": [], "warnings": []},
            }
        )
    return rows


def _make_translation(
    root: Path,
    tmp_path: Path,
    mods: list[dict],
    *,
    summary_failed: int = 0,
) -> dict:
    """Create JAR metadata + stage-2 output + scan report for export tests."""
    root.mkdir(parents=True, exist_ok=True)
    jars = []
    for item in mods:
        jars.append(
            _jar(
                tmp_path / "sources" / item.get("filename", f"{item['modid']}.jar"),
                item["modid"],
                display=item.get("display", "Test Mod"),
                cn_name=item.get("cn_name"),
                version=item.get("version", "1.4.5"),
                fabric=item.get("fabric", False),
                mcmod=item.get("mcmod", False),
            )
        )
    scan_report = scan_paths(jars, auto_modid=True)
    scan_dir = root / ".mc-lang-packer"
    scan_dir.mkdir(parents=True, exist_ok=True)
    scan_path = scan_dir / "scan_report.json"
    scan_path.write_text(json.dumps(scan_report, ensure_ascii=False), encoding="utf-8")
    all_results: list[dict] = []
    for item, jar in zip(mods, jars):
        modid = item["modid"]
        lang = item.get("language", "zh_cn")
        keys = item.get("keys", {f"item.{modid}.thing": f"物品{modid}"})
        draft = root / "translated" / modid / f"{lang}.json"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(json.dumps(keys, ensure_ascii=False), encoding="utf-8")
        all_results.extend(
            _results(
                modid,
                jar,
                keys,
                failed_key=item.get("failed_key"),
                language=lang,
            )
        )
    results_payload = {
        "target_language": "zh_cn",
        "summary": {
            "total_items": len(all_results),
            "translated": len(all_results) - summary_failed,
            "cached": 0,
            "skipped": 0,
            "failed": summary_failed,
        },
        "results": all_results,
    }
    results_path = root / "translation_results.json"
    results_path.write_text(json.dumps(results_payload, ensure_ascii=False), encoding="utf-8")
    if summary_failed:
        (root / "failed_translations.json").write_text(
            json.dumps(
                {
                    "items": [
                        {"modid": mod["modid"], "key": mod.get("failed_key")}
                        for mod in mods
                        if mod.get("failed_key")
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    return {"scan": scan_path, "results": results_path, "jars": jars}


def test_local_metadata_chinese_names_and_sources(tmp_path):
    jar = _jar(tmp_path / "a.jar", "mod_toml", display="Toml Mod", cn_name="汤莫德")
    meta = read_local_display_metadata(jar, "mod_toml")
    assert (meta.chinese_name, meta.english_name, meta.metadata_file, meta.version) == (
        "汤莫德",
        "Toml Mod",
        "META-INF/mods.toml",
        "1.4.5",
    )
    resolved = resolve_display_name("mod_toml", metadata=meta)
    assert resolved["display_name_source"] == "local_metadata"
    assert resolved["display_name_confidence"] == 1.0
    assert resolved["metadata_file"] == "META-INF/mods.toml"

    fabric = _jar(tmp_path / "b.jar", "mod_fabric", display="Fabric Mod", cn_name="织物模组", fabric=True)
    fb = read_local_display_metadata(fabric, "mod_fabric")
    assert fb.metadata_file == "fabric.mod.json"
    assert resolve_display_name("mod_fabric", metadata=fb)["display_name_source"] == "local_metadata"

    mcmod = _jar(tmp_path / "c.jar", "mod_mcmod", display="MC Mod", cn_name="旧版模组", mcmod=True)
    mc = read_local_display_metadata(mcmod, "mod_mcmod")
    assert mc.metadata_file == "mcmod.info"
    resolved_mc = resolve_display_name("mod_mcmod", metadata=mc)
    assert resolved_mc["display_name_source"] == "local_metadata"
    assert resolved_mc["metadata_file"] == "mcmod.info"


def test_display_name_priority_confidence_and_fallback(tmp_path):
    jar = _jar(tmp_path / "a.jar", "miners_delight", display="Miner's Delight")
    meta = read_local_display_metadata(jar, "miners_delight")
    # Local metadata only has English: local English is not a Chinese name.
    assert meta.chinese_name is None
    modrinth = {"title": "Miner's Delight", "title_zh": "矿工乐事"}
    resolved = resolve_display_name(
        "miners_delight",
        metadata=meta,
        modrinth=modrinth,
        lang={"itemGroup.miners_delight": "翻译提取名"},
    )
    assert resolved["display_name"] == "矿工乐事"
    assert resolved["display_name_source"] == "modrinth"
    assert resolved["display_name_confidence"] == 0.95

    extracted = resolve_display_name(
        "miners_delight",
        metadata=meta,
        lang={"itemGroup.miners_delight": "矿工乐事"},
    )
    assert extracted["display_name"] == "矿工乐事"
    assert extracted["display_name_source"] == "extracted_from_lang"
    assert extracted["display_name_confidence"] == 0.8

    fallback = resolve_display_name(
        "miners_delight",
        metadata=meta,
        lang={"itemGroup.miners_delight": "[ZH_CN] Miner's Delight", "item.miners_delight.x": "热可可"},
    )
    assert fallback["display_name_source"] == "fallback_english"
    assert fallback["display_name_confidence"] is None
    assert fallback["display_name"] == fallback["english_name"] == "Miner's Delight"

    override = resolve_display_name(
        "miners_delight", metadata=meta, user_override="矿工乐事"
    )
    assert override["display_name_source"] == "user_override"
    assert override["display_name_confidence"] == 1.0
    assert override["display_name"] == "矿工乐事"
    assert DISPLAY_NAME_CONFIDENCE == {
        "local_metadata": 1.0,
        "modrinth": 0.95,
        "extracted_from_lang": 0.8,
        "filename_hint": 0.55,
        "fallback_english": None,
        "user_override": 1.0,
    }


def test_extract_display_only_from_explicit_mod_name_keys():
    assert (
        extract_display_name_from_lang(
            "demo", {"itemGroup.demo": "演示模组", "itemGroup.demo.name": "另一个"}
        )
        == "演示模组"
    )
    assert (
        extract_display_name_from_lang("demo", {"mod.name.demo": "演示模组"})
        == "演示模组"
    )
    # Item/block names and generic description keys are not mod names.
    assert (
        extract_display_name_from_lang(
            "demo",
            {
                "item.demo.name": "某个物品",
                "block.demo.machine": "机器",
                "mod.name.other": "别的模组",
                "description": "描述",
            },
        )
        is None
    )
    # Non-Chinese itemGroup (e.g. mock marker) is not a Chinese display name.
    assert (
        extract_display_name_from_lang("demo", {"itemGroup.demo": "[ZH_CN] Demo"})
        is None
    )


def test_readable_filename_rules_and_collision_helper():
    assert build_readable_filename("矿工乐事", "miners_delight", "zh_cn") == "矿工乐事__zh_cn.json"
    assert build_readable_filename('\n Miner\'s  Delight\t', "miners_delight", "zh_cn") == "Miner's Delight__zh_cn.json"
    cleaned = build_readable_filename('A\\B/C:D*E?F"G<H>I|J', "demo", "zh_cn")
    assert cleaned == "ABCDEFGHIJ__zh_cn.json"
    long_name = build_readable_filename("矿" * 400, "demo", "zh_cn")
    assert len(long_name) <= 255 and long_name.endswith("__zh_cn.json")
    assert build_readable_filename("矿工乐事", "second_mod", "zh_cn", disambiguate=True) == "矿工乐事 (second_mod)__zh_cn.json"
    assert (
        build_readable_filename("矿工乐事", "miners_delight", "zh_cn", disambiguate=True, index=2)
        == "矿工乐事 (miners_delight)__zh_cn (2).json"
    )


def test_export_readable_manifest_fields_and_stage2_preserved(tmp_path):
    root = tmp_path / "翻译 目录"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "cn_name": "矿工乐事",
                "version": "1.4.5",
                "keys": {"item.miners_delight.hot_cocoa": "热可可"},
            }
        ],
    )
    internal = root / "translated" / "miners_delight" / "zh_cn.json"
    before_bytes = internal.read_bytes()
    before_mtime = internal.stat().st_mtime_ns
    manifest = export_translation_manifest(
        root,
        scan_report_path=fixture["scan"],
        translation_results_path=fixture["results"],
        when="2026-12-21T12:00:00+08:00",
    )
    assert manifest is not None
    assert manifest_file(root).is_file()
    readable = root / "矿工乐事__zh_cn.json"
    assert readable.is_file()
    assert readable.read_bytes() == before_bytes
    assert internal.read_bytes() == before_bytes
    assert internal.stat().st_mtime_ns == before_mtime
    entry = manifest["entries"][0]
    for field in (
        "file_id", "readable_file", "internal_file", "mod_id", "display_name",
        "english_name", "display_name_source", "display_name_confidence",
        "metadata_file", "version", "language", "key_count", "status",
        "json_valid", "source_mod", "source_mod_path", "scan_report_path",
        "translation_results_path", "created_at", "updated_at", "deleted_at",
        "file_size", "sha256",
    ):
        assert field in entry
    assert entry["mod_id"] == "miners_delight"
    assert entry["display_name"] == "矿工乐事"
    assert entry["english_name"] == "Miner's Delight"
    assert entry["display_name_source"] == "local_metadata"
    assert entry["display_name_confidence"] == 1.0
    assert entry["metadata_file"] == "META-INF/mods.toml"
    assert entry["version"] == "1.4.5"
    assert entry["language"] == "zh_cn"
    assert entry["key_count"] == 1
    assert entry["status"] == "completed"
    assert entry["json_valid"] is True
    assert entry["deleted_at"] is None
    assert entry["readable_file"] == "矿工乐事__zh_cn.json"
    assert entry["internal_file"] == "translated/miners_delight/zh_cn.json"
    import hashlib

    assert entry["file_size"] == len(before_bytes)
    assert entry["sha256"] == hashlib.sha256(before_bytes).hexdigest()
    assert entry["source_mod_path"].endswith("/miners_delight.jar")
    assert entry["source_mod"] == "miners_delight.jar"
    assert entry["scan_report_path"].endswith("/.mc-lang-packer/scan_report.json")
    assert entry["translation_results_path"].endswith("/translation_results.json")
    assert entry["created_at"] == "2026-12-21T12:00:00+08:00"
    assert manifest["translation_directory"] == root.resolve().as_posix()


def test_first_translation_does_not_create_empty_manifest(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    assert export_translation_manifest(root) is None
    assert not manifest_file(root).exists()
    # A failed stage with no results/drafts also leaves no empty manifest.
    (root / "translation_results.json").write_text(
        json.dumps({"summary": {"failed": 0}, "results": []}), encoding="utf-8"
    )
    assert export_translation_manifest(root, translation_failed=True) is None
    assert not manifest_file(root).exists()


def test_failed_translation_partial_results_exported_as_failed_and_unpackable(tmp_path):
    root = tmp_path / "partial"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "partial_mod",
                "display": "Partial Mod",
                "keys": {"item.partial_mod.a": "甲", "item.partial_mod.b": ""},
                "failed_key": "item.partial_mod.b",
            }
        ],
        summary_failed=1,
    )
    manifest = export_translation_manifest(
        root,
        scan_report_path=fixture["scan"],
        translation_results_path=fixture["results"],
        translation_failed=True,
    )
    entry = manifest["entries"][0]
    assert entry["status"] == "failed"
    assert entry["json_valid"] is True  # readable partial JSON still exists
    assert (root / entry["readable_file"]).is_file()
    ok, reason = entry_packability(root, entry)
    assert ok is False and "翻译失败" in reason
    assert entry["deleted_at"] is None


def test_retranslation_completes_failed_entry_and_clears_deleted_at(tmp_path):
    root = tmp_path / "retranslate"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "retry_mod",
                "display": "Retry Mod",
                "keys": {"item.retry_mod.a": "甲"},
                "failed_key": "item.retry_mod.a",
            }
        ],
        summary_failed=1,
    )
    failed = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"], translation_failed=True
    )
    file_id = failed["entries"][0]["file_id"]
    assert failed["entries"][0]["status"] == "failed"
    # Fix the result, clear failure metadata and retranslate successfully.
    payload = json.loads(fixture["results"].read_text(encoding="utf-8"))
    payload["summary"]["failed"] = 0
    for row in payload["results"]:
        row["status"] = "translated"
        row["validation"] = {"passed": True, "errors": [], "warnings": []}
        row["translated_text"] = "甲"
    fixture["results"].write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    (root / "failed_translations.json").unlink()
    fixed = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = fixed["entries"][0]
    assert entry["file_id"] == file_id
    assert entry["status"] == "completed"
    assert entry["deleted_at"] is None
    assert entry_packability(root, entry)[0] is True


def test_atomic_manifest_write_survives_replace_failure(tmp_path, monkeypatch):
    root = tmp_path / "atomic"
    root.mkdir()
    manifest = {
        "manifest_version": 1,
        "generated_at": "2026-12-21T12:00:00+08:00",
        "translation_directory": root.as_posix(),
        "entries": [],
    }
    write_manifest_atomic(root, manifest)
    original = manifest_file(root).read_bytes()
    real_replace = os.replace

    def broken_replace(src, dst):
        raise OSError("simulated interruption")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        write_manifest_atomic(
            root,
            {**manifest, "entries": [], "generated_at": "2026-12-21T13:00:00+08:00"},
        )
    monkeypatch.setattr(os, "replace", real_replace)
    assert manifest_file(root).read_bytes() == original  # old manifest intact
    # No half-written temp file is left behind.
    leftovers = [p.name for p in root.iterdir() if p.name != MANIFEST_FILENAME]
    assert leftovers == []


def test_manifest_validation_statuses_and_confidence(tmp_path):
    root = tmp_path / "invalid"
    root.mkdir()
    bad = {
        "manifest_version": 1,
        "generated_at": "2026-12-21T12:00:00+08:00",
        "translation_directory": root.as_posix(),
        "entries": [
            {
                "file_id": "x",
                "status": "pending",
                "display_name_source": "fallback_english",
            }
        ],
    }
    with pytest.raises(ManifestError):
        validate_manifest = manifest_file  # noqa: F841 - imported below
        from gui.translation_manifest import validate_manifest as validator

        validator(bad)
    for status in ("completed", "failed", "deleted", "mod_id_unconfirmed"):
        entry = {
            "file_id": f"id-{status}",
            "readable_file": "x.json",
            "internal_file": "translated/x/zh_cn.json",
            "mod_id": "x_mod",
            "display_name": "X",
            "english_name": "X",
            "display_name_source": "fallback_english",
            "display_name_confidence": None,
            "metadata_file": None,
            "version": None,
            "language": "zh_cn",
            "key_count": 0,
            "status": status,
            "json_valid": False,
            "source_mod": None,
            "source_mod_path": None,
            "scan_report_path": None,
            "translation_results_path": None,
            "created_at": "2026-12-21T12:00:00+08:00",
            "updated_at": "2026-12-21T12:00:00+08:00",
            "deleted_at": "2026-12-21T12:00:00+08:00" if status == "deleted" else None,
            "file_size": 0,
            "sha256": None,
        }
        write_manifest_atomic(root, {**bad, "entries": [entry]})
    raw = json.loads(manifest_file(root).read_text(encoding="utf-8"))
    assert raw["entries"][0]["status"] == "mod_id_unconfirmed"
    assert raw["entries"][0]["deleted_at"] is None


def test_delete_readable_updates_manifest_and_keeps_original_jar(tmp_path):
    root = tmp_path / "delete"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "delete_mod",
                "display": "Delete Mod",
                "cn_name": "删除模组",
                "keys": {"item.delete_mod.a": "甲"},
            }
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = manifest["entries"][0]
    jar = fixture["jars"][0]
    jar_bytes = jar.read_bytes()
    internal = root / "translated" / "delete_mod" / "zh_cn.json"
    internal_bytes = internal.read_bytes()
    readable = root / entry["readable_file"]
    old_size, old_sha = readable.stat().st_size, entry["sha256"]
    deleted = delete_readable_entry(root, entry["file_id"], when="2026-12-21T12:10:00+08:00")
    assert deleted["status"] == "deleted"
    assert deleted["deleted_at"] == "2026-12-21T12:10:00+08:00"
    assert deleted["file_size"] == old_size
    assert deleted["sha256"] == old_sha
    assert not readable.exists()
    assert internal.read_bytes() == internal_bytes
    assert jar.read_bytes() == jar_bytes
    loaded = load_manifest(root)
    assert loaded["entries"][0]["status"] == "deleted"
    assert loaded["entries"][0]["deleted_at"] == "2026-12-21T12:10:00+08:00"
    assert entry_packability(root, loaded["entries"][0])[0] is False
    # Re-translate exports again, revives the same entry record.
    retranslated = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    revived = retranslated["entries"][0]
    assert revived["file_id"] == entry["file_id"]
    assert revived["status"] == "completed"
    assert revived["deleted_at"] is None
    assert (root / revived["readable_file"]).is_file()


def test_manifest_move_copy_and_deleted_source_jar_stays_packable(tmp_path):
    root = tmp_path / "original-dir"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "move_mod",
                "display": "Move Mod",
                "cn_name": "迁移模组",
                "keys": {"item.move_mod.a": "甲"},
            }
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = manifest["entries"][0]
    original_trace = {
        "translation_directory": manifest["translation_directory"],
        "source_mod_path": entry["source_mod_path"],
        "scan_report_path": entry["scan_report_path"],
        "translation_results_path": entry["translation_results_path"],
    }
    moved = tmp_path / "moved-dir"
    shutil.copytree(root, moved)
    shutil.rmtree(root)
    fixture["jars"][0].unlink()
    loaded = load_manifest(moved)
    assert loaded is not None
    moved_entry = loaded["entries"][0]
    assert loaded["translation_directory"] == original_trace["translation_directory"]
    for key, value in original_trace.items():
        if key != "translation_directory":
            assert moved_entry[key] == value
    assert (moved / moved_entry["readable_file"]).is_file()
    assert entry_packability(moved, moved_entry)[0] is True


def test_display_override_renames_readable_and_preserves_modid(tmp_path):
    root = tmp_path / "override"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "cn_name": "矿工乐事",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = manifest["entries"][0]
    old_path = root / entry["readable_file"]
    new = set_display_name(root, entry["file_id"], "新显示名", when="2026-12-21T12:20:00+08:00")
    assert new["display_name_source"] == "user_override"
    assert new["display_name_confidence"] == 1.0
    assert new["display_name"] == "新显示名"
    assert new["mod_id"] == "miners_delight"
    assert new["internal_file"] == "translated/miners_delight/zh_cn.json"
    assert new["readable_file"] == "新显示名__zh_cn.json"
    assert not old_path.exists()
    assert (root / new["readable_file"]).is_file()
    loaded = load_manifest(root)
    assert loaded["entries"][0]["display_name_source"] == "user_override"
    # A later re-translation preserves the manual override.
    again = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    assert again["entries"][0]["display_name"] == "新显示名"
    assert again["entries"][0]["display_name_source"] == "user_override"
    assert again["entries"][0]["readable_file"] == "新显示名__zh_cn.json"


def test_manual_modid_override_syncs_manifest_internal_and_adaptation_target(tmp_path):
    root = tmp_path / "modid-override"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "wrong_mod",
                "display": "Wrong Mod",
                "cn_name": "修正模组",
                "keys": {"item.wrong_mod.a": "甲"},
            }
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = manifest["entries"][0]
    updated = set_entry_modid(root, entry["file_id"], "correct_mod", when="2026-12-21T12:30:00+08:00")
    assert updated["mod_id"] == "correct_mod"
    assert updated["internal_file"] == "translated/correct_mod/zh_cn.json"
    assert (root / "translated" / "correct_mod" / "zh_cn.json").is_file()
    assert (root / updated["readable_file"]).is_file()
    loaded = load_manifest(root)
    assert loaded["entries"][0]["mod_id"] == "correct_mod"


def test_internal_file_deletion_updates_manifest_and_readable_allows_pack(tmp_path):
    root = tmp_path / "internal-delete"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "inner_mod",
                "display": "Inner Mod",
                "keys": {"item.inner_mod.a": "甲"},
            }
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = manifest["entries"][0]
    assert entry["internal_file_present"] is True
    internal = root / entry["internal_file"]
    internal.unlink()
    loaded = load_manifest(root)
    assert loaded["entries"][0]["internal_file_present"] is False
    assert loaded["entries"][0]["status"] == "completed"
    ok, reason = entry_packability(root, loaded["entries"][0])
    assert ok is True, reason


def test_file_content_change_and_json_corruption_disable_entry(tmp_path):
    root = tmp_path / "content-change"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "change_mod",
                "display": "Change Mod",
                "keys": {"item.change_mod.a": "甲"},
            }
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = manifest["entries"][0]
    readable = root / entry["readable_file"]
    readable.write_text(json.dumps({"item.change_mod.a": "修改后的值", "item.change_mod.b": "乙"}, ensure_ascii=False), encoding="utf-8")
    loaded = load_manifest(root)
    changed = loaded["entries"][0]
    assert changed["key_count"] == 2
    assert changed["file_size"] == readable.stat().st_size
    assert changed["sha256"] != entry["sha256"]
    assert changed["updated_at"] != entry["updated_at"]
    # Internal file still has old count; readable is authoritative and key
    # count matches manifest, so it is packable from the readable export.
    assert entry_packability(root, changed)[0] is True

    readable.write_text("{broken json", encoding="utf-8")
    loaded2 = load_manifest(root)
    corrupt = loaded2["entries"][0]
    assert corrupt["json_valid"] is False
    ok, reason = entry_packability(root, corrupt)
    assert ok is False and "JSON" in reason


def test_collision_names_keep_modid_and_index(tmp_path):
    root = tmp_path / "collision"
    root.mkdir()
    # An unrelated file already occupying the modid-disambiguated name forces
    # the next collision step to append a numeric suffix.
    (root / "矿工乐事 (miners_delight_legacy)__zh_cn.json").write_text(
        "{}", encoding="utf-8"
    )
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "cn_name": "矿工乐事",
                "keys": {"item.miners_delight.a": "甲"},
            },
            {
                "modid": "miners_delight_legacy",
                "display": "Miner's Delight Legacy",
                "cn_name": "矿工乐事",
                "keys": {"item.miners_delight_legacy.b": "乙"},
            },
            {
                "modid": "miners_delight_third",
                "display": "Miner's Delight Third",
                "cn_name": "矿工乐事",
                "keys": {"item.miners_delight_third.c": "丙"},
            },
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    names = {entry["mod_id"]: entry["readable_file"] for entry in manifest["entries"]}
    assert len(set(names.values())) == 3
    assert "矿工乐事__zh_cn.json" in names.values()
    assert any("(miners_delight_legacy)" in name for name in names.values())
    assert any("(2)" in name for name in names.values())
    for name in names.values():
        assert (root / name).is_file()
    assert (root / "矿工乐事 (miners_delight_legacy)__zh_cn.json").read_text(
        encoding="utf-8"
    ) == "{}"


def test_legacy_internal_directory_recovered_without_manifest(tmp_path):
    root = tmp_path / "legacy-internal"
    draft = root / "translated" / "alpha_mod" / "zh_cn.json"
    draft.parent.mkdir(parents=True)
    draft.write_text(json.dumps({"itemGroup.alpha_mod": "阿尔法模组", "item.alpha_mod.x": "甲"}, ensure_ascii=False), encoding="utf-8")
    assert not manifest_file(root).exists()
    manifest = load_or_recover_manifest(root, when="2026-12-21T12:00:00+08:00")
    assert manifest is not None
    assert manifest_file(root).is_file()
    entry = manifest["entries"][0]
    assert entry["mod_id"] == "alpha_mod"
    assert entry["status"] == "completed"
    assert entry["display_name"] == "阿尔法模组"
    assert entry["display_name_source"] == "extracted_from_lang"
    assert entry["display_name_confidence"] == 0.8
    assert entry["internal_file"] == "translated/alpha_mod/zh_cn.json"
    assert entry["readable_file"] == "阿尔法模组__zh_cn.json"
    assert (root / entry["readable_file"]).is_file()
    assert draft.is_file()  # stage-2 file retained
    assert entry_packability(root, entry)[0] is True


def test_root_only_legacy_recovers_modid_from_consistent_key_prefix(tmp_path):
    root = tmp_path / "legacy-root"
    root.mkdir()
    readable = root / "矿工乐事__zh_cn.json"
    readable.write_text(
        json.dumps(
            {
                "itemGroup.miners_delight": "矿工乐事",
                "item.miners_delight.a": "甲",
                "block.miners_delight.b": "乙",
                "tooltip.minersdelight.c": "丙",  # different namespace -> conflict
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    unconfirmed = load_or_recover_manifest(root, when="2026-12-21T12:00:00+08:00")
    assert unconfirmed["entries"][0]["mod_id"] is None
    assert unconfirmed["entries"][0]["status"] == "mod_id_unconfirmed"
    assert entry_packability(root, unconfirmed["entries"][0])[0] is False


def test_root_only_recovery_namespace_limits_and_no_filename_guess(tmp_path):
    root = tmp_path / "legacy-limits"
    root.mkdir()
    keys = {f"item.solid_mod.k{i}": "值" for i in range(8)}
    keys.update({"plain_a": "A", "plain_b": "B"})
    readable = root / "完全无关的中文名__zh_cn.json"
    readable.write_text(json.dumps(keys, ensure_ascii=False), encoding="utf-8")
    manifest = load_or_recover_manifest(root, when="2026-12-21T12:00:00+08:00")
    entry = manifest["entries"][0]
    assert entry["mod_id"] == "solid_mod"  # from key prefixes, not the filename
    assert entry["status"] == "completed"
    assert entry["internal_file"] == "translated/solid_mod/zh_cn.json"
    assert not (root / "translated").exists()
    assert entry_packability(root, entry)[0] is True

    # More than five unprefixed keys -> unconfirmed.
    root2 = tmp_path / "legacy-too-many"
    root2.mkdir()
    keys2 = {f"item.mod_y.k{i}": "值" for i in range(8)}
    keys2.update({f"plain_{i}": "值" for i in range(6)})
    (root2 / "矿工乐事__zh_cn.json").write_text(json.dumps(keys2, ensure_ascii=False), encoding="utf-8")
    manifest2 = load_or_recover_manifest(root2, when="2026-12-21T12:00:00+08:00")
    assert manifest2["entries"][0]["status"] == "mod_id_unconfirmed"
    assert manifest2["entries"][0]["mod_id"] is None
    assert entry_packability(root2, manifest2["entries"][0])[0] is False

    # Five unprefixed keys out of 20 = 25% is accepted.
    root3 = tmp_path / "legacy-ratio-ok"
    root3.mkdir()
    keys3 = {f"item.mod_z.k{i}": "值" for i in range(15)}
    keys3.update({f"plain_{i}": "值" for i in range(5)})
    (root3 / "x__zh_cn.json").write_text(json.dumps(keys3, ensure_ascii=False), encoding="utf-8")
    manifest3 = load_or_recover_manifest(root3, when="2026-12-21T12:00:00+08:00")
    assert manifest3["entries"][0]["mod_id"] == "mod_z"

    # Unprefixed ratio above 30% (even at five keys) is rejected.
    payload = infer_modid_from_lang_prefixes(
        {**{f"item.mod_q.k{i}": "值" for i in range(10)}, **{f"plain{i}": "值" for i in range(5)}}
    )
    assert payload["mod_id"] is None
    assert payload["reason"] == "too_many_unprefixed_keys"
    assert payload["unprefixed_count"] == 5
    assert payload["unprefixed_ratio"] > 0.30


def test_recovery_prefers_translation_results_and_never_uses_chinese_filename(tmp_path):
    root = tmp_path / "legacy-results"
    root.mkdir()
    # Keys alone would infer a different modid; translation_results metadata wins
    # only when it agrees with the key prefix; disagreement is unconfirmed.
    (root / "矿工乐事__zh_cn.json").write_text(
        json.dumps({"item.actual_mod.a": "甲", "item.actual_mod.b": "乙"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / "translation_results.json").write_text(
        json.dumps(
            {
                "target_language": "zh_cn",
                "results": [
                    {"modid": "actual_mod", "target_language": "zh_cn", "key": "item.actual_mod.a", "status": "translated"},
                    {"modid": "actual_mod", "target_language": "zh_cn", "key": "item.actual_mod.b", "status": "translated"},
                ],
            }
        ),
        encoding="utf-8",
    )
    manifest = load_or_recover_manifest(root, when="2026-12-21T12:00:00+08:00")
    entry = manifest["entries"][0]
    assert entry["mod_id"] == "actual_mod"
    assert entry["status"] == "completed"
    assert entry["readable_file"] == "矿工乐事__zh_cn.json"

    # A filename that looks like a modid must never be used as modid.
    root2 = tmp_path / "legacy-no-guess"
    root2.mkdir()
    (root2 / "miners_delight__zh_cn.json").write_text(
        json.dumps({"这是一个物品名": "值", "另一个没有前缀的键": "值"}, ensure_ascii=False),
        encoding="utf-8",
    )
    manifest2 = load_or_recover_manifest(root2, when="2026-12-21T12:00:00+08:00")
    assert manifest2["entries"][0]["mod_id"] is None
    assert manifest2["entries"][0]["status"] == "mod_id_unconfirmed"


def test_filter_sort_summary_and_packability_reasons(tmp_path):
    root = tmp_path / "filters"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {"modid": "alpha_mod", "display": "Alpha", "keys": {"item.alpha_mod.a": "甲"}},
            {"modid": "beta_mod", "display": "Beta", "keys": {"item.beta_mod.b": "乙"}},
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entries = manifest["entries"]
    assert summarize_entries(entries)["total"] == 2
    assert summarize_entries(entries)["completed"] == 2
    assert [e["mod_id"] for e in filter_and_sort_entries(entries, "alpha")] == ["alpha_mod"]
    assert [e["mod_id"] for e in filter_and_sort_entries(entries, "Beta")] == ["beta_mod"]
    assert [e["mod_id"] for e in filter_and_sort_entries(entries, "alpha__zh_cn")] == ["alpha_mod"]
    assert [e["mod_id"] for e in filter_and_sort_entries(entries, sort_by="mod_id", reverse=True)] == ["beta_mod", "alpha_mod"]
    assert [e["mod_id"] for e in filter_and_sort_entries(entries, sort_by="key_count")] == ["alpha_mod", "beta_mod"]
    assert [e["mod_id"] for e in filter_and_sort_entries(entries, sort_by="mtime")] == ["alpha_mod", "beta_mod"]
    assert len(filter_and_sort_entries(entries, sort_by="status")) == 2
    assert filter_and_sort_entries(entries, "no-such-entry") == []
    # Reasons for disabled entries.
    failed = dict(entries[0], status="failed", file_id="f1")
    assert entry_packability(root, failed)[0] is False
    assert "翻译失败" in entry_packability(root, failed)[1]
    deleted = dict(entries[0], status="deleted", deleted_at="2026-12-21T12:00:00+08:00", file_id="f2")
    assert "删除" in entry_packability(root, deleted)[1]
    unconfirmed = dict(entries[0], status="mod_id_unconfirmed", mod_id=None, file_id="f3")
    assert "ID" in entry_packability(root, unconfirmed)[1]
    corrupt = dict(entries[0], json_valid=False, file_id="f4")
    assert "JSON" in entry_packability(root, corrupt)[1]
    missing = dict(entries[0], readable_file="missing__zh_cn.json", file_id="f5")
    assert "缺失" in entry_packability(root, missing)[1]


def test_modrinth_explicit_chinese_title_used_with_0_95_confidence(tmp_path):
    root = tmp_path / "modrinth-name"
    jar = _jar(tmp_path / "sources" / "testmod.jar", "testmod", display="Test Mod")
    (root / "translated" / "testmod").mkdir(parents=True)
    payload = {"itemGroup.testmod": "Test Mod", "item.testmod.a": "物品"}
    (root / "translated" / "testmod" / "zh_cn.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    scan = {
        "jars": [
            {
                "path": jar.as_posix(),
                "modid": "testmod",
                "modid_source": "modrinth_download",
                "modid_candidates": [
                    {
                        "modid": "testmod",
                        "source": "modrinth_download",
                        "confidence": 0.95,
                        "display_name": "Test Mod",
                        "selected": True,
                        "title": "Test Mod",
                        "title_zh": "测试模组",
                    }
                ],
            }
        ]
    }
    scan_path = root / ".mc-lang-packer" / "scan_report.json"
    scan_path.parent.mkdir(parents=True)
    scan_path.write_text(json.dumps(scan, ensure_ascii=False), encoding="utf-8")
    results = root / "translation_results.json"
    results.write_text(
        json.dumps(
            {
                "target_language": "zh_cn",
                "summary": {"failed": 0},
                "results": [
                    {
                        "modid": "testmod",
                        "target_language": "zh_cn",
                        "key": "item.testmod.a",
                        "status": "translated",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    manifest = export_translation_manifest(
        root, scan_report_path=scan_path, translation_results_path=results
    )
    entry = manifest["entries"][0]
    assert entry["display_name"] == "测试模组"
    assert entry["english_name"] == "Test Mod"
    assert entry["display_name_source"] == "modrinth"
    assert entry["display_name_confidence"] == 0.95
    assert entry["readable_file"] == "测试模组__zh_cn.json"
    assert entry["mod_id"] == "testmod"


# ---------------------------------------------------------------------------
# PCL filename hint, filename changes, readable rename/archive history
# ---------------------------------------------------------------------------


def _move_jar_and_update_fixture(
    fixture: dict, new_filename: str, *, index: int = 0
) -> Path:
    old = fixture["jars"][index]
    new = old.with_name(new_filename)
    old.rename(new)
    fixture["jars"][index] = new
    scan = json.loads(fixture["scan"].read_text(encoding="utf-8"))
    record = scan["jars"][index]
    record["path"] = new.as_posix()
    record["filename"] = new.name
    fixture["scan"].write_text(json.dumps(scan, ensure_ascii=False), encoding="utf-8")
    results = json.loads(fixture["results"].read_text(encoding="utf-8"))
    for row in results["results"]:
        if row.get("jar") == old.as_posix():
            row["jar"] = new.as_posix()
    fixture["results"].write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
    return new


@pytest.mark.parametrize(
    "filename,candidate,raw,english,version",
    [
        (
            "[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar",
            "矿工乐事",
            "[矿工乐事]",
            "miners delight",
            "1.4.5",
        ),
        (
            "【向日葵乐事】sunflowerdelight-1.20.1-1.0.5.1",
            "向日葵乐事",
            "【向日葵乐事】",
            "sunflowerdelight",
            "1.0.5.1",
        ),
        (
            "[ 矿工乐事 ] miners_delight-1.20.1.jar",
            "矿工乐事",
            "[ 矿工乐事 ]",
            "miners delight",
            "1.20.1",
        ),
        (
            "[汉化] [矿工乐事] miners_delight.jar",
            "矿工乐事",
            "[矿工乐事]",
            "miners delight",
            None,
        ),
        ("miners_delight.jar", None, None, "miners delight", None),
        ("[矿工乐事!!!] mod.jar", "矿工乐事", "[矿工乐事!!!]", None, None),
    ],
)
def test_pcl_filename_bracket_extraction(filename, candidate, raw, english, version):
    hints = extract_filename_hints(filename)
    assert hints.filename_name_candidate == candidate
    assert hints.filename_name_raw == raw
    assert hints.filename_english_hint == english
    assert hints.filename_version_hint == version


@pytest.mark.parametrize(
    "bracket",
    [
        "汉化",
        "测试",
        "备份",
        "旧版",
        "新版",
        "修复",
        "临时",
        "搬运",
        "转载",
        "Forge 1.20.1",
        "Fabric 最新版",
        "1.20.1 版本",
        "下载站备注",
        "CurseForge 下载",
        "ABCDEF",
        "123.456",
        "",
        "   ",
    ],
)
def test_pcl_invalid_filename_candidates_are_rejected(bracket):
    filename = f"[{bracket}] miners_delight.jar"
    hints = extract_filename_hints(filename)
    assert hints.filename_name_candidate is None
    assert hints.filename_name_raw is None
    assert validate_filename_name_candidate(bracket) is False


def test_pcl_filename_length_limit_is_not_truncated():
    forty = "矿" * 40
    forty_one = "矿" * 41
    assert validate_filename_name_candidate(forty) is True
    hints40 = extract_filename_hints(f"[{forty}] mod.jar")
    assert hints40.filename_name_candidate == forty
    assert validate_filename_name_candidate(forty_one) is False
    hints41 = extract_filename_hints(f"[{forty_one}] mod.jar")
    assert hints41.filename_name_candidate is None
    assert hints41.filename_name_raw is None
    assert extract_filename_hints("[矿工乐事]" * 2 + " mod.jar").filename_name_candidate == "矿工乐事"


def test_filename_hint_priority_is_positional_not_confidence_based():
    hints = extract_filename_hints("[矿工乐事] miners_delight-1.20.1.jar")
    assert DISPLAY_NAME_CONFIDENCE["filename_hint"] == 0.55
    # higher positional sources always beat filename_hint
    local = resolve_display_name(
        "miners_delight",
        metadata={"chinese_name": "本地中文", "english_name": "Miner's Delight"},
        filename_hints=hints,
    )
    assert (local["display_name"], local["display_name_source"]) == ("本地中文", "local_metadata")
    modrinth = resolve_display_name(
        "miners_delight",
        modrinth={"title_zh": "百科中文", "title": "Miner's Delight"},
        filename_hints=hints,
    )
    assert (modrinth["display_name"], modrinth["display_name_source"]) == ("百科中文", "modrinth")
    extracted = resolve_display_name(
        "miners_delight",
        lang={"itemGroup.miners_delight": "译文中文"},
        filename_hints=hints,
    )
    assert (extracted["display_name"], extracted["display_name_source"]) == ("译文中文", "extracted_from_lang")
    override = resolve_display_name(
        "miners_delight", filename_hints=hints, user_override="手动中文"
    )
    assert (override["display_name"], override["display_name_source"]) == ("手动中文", "user_override")
    hinted = resolve_display_name("miners_delight", filename_hints=hints)
    assert hinted["display_name"] == "矿工乐事"
    assert hinted["display_name_source"] == "filename_hint"
    assert hinted["display_name_confidence"] == 0.55
    fallback = resolve_display_name("miners_delight", metadata={"english_name": "Miner's Delight"})
    assert fallback["display_name_source"] == "fallback_english"


def test_first_export_uses_filename_hint_for_display_and_readable(tmp_path):
    root = tmp_path / "hint-first"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    internal = root / "translated" / "miners_delight" / "zh_cn.json"
    internal_before = internal.read_bytes()
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = manifest["entries"][0]
    assert entry["display_name"] == "矿工乐事"
    assert entry["display_name_source"] == "filename_hint"
    assert entry["display_name_confidence"] == 0.55
    assert entry["filename_name_candidate"] == "矿工乐事"
    assert entry["filename_name_raw"] == "[矿工乐事]"
    assert entry["filename_name_confirmed"] is False
    assert entry["english_name"] == "Miner's Delight"
    assert entry["english_name_source"] == "local_metadata"
    assert entry["display_name_source_raw"] is None
    assert entry["readable_file"] == "矿工乐事__zh_cn.json"
    assert entry["readable_file_size"] == entry["file_size"] == internal.stat().st_size
    import hashlib

    assert entry["readable_file_sha256"] == entry["sha256"] == hashlib.sha256(internal_before).hexdigest()
    assert entry["internal_file"] == "translated/miners_delight/zh_cn.json"
    assert entry["mod_id"] == "miners_delight"
    assert (root / "矿工乐事__zh_cn.json").read_bytes() == internal_before
    assert internal.read_bytes() == internal_before
    assert entry["previous_readable_file"] is None
    assert entry["archived_readable_file"] is None
    assert entry_packability(root, entry)[0] is True
    details = entry_details(root, entry)
    assert details["filename_needs_confirmation"] == "是"
    assert details["filename_warning"] == "文件名候选尚未由用户确认"
    assert details["readable_target_differs"] is False


def test_no_metadata_english_uses_explicit_filename_candidate_marker(tmp_path):
    root = tmp_path / "hint-english-fallback"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "",
                "filename": "[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = manifest["entries"][0]
    assert entry["display_name"] == "矿工乐事"
    assert entry["english_name"] == "miners delight"
    assert entry["english_name_source"] == "filename_candidate"
    assert entry["display_name_source"] == "filename_hint"


def test_filename_change_transition_use_new_name_and_keep_old_name(tmp_path):
    root = tmp_path / "hint-change"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    entry = manifest["entries"][0]
    file_id = entry["file_id"]
    old_readable = root / entry["readable_file"]
    old_bytes = old_readable.read_bytes()
    assert old_readable.name == "矿工乐事__zh_cn.json"
    # Confirm the initial candidate (does not rename the already Chinese file).
    confirmed = confirm_filename_name(root, file_id, when="2026-12-21T16:00:00+08:00")
    assert confirmed["display_name_source"] == "filename_hint"
    assert confirmed["filename_name_confirmed"] is True
    assert confirmed["readable_file"] == "矿工乐事__zh_cn.json"
    assert confirmed["readable_file_renamed_at"] is None
    _move_jar_and_update_fixture(fixture, "[新名称] miners_delight-1.20.1.jar")
    changed = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    transition = changed["entries"][0]
    assert transition["filename_name_candidate"] == "新名称"
    assert transition["filename_name_raw"] == "[新名称]"
    assert transition["filename_name_confirmed"] is False
    assert transition["display_name"] == "矿工乐事"
    assert transition["display_name_source"] == "filename_hint"
    assert transition["display_name_confidence"] == 0.55
    assert transition["readable_file"] == "矿工乐事__zh_cn.json"
    assert old_readable.read_bytes() == old_bytes
    details = entry_details(root, transition)
    assert details["filename_needs_confirmation"] == "是"
    assert details["filename_candidate_changed"] is True
    assert details["filename_warning"] == "文件名候选已变化，当前显示的是旧候选，请重新确认。"
    assert details["readable_target_name"] == "矿工乐事__zh_cn.json"
    assert details["readable_target_differs"] is False
    assert details["filename_candidate_target_name"] == "新名称__zh_cn.json"
    assert details["filename_target_differs"] is True
    # Explicitly use the new candidate: rename + previous_* history.
    used = use_filename_candidate(root, file_id, when="2026-12-21T16:01:00+08:00")
    assert used["display_name"] == "新名称"
    assert used["display_name_source"] == "filename_hint"
    assert used["display_name_confidence"] == 0.55
    assert used["filename_name_candidate"] == "新名称"
    assert used["filename_name_confirmed"] is True
    assert used["readable_file"] == "新名称__zh_cn.json"
    assert not old_readable.exists()
    assert (root / "新名称__zh_cn.json").read_bytes() == old_bytes
    assert used["previous_readable_file"] == "矿工乐事__zh_cn.json"
    assert used["previous_readable_file_size"] == len(old_bytes)
    assert used["previous_readable_file_sha256"] == __import__("hashlib").sha256(old_bytes).hexdigest()
    assert used["readable_file_renamed_at"] == "2026-12-21T16:01:00+08:00"
    assert used["archived_readable_file"] is None
    assert used["mod_id"] == "miners_delight"
    assert used["internal_file"] == "translated/miners_delight/zh_cn.json"
    # A keep-old choice in a later transition turns the old name into user_override.
    _move_jar_and_update_fixture(fixture, "[第三名称] miners_delight-1.20.1.jar")
    third = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    assert third["display_name"] == "新名称"
    assert third["filename_name_candidate"] == "第三名称"
    assert third["filename_name_confirmed"] is False
    kept = keep_old_filename_display(root, file_id, when="2026-12-21T16:02:00+08:00")
    assert kept["display_name"] == "新名称"
    assert kept["display_name_source"] == "user_override"
    assert kept["display_name_confidence"] == 1.0
    assert kept["filename_name_confirmed"] is False
    assert kept["readable_file"] == "新名称__zh_cn.json"
    final = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    assert final["display_name"] == "新名称"
    assert final["display_name_source"] == "user_override"
    assert final["filename_name_candidate"] == "第三名称"
    assert final["readable_file"] == "新名称__zh_cn.json"


def test_old_english_readable_is_not_auto_renamed_after_filename_hint(tmp_path):
    root = tmp_path / "old-english-readable"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "miners_delight-1.20.1-1.4.5-backport.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    first = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    file_id = first["file_id"]
    old_readable = root / first["readable_file"]
    assert old_readable.name == "Miner's Delight__zh_cn.json"
    old_bytes = old_readable.read_bytes()
    _move_jar_and_update_fixture(fixture, "[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar")
    hinted = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    assert hinted["display_name"] == "矿工乐事"
    assert hinted["display_name_source"] == "filename_hint"
    assert hinted["filename_name_confirmed"] is False
    # The old English readable file must remain untouched; no auto rename.
    assert hinted["readable_file"] == "Miner's Delight__zh_cn.json"
    assert old_readable.is_file() and old_readable.read_bytes() == old_bytes
    assert not (root / "矿工乐事__zh_cn.json").exists()
    assert hinted["previous_readable_file"] is None
    assert hinted["archived_readable_file"] is None
    details = entry_details(root, hinted)
    assert details["readable_target_name"] == "矿工乐事__zh_cn.json"
    assert details["readable_target_differs"] is True
    assert details["filename_needs_confirmation"] == "是"
    # Confirming the name alone still does not rename the old English file.
    confirmed = confirm_filename_name(root, file_id, when="2026-12-21T16:10:00+08:00")
    assert confirmed["filename_name_confirmed"] is True
    assert confirmed["readable_file"] == "Miner's Delight__zh_cn.json"
    assert old_readable.is_file()
    # Explicit "use new name" now renames and records previous_*.
    used = use_filename_candidate(root, file_id, when="2026-12-21T16:11:00+08:00")
    assert used["readable_file"] == "矿工乐事__zh_cn.json"
    assert used["filename_name_confirmed"] is True
    assert used["display_name_source"] == "filename_hint"
    assert used["previous_readable_file"] == "Miner's Delight__zh_cn.json"
    assert used["previous_readable_file_size"] == len(old_bytes)
    assert not old_readable.exists()
    assert (root / "矿工乐事__zh_cn.json").read_bytes() == old_bytes
    assert used["english_name"] == "Miner's Delight"


def test_filename_hint_collision_disambiguates_readable_not_modid_or_zip_path(tmp_path):
    root = tmp_path / "hint-collision"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            },
            {
                "modid": "miners_delight_legacy",
                "display": "Miner's Delight Legacy",
                "filename": "[矿工乐事] miners_delight_legacy-1.20.1.jar",
                "keys": {"item.miners_delight_legacy.b": "乙"},
            },
        ],
    )
    manifest = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )
    by_mod = {entry["mod_id"]: entry for entry in manifest["entries"]}
    names = [entry["readable_file"] for entry in manifest["entries"]]
    assert len(set(names)) == 2
    assert "矿工乐事__zh_cn.json" in names
    assert any("(miners_delight" in name and "矿工乐事" in name for name in names)
    for entry in manifest["entries"]:
        assert entry["display_name_source"] == "filename_hint"
        assert entry["display_name_confidence"] == 0.55
        assert entry["internal_file"] == f"translated/{entry['mod_id']}/zh_cn.json"
        assert (root / entry["readable_file"]).is_file()
        assert entry_packability(root, entry)[0] is True
    assert by_mod["miners_delight"]["mod_id"] == "miners_delight"


def test_rename_target_conflict_cancel_auto_suffix_and_manual_name(tmp_path):
    root = tmp_path / "rename-conflict"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    entry = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    file_id = entry["file_id"]
    occupied = root / "矿工乐事 v2__zh_cn.json"
    occupied.write_text("unrelated", encoding="utf-8")
    original_manifest = manifest_file(root).read_bytes()
    with pytest.raises(ReadableFileTargetExistsError) as exc:
        set_display_name(root, file_id, "矿工乐事 v2", when="2026-12-21T16:20:00+08:00")
    assert exc.value.target_name == "矿工乐事 v2__zh_cn.json"
    assert occupied.read_text(encoding="utf-8") == "unrelated"
    assert manifest_file(root).read_bytes() == original_manifest
    assert (root / "矿工乐事__zh_cn.json").is_file()
    # Player chooses auto suffix: never overwrites the occupied target.
    auto = set_display_name(
        root,
        file_id,
        "矿工乐事 v2",
        on_conflict="auto_suffix",
        when="2026-12-21T16:21:00+08:00",
    )
    assert auto["readable_file"] != "矿工乐事 v2__zh_cn.json"
    assert occupied.read_text(encoding="utf-8") == "unrelated"
    assert auto["readable_file"] == "矿工乐事 v2 (miners_delight)__zh_cn.json"
    assert auto["previous_readable_file"] == "矿工乐事__zh_cn.json"
    assert not (root / "矿工乐事__zh_cn.json").exists()
    # Manual name: occupied manual target is rejected again, a free one works.
    with pytest.raises(ReadableFileTargetExistsError):
        set_display_name(
            root,
            file_id,
            "手动显示名",
            new_readable_name="矿工乐事 v2__zh_cn.json",
        )
    manual = set_display_name(
        root,
        file_id,
        "手动显示名",
        new_readable_name="自定义可读名__zh_cn.json",
        when="2026-12-21T16:22:00+08:00",
    )
    assert manual["display_name"] == "手动显示名"
    assert manual["display_name_source"] == "user_override"
    assert manual["filename_name_confirmed"] is False
    assert manual["readable_file"] == "自定义可读名__zh_cn.json"
    assert manual["previous_readable_file"] == auto["readable_file"]
    assert (root / "自定义可读名__zh_cn.json").is_file()


def test_archive_and_rename_history_are_independent_both_orders(tmp_path):
    # rename A -> B, then archive B -> C; previous=A, archived=B.
    root = tmp_path / "rename-then-archive"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    first = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    fid = first["file_id"]
    older = root / "矿工乐事__zh_cn.json"
    older_bytes = older.read_bytes()
    renamed = set_display_name(root, fid, "矿工乐事 v2", when="2026-12-21T16:30:00+08:00")
    assert renamed["previous_readable_file"] == "矿工乐事__zh_cn.json"
    assert renamed["readable_file_renamed_at"] == "2026-12-21T16:30:00+08:00"
    assert renamed["archived_readable_file"] is None
    archived = set_display_name(
        root, fid, "矿工乐事 v3", archive_old=True, when="2026-12-21T16:31:00+08:00"
    )
    assert archived["readable_file"] == "矿工乐事 v3__zh_cn.json"
    assert archived["archived_readable_file"] == "矿工乐事 v2__zh_cn.json"
    assert archived["archived_readable_file_size"] == len(older_bytes)
    assert archived["archived_readable_file_sha256"] == __import__("hashlib").sha256(older_bytes).hexdigest()
    assert archived["archived_at"] == "2026-12-21T16:31:00+08:00"
    assert archived["archived_reason"] == "replaced_by_new_readable_file"
    assert archived["archived_readable_file_status"] == "completed"
    assert archived["previous_readable_file"] == "矿工乐事__zh_cn.json"
    assert archived["readable_file_renamed_at"] == "2026-12-21T16:30:00+08:00"
    assert archived["status"] == "completed"
    assert (root / "矿工乐事 v2__zh_cn.json").is_file()
    assert (root / "矿工乐事 v3__zh_cn.json").is_file()
    # Another rename updates only previous_*; archived_* remains.
    third = set_display_name(root, fid, "矿工乐事 v4", when="2026-12-21T16:32:00+08:00")
    assert third["readable_file"] == "矿工乐事 v4__zh_cn.json"
    assert third["previous_readable_file"] == "矿工乐事 v3__zh_cn.json"
    assert third["readable_file_renamed_at"] == "2026-12-21T16:32:00+08:00"
    assert third["archived_readable_file"] == "矿工乐事 v2__zh_cn.json"
    assert third["archived_at"] == "2026-12-21T16:31:00+08:00"
    # Another archive overwrites only archived_*; previous_* remains.
    fourth = set_display_name(
        root, fid, "矿工乐事 v5", archive_old=True, when="2026-12-21T16:33:00+08:00"
    )
    assert fourth["archived_readable_file"] == "矿工乐事 v4__zh_cn.json"
    assert fourth["archived_at"] == "2026-12-21T16:33:00+08:00"
    assert fourth["previous_readable_file"] == "矿工乐事 v3__zh_cn.json"
    assert fourth["readable_file_renamed_at"] == "2026-12-21T16:32:00+08:00"
    # archive first, then rename: archived stays A while previous records B.
    root2 = tmp_path / "archive-then-rename"
    fixture2 = _make_translation(
        root2,
        tmp_path,
        [
            {
                "modid": "other_mod",
                "display": "Other Mod",
                "filename": "[其他模组] other_mod-1.20.1.jar",
                "keys": {"item.other_mod.a": "乙"},
            }
        ],
    )
    e2 = export_translation_manifest(
        root2, scan_report_path=fixture2["scan"], translation_results_path=fixture2["results"]
    )["entries"][0]
    f2 = e2["file_id"]
    arch = set_display_name(root2, f2, "其他模组 v2", archive_old=True, when="2026-12-21T16:40:00+08:00")
    assert arch["archived_readable_file"] == "其他模组__zh_cn.json"
    assert arch["previous_readable_file"] is None
    ren = set_display_name(root2, f2, "其他模组 v3", when="2026-12-21T16:41:00+08:00")
    assert ren["readable_file"] == "其他模组 v3__zh_cn.json"
    assert ren["previous_readable_file"] == "其他模组 v2__zh_cn.json"
    assert ren["archived_readable_file"] == "其他模组__zh_cn.json"
    assert ren["archived_at"] == "2026-12-21T16:40:00+08:00"
    assert (root2 / "其他模组__zh_cn.json").is_file()
    assert (root2 / "其他模组 v3__zh_cn.json").is_file()


def test_archive_file_deletion_detection_only_on_sync_and_manual(tmp_path):
    root = tmp_path / "archive-detection"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "archive_mod",
                "display": "Archive Mod",
                "filename": "[归档模组] archive_mod-1.20.1.jar",
                "keys": {"item.archive_mod.a": "甲"},
            }
        ],
    )
    entry = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    fid = entry["file_id"]
    arch = set_display_name(
        root, fid, "归档模组 v2", archive_old=True, when="2026-12-21T16:50:00+08:00"
    )
    archived_name = arch["archived_readable_file"]
    archived_path = root / archived_name
    assert archived_path.is_file()
    arch_sha = arch["archived_readable_file_sha256"]
    # Still existing: never mark deleted just because it is not current readable.
    loaded = load_manifest(root, when="2026-12-21T16:51:00+08:00")
    assert loaded["entries"][0]["archived_readable_file_status"] == "completed"
    assert loaded["entries"][0]["status"] == "completed"
    assert entry_packability(root, loaded["entries"][0])[0] is True
    archived_path.unlink()
    # No background polling: loading without sync does not mark it.
    no_sync = load_manifest(root, sync=False)
    assert no_sync["entries"][0]["archived_readable_file_status"] == "completed"
    # Refresh/sync detects it, marks only the archive record, not the entry.
    refreshed = load_manifest(
        root, sync=True, archive_check_method="refresh", when="2026-12-21T16:52:00+08:00"
    )["entries"][0]
    assert refreshed["status"] == "completed"
    assert refreshed["archived_readable_file_status"] == "deleted"
    assert refreshed["archived_readable_file_deleted_at"] == "2026-12-21T16:52:00+08:00"
    assert refreshed["archived_readable_file_deletion_method"] == "refresh"
    assert refreshed["archived_readable_file_deleted_sha256"] == arch_sha
    assert (root / refreshed["readable_file"]).is_file()
    assert entry_packability(root, refreshed)[0] is True
    # Task-start check records task_start on another entry.
    root2 = tmp_path / "archive-task-start"
    fixture2 = _make_translation(
        root2,
        tmp_path,
        [
            {
                "modid": "task_mod",
                "display": "Task Mod",
                "filename": "[任务模组] task_mod-1.20.1.jar",
                "keys": {"item.task_mod.a": "乙"},
            }
        ],
    )
    e2 = export_translation_manifest(
        root2, scan_report_path=fixture2["scan"], translation_results_path=fixture2["results"]
    )["entries"][0]
    a2 = set_display_name(root2, e2["file_id"], "任务模组 v2", archive_old=True)
    (root2 / a2["archived_readable_file"]).unlink()
    task_loaded = load_manifest(
        root2, sync=True, archive_check_method="task_start", when="2026-12-21T16:53:00+08:00"
    )["entries"][0]
    assert task_loaded["archived_readable_file_status"] == "deleted"
    assert task_loaded["archived_readable_file_deletion_method"] == "task_start"
    assert task_loaded["status"] == "completed"
    # Manual mark records manual, keeps the current readable and the archived
    # disk file (the action is a manifest state update, not a silent unlink).
    root3 = tmp_path / "archive-manual"
    fixture3 = _make_translation(
        root3,
        tmp_path,
        [
            {
                "modid": "manual_mod",
                "display": "Manual Mod",
                "filename": "[手动模组] manual_mod-1.20.1.jar",
                "keys": {"item.manual_mod.a": "丙"},
            }
        ],
    )
    e3 = export_translation_manifest(
        root3, scan_report_path=fixture3["scan"], translation_results_path=fixture3["results"]
    )["entries"][0]
    a3 = set_display_name(root3, e3["file_id"], "手动模组 v2", archive_old=True)
    manual = mark_archived_readable_deleted(
        root3, e3["file_id"], method="manual", when="2026-12-21T16:54:00+08:00"
    )
    assert manual["archived_readable_file_status"] == "deleted"
    assert manual["archived_readable_file_deleted_at"] == "2026-12-21T16:54:00+08:00"
    assert manual["archived_readable_file_deletion_method"] == "manual"
    assert manual["status"] == "completed"
    assert manual["archived_readable_file_deleted_sha256"] == a3["archived_readable_file_sha256"]
    assert (root3 / manual["readable_file"]).is_file()


def test_old_manifest_aliases_source_raw_and_readable_alias_fields(tmp_path):
    root = tmp_path / "legacy-alias"
    root.mkdir()
    aliases = ["mods.toml", "fabric.mod.json", "mcmod.info", "MANIFEST.MF"]
    entries = []
    for index, alias in enumerate(aliases + ["local_metadata"]):
        readable = f"旧条目{index}__zh_cn.json"
        (root / readable).write_text(
            json.dumps({f"item.legacy{index}.a": "甲"}, ensure_ascii=False), encoding="utf-8"
        )
        entries.append(
            {
                "file_id": f"legacy-{index}",
                "readable_file": readable,
                "internal_file": f"translated/legacy{index}/zh_cn.json",
                "mod_id": f"legacy{index}",
                "display_name": f"旧中文名{index}",
                "english_name": f"Legacy {index}",
                "display_name_source": alias,
                "display_name_confidence": 0.1,
                "metadata_file": "META-INF/mods.toml",
                "version": "1.0",
                "language": "zh_cn",
                "key_count": 1,
                "status": "completed",
                "json_valid": True,
                "source_mod": f"legacy{index}.jar",
                "source_mod_path": f"C:/missing/legacy{index}.jar",
                "scan_report_path": "C:/missing/scan_report.json",
                "translation_results_path": "C:/missing/translation_results.json",
                "created_at": "2026-01-01T00:00:00+08:00",
                "updated_at": "2026-01-01T00:00:00+08:00",
                "deleted_at": None,
                "file_size": 1,
                "sha256": "old-sha-not-real",
            }
        )
    manifest_file(root).write_text(
        json.dumps(
            {
                "manifest_version": 1,
                "generated_at": "2026-01-01T00:00:00+08:00",
                "translation_directory": "C:/old/location",
                "entries": entries,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded = load_manifest(
        root, sync=False, when="2026-12-21T17:00:00+08:00"
    )
    assert loaded is not None
    by_id = {entry["file_id"]: entry for entry in loaded["entries"]}
    for index, alias in enumerate(aliases):
        entry = by_id[f"legacy-{index}"]
        assert entry["display_name"] == f"旧中文名{index}"
        assert entry["display_name_source"] == "local_metadata"
        assert entry["display_name_source_raw"] == alias
        assert entry["display_name_confidence"] == 1.0
        assert entry["readable_file_size"] == 1
        assert entry["readable_file_sha256"] == "old-sha-not-real"
        assert entry["file_size"] == 1 and entry["sha256"] == "old-sha-not-real"
        assert entry["filename_name_candidate"] is None
        assert entry["filename_name_raw"] is None
        assert entry["filename_name_confirmed"] is False
        assert entry["previous_readable_file"] is None
        assert entry["archived_readable_file"] is None
        assert entry["display_name_source_raw"] != "local_metadata"
    local_entry = by_id["legacy-4"]
    assert local_entry["display_name_source"] == "local_metadata"
    assert local_entry["display_name_source_raw"] is None
    # Loading old aliases is persisted; actual file sizes/hashes replace stale
    # compatibility values while both field groups stay identical.
    synced = load_manifest(
        root, sync=True, write_changes=True, when="2026-12-21T17:01:00+08:00"
    )
    assert synced is not None
    actual = (root / "旧条目0__zh_cn.json").read_bytes()
    e0 = synced["entries"][0]
    assert e0["display_name_source"] == "local_metadata"
    assert e0["display_name_source_raw"] == "mods.toml"
    assert e0["display_name"] == "旧中文名0"
    assert e0["readable_file_size"] == e0["file_size"] == len(actual)
    assert e0["readable_file_sha256"] == e0["sha256"] == __import__("hashlib").sha256(actual).hexdigest()
    persisted = json.loads(manifest_file(root).read_text(encoding="utf-8"))
    p0 = persisted["entries"][0]
    assert p0["display_name_source"] == "local_metadata"
    assert p0["display_name_source_raw"] == "mods.toml"
    assert p0["readable_file_size"] == p0["file_size"]
    assert p0["readable_file_sha256"] == p0["sha256"]


def test_filename_confirm_and_manual_override_are_distinct_fields(tmp_path):
    root = tmp_path / "confirm-vs-override"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    entry = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    fid = entry["file_id"]
    confirmed = confirm_filename_name(root, fid)
    assert confirmed["display_name_source"] == "filename_hint"
    assert confirmed["filename_name_confirmed"] is True
    assert confirmed["display_name_confidence"] == 0.55
    # Manual edit to the same text follows the explicit-override path and must
    # not flip back to filename_hint.
    overridden = set_display_name(root, fid, "矿工乐事")
    assert overridden["display_name_source"] == "user_override"
    assert overridden["display_name_confidence"] == 1.0
    assert overridden["filename_name_confirmed"] is False
    assert overridden["filename_name_candidate"] == "矿工乐事"
    # A later file-name candidate change never overrides user_override.
    _move_jar_and_update_fixture(fixture, "[新名称] miners_delight-1.20.1.jar")
    final = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    assert final["display_name"] == "矿工乐事"
    assert final["display_name_source"] == "user_override"
    assert final["display_name_confidence"] == 1.0
    assert final["filename_name_candidate"] == "新名称"
    assert final["filename_name_confirmed"] is False
    assert final["readable_file"] == "矿工乐事__zh_cn.json"


def test_filename_hint_never_overrides_higher_export_sources_or_invalid_labels(tmp_path):
    root = tmp_path / "hint-higher-source"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "cn_name": "本地中文名",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    entry = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    assert entry["display_name"] == "本地中文名"
    assert entry["display_name_source"] == "local_metadata"
    assert entry["display_name_confidence"] == 1.0
    assert entry["filename_name_candidate"] == "矿工乐事"
    assert entry["filename_name_raw"] == "[矿工乐事]"
    assert entry["readable_file"] == "本地中文名__zh_cn.json"
    # Invalid bracket labels (only a task tag) leave the old English fallback.
    root2 = tmp_path / "hint-invalid-label"
    fixture2 = _make_translation(
        root2,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[汉化] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    invalid = export_translation_manifest(
        root2,
        scan_report_path=fixture2["scan"],
        translation_results_path=fixture2["results"],
    )["entries"][0]
    assert invalid["display_name"] == "Miner's Delight"
    assert invalid["display_name_source"] == "fallback_english"
    assert invalid["display_name_confidence"] is None
    assert invalid["filename_name_candidate"] is None
    assert invalid["filename_name_raw"] is None
    assert invalid["filename_name_confirmed"] is False
    assert invalid["readable_file"] == "Miner's Delight__zh_cn.json"


def test_two_consecutive_renames_keep_only_latest_previous_record(tmp_path):
    root = tmp_path / "two-renames"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    entry = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    fid = entry["file_id"]
    bytes0 = (root / "矿工乐事__zh_cn.json").read_bytes()
    second = set_display_name(root, fid, "矿工乐事 v2", when="2026-12-21T17:10:00+08:00")
    assert second["previous_readable_file"] == "矿工乐事__zh_cn.json"
    third = set_display_name(root, fid, "矿工乐事 v3", when="2026-12-21T17:11:00+08:00")
    assert third["readable_file"] == "矿工乐事 v3__zh_cn.json"
    assert third["previous_readable_file"] == "矿工乐事 v2__zh_cn.json"
    assert third["previous_readable_file_size"] == len(bytes0)
    assert third["previous_readable_file_sha256"] == __import__("hashlib").sha256(bytes0).hexdigest()
    assert third["readable_file_renamed_at"] == "2026-12-21T17:11:00+08:00"
    assert third["archived_readable_file"] is None
    assert not (root / "矿工乐事__zh_cn.json").exists()
    assert not (root / "矿工乐事 v2__zh_cn.json").exists()
    assert (root / "矿工乐事 v3__zh_cn.json").is_file()


def test_user_override_survives_delete_revival_move_and_retranslation(tmp_path):
    root = tmp_path / "override-persistence"
    fixture = _make_translation(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "filename": "[矿工乐事] miners_delight-1.20.1.jar",
                "keys": {"item.miners_delight.a": "甲"},
            }
        ],
    )
    entry = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    fid = entry["file_id"]
    manual = set_display_name(root, fid, "我的固定名称", when="2026-12-21T17:20:00+08:00")
    assert manual["display_name_source"] == "user_override"
    assert manual["filename_name_confirmed"] is False
    assert manual["readable_file"] == "我的固定名称__zh_cn.json"
    # Delete the readable copy, re-translate (export again) -> same override.
    deleted = delete_readable_entry(root, fid, when="2026-12-21T17:21:00+08:00")
    assert deleted["status"] == "deleted"
    (root / "我的固定名称__zh_cn.json").unlink(missing_ok=True)
    revived = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    assert revived["file_id"] == fid
    assert revived["status"] == "completed"
    assert revived["display_name"] == "我的固定名称"
    assert revived["display_name_source"] == "user_override"
    assert revived["display_name_confidence"] == 1.0
    assert revived["readable_file"] == "我的固定名称__zh_cn.json"
    assert (root / "我的固定名称__zh_cn.json").is_file()
    # Filename changed on the next rescan; override must still win.
    _move_jar_and_update_fixture(fixture, "[全新文件名] miners_delight-1.20.1.jar")
    after_scan = export_translation_manifest(
        root, scan_report_path=fixture["scan"], translation_results_path=fixture["results"]
    )["entries"][0]
    assert after_scan["display_name"] == "我的固定名称"
    assert after_scan["display_name_source"] == "user_override"
    assert after_scan["filename_name_candidate"] == "全新文件名"
    assert after_scan["filename_name_confirmed"] is False
    # Move the whole directory, delete the old root, and load from the copy.
    moved = tmp_path / "override-moved"
    shutil.copytree(root, moved)
    shutil.rmtree(root)
    shutil.rmtree(tmp_path / "sources", ignore_errors=True)
    loaded = load_manifest(moved, when="2026-12-21T17:22:00+08:00")
    assert loaded is not None
    moved_entry = loaded["entries"][0]
    assert moved_entry["display_name"] == "我的固定名称"
    assert moved_entry["display_name_source"] == "user_override"
    assert moved_entry["readable_file"] == "我的固定名称__zh_cn.json"
    assert moved_entry["filename_name_candidate"] == "全新文件名"
    # Re-export from the moved directory (source JAR is gone) still preserves it.
    reexport = export_translation_manifest(
        moved,
        translation_results_path=moved / "translation_results.json",
    )["entries"][0]
    assert reexport["display_name"] == "我的固定名称"
    assert reexport["display_name_source"] == "user_override"
    assert reexport["readable_file"] == "我的固定名称__zh_cn.json"
    assert (moved / "我的固定名称__zh_cn.json").is_file()


def test_valid_orphan_draft_is_historical_not_failed(tmp_path):
    root = tmp_path / "translations"
    modid = "old_mod"
    language = "zh_cn"
    internal_dir = root / "translated" / modid
    internal_dir.mkdir(parents=True)

    payload = {"key.one": "旧翻译"}
    draft = internal_dir / f"{language}.json"
    draft.write_text(
        json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )

    readable_name = "旧模组__zh_cn.json"
    (root / readable_name).write_text(
        json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )

    old_manifest = {
        "manifest_version": MANIFEST_VERSION,
        "generated_at": "2026-12-22T10:00:00+08:00",
        "updated_at": "2026-12-22T10:00:00+08:00",
        "translation_directory": root.as_posix(),
        "entries": [
            {
                "file_id": "old-file-id",
                "readable_file": readable_name,
                "internal_file": f"translated/{modid}/{language}.json",
                "mod_id": modid,
                "display_name": "旧模组",
                "english_name": "Old Mod",
                "display_name_source": "fallback_english",
                "display_name_confidence": "low",
                "language": language,
                "key_count": 1,
                "status": "completed",
                "json_valid": True,
                "source_mod": "old-mod.jar",
                "source_mod_path": "C:/old/old-mod.jar",
                "created_at": "2026-12-22T10:00:00+08:00",
                "updated_at": "2026-12-22T10:00:00+08:00",
                "file_size": draft.stat().st_size,
                "sha256": _sha256_file(draft),
                "readable_file_size": draft.stat().st_size,
                "readable_file_sha256": _sha256_file(draft),
                "internal_file_present": True,
            }
        ],
    }
    write_manifest_atomic(root, old_manifest)

    results = {
        "version": 1,
        "target_language": "zh_cn",
        "results": [],
        "summary": {
            "translated": 0,
            "cached": 0,
            "skipped": 0,
            "failed": 0,
        },
    }
    (root / "translation_results.json").write_text(
        json.dumps(results, ensure_ascii=False),
        encoding="utf-8",
    )

    manifest = export_translation_manifest(root)
    assert manifest is not None

    entry = next(
        item
        for item in manifest["entries"]
        if item["mod_id"] == modid and item["language"] == language
    )
    assert entry["status"] == "historical"
    assert entry["json_valid"] is True
    assert entry["key_count"] == 1

    packable, reason = entry_packability(root, entry)
    assert packable is False
    assert "历史翻译" in reason