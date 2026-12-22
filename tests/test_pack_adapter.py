"""Tests for checked-entry adaptation and GUI-level pack reporting."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from gui.pack_adapter import (
    CONFLICT_MESSAGE,
    PackSelectionError,
    apply_conflict_policy,
    build_pack_report,
    build_selection_adapter,
    detect_modid_conflicts,
    pack_identity,
    write_pack_report,
)
from gui.translation_manifest import (
    delete_readable_entry,
    entry_packability,
    export_translation_manifest,
    load_manifest,
    set_entry_modid,
)
from src.resource_pack_builder import (
    FIXED_PACK_DESCRIPTION,
    ResourcePackOptions,
    map_mc_version_to_pack_format,
    run_pack_command,
)


def _jar(path: Path, modid: str, *, display: str, cn_name: str | None = None, version: str = "1.0.0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ['modLoader="javafml"', "[[mods]]", f'modId="{modid}"', f'displayName="{display}"', f'version="{version}"']
    if cn_name:
        lines.append(f'cn_name="{cn_name}"')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("META-INF/mods.toml", "\n".join(lines) + "\n")
        archive.writestr(f"assets/{modid}/lang/en_us.json", json.dumps({"a": "A"}))
    return path


def _fixture(root: Path, tmp_path: Path, mods: list[dict], *, results_override: dict | None = None) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    scan_jars = []
    scan_report_jars = []
    results = []
    for item in mods:
        jar = _jar(
            tmp_path / "sources" / f"{item['modid']}.jar",
            item["modid"],
            display=item.get("display", item["modid"]),
            cn_name=item.get("cn_name"),
            version=item.get("version", "1.4.5"),
        )
        scan_jars.append(jar)
        scan_report_jars.append(
            {
                "path": jar.as_posix(),
                "modid": item["modid"],
                "modid_source": "META-INF/mods.toml",
                "status": "ok",
                "error": None,
                "modid_candidates": [
                    {
                        "modid": item["modid"],
                        "source": "META-INF/mods.toml",
                        "confidence": 1.0,
                        "display_name": item.get("display", item["modid"]),
                        "selected": True,
                    }
                ],
            }
        )
        lang = item.get("language", "zh_cn")
        keys = item.get("keys", {f"item.{item['modid']}.a": f"物品{item['modid']}"})
        draft = root / "translated" / item["modid"] / f"{lang}.json"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(json.dumps(keys, ensure_ascii=False), encoding="utf-8")
        for key, value in keys.items():
            results.append(
                {
                    "modid": item["modid"],
                    "target_language": lang,
                    "jar": jar.as_posix(),
                    "key": key,
                    "source_text": item.get("source_text", {}).get(key, f"Source {key}"),
                    "translated_text": value,
                    "status": "translated",
                    "validation": {"passed": True, "errors": [], "warnings": []},
                }
            )
    scan_dir = root / ".mc-lang-packer"
    scan_dir.mkdir(parents=True, exist_ok=True)
    scan_path = scan_dir / "scan_report.json"
    scan_path.write_text(
        json.dumps({"jars": scan_report_jars, "language_files": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    payload = {
        "target_language": "zh_cn",
        "summary": {"failed": 0},
        "results": results,
    }
    if results_override:
        payload = results_override
    results_path = root / "translation_results.json"
    results_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    manifest = export_translation_manifest(
        root, scan_report_path=scan_path, translation_results_path=results_path
    )
    return {"manifest": manifest, "scan": scan_path, "results": results_path, "jars": scan_jars}


def _run_core(context, output: Path, identity: dict) -> dict:
    code = run_pack_command(
        ResourcePackOptions(
            input_dir=context.adapter_dir,
            output_dir=output,
            target_language=context.languages[0] if context.languages else None,
            mc_version="1.20.1",
            pack_description=identity["pack_description"],
            zip_filename=identity["zip_filename"],
            clean_output=True,
            overwrite_output=True,
            overwrite_zip=True,
        )
    )
    assert code == 0
    return json.loads((output / "pack_report.json").read_text(encoding="utf-8"))


def test_pack_identity_sanitization_and_defaults():
    assert pack_identity("")["display_name"] == "mc-lang-pack"
    assert pack_identity("   ")["zip_filename"] == "mc-lang-pack.zip"
    custom = pack_identity('我的 资源包: v1?*<>|"')
    assert custom["display_name"] == '我的 资源包: v1?*<>|"'
    assert custom["pack_description"] == custom["display_name"]
    assert custom["zip_filename"] == "我的 资源包 v1.zip"
    assert pack_identity("CON")["zip_filename"] == "_CON.zip"
    long = pack_identity("名" * 500)
    assert len(long["zip_filename"]) < 255
    assert long["zip_filename"].endswith(".zip")


def test_selection_adapter_only_copies_checked_entries(tmp_path):
    root = tmp_path / "translation"
    fixture = _fixture(
        root,
        tmp_path,
        [
            {"modid": "mod_a", "display": "Mod A", "cn_name": "模组甲"},
            {"modid": "mod_b", "display": "Mod B", "cn_name": "模组乙"},
            {"modid": "mod_c", "display": "Mod C", "cn_name": "模组丙"},
        ],
    )
    manifest = fixture["manifest"]
    entries = manifest["entries"]
    selected = [entries[0]["file_id"], entries[2]["file_id"]]
    context = build_selection_adapter(root, entries, selected)
    try:
        assert context.languages == ["zh_cn"]
        assert sorted(m["mod_id"] for m in context.mappings) == ["mod_a", "mod_c"]
        adapted = sorted(
            p.relative_to(context.adapter_dir).as_posix()
            for p in context.adapter_dir.rglob("*")
            if p.is_file()
        )
        assert adapted == [
            "translated/mod_a/zh_cn.json",
            "translated/mod_c/zh_cn.json",
        ]
        assert not (context.adapter_dir / "translated" / "mod_b").exists()
        assert [m["adapted_file"] for m in context.mappings] == [
            "translated/mod_a/zh_cn.json",
            "translated/mod_c/zh_cn.json",
        ]
        assert [m["pack_path"] for m in context.mappings] == [
            "assets/mod_a/lang/zh_cn.json",
            "assets/mod_c/lang/zh_cn.json",
        ]
        assert any(item["file_id"] == entries[1]["file_id"] for item in context.unselected_entries)
    finally:
        context.cleanup()
    assert not context.adapter_dir.exists()
    # Original translation files are still intact after cleanup.
    for entry in entries:
        assert (root / entry["readable_file"]).is_file()
        assert (root / entry["internal_file"]).is_file()


def test_selection_adapter_requires_selection_and_rejects_ineligible(tmp_path):
    root = tmp_path / "translation"
    fixture = _fixture(
        root, tmp_path, [{"modid": "mod_a", "display": "Mod A", "cn_name": "模组甲"}]
    )
    entries = fixture["manifest"]["entries"]
    with pytest.raises(PackSelectionError) as excinfo:
        build_selection_adapter(root, entries, [])
    assert str(excinfo.value) == "请先勾选至少一个翻译文件。"
    deleted = delete_readable_entry(root, entries[0]["file_id"])
    entries = load_manifest(root)["entries"]
    with pytest.raises(PackSelectionError) as excinfo2:
        build_selection_adapter(root, entries, [entries[0]["file_id"]])
    assert "删除" in str(excinfo2.value)


def test_conflict_detection_block_and_keep_policies(tmp_path):
    root = tmp_path / "translation"
    fixture = _fixture(
        root,
        tmp_path,
        [
            {"modid": "dup_one", "display": "Dup One", "cn_name": "重名"},
            {"modid": "dup_two", "display": "Dup Two", "cn_name": "重名二"},
        ],
    )
    # Two entries cannot have the same modid+readable directory in normal
    # translation, so simulate a manual modid override conflict.
    entries = fixture["manifest"]["entries"]
    second = set_entry_modid(root, entries[1]["file_id"], "dup_one")
    entries = load_manifest(root)["entries"]
    ids = [e["file_id"] for e in entries]
    assert ids[0] != ids[1]
    conflicts = detect_modid_conflicts(entries, ids)
    assert len(conflicts) == 1 and conflicts[0]["mod_id"] == "dup_one"
    with pytest.raises(PackSelectionError) as excinfo:
        build_selection_adapter(root, entries, ids, conflict_policy="block")
    assert str(excinfo.value) == CONFLICT_MESSAGE
    kept, conflicts, dropped = apply_conflict_policy(entries, ids, "keep_first")
    assert kept == [ids[0]] and dropped == [ids[1]] and len(conflicts) == 1
    kept_last, conflicts2, dropped_last = apply_conflict_policy(entries, ids, "keep_last")
    assert kept_last == [ids[1]] and dropped_last == [ids[0]]
    context = build_selection_adapter(root, entries, ids, conflict_policy="keep_first")
    try:
        assert [m["mod_id"] for m in context.mappings] == ["dup_one"]
        assert len(context.dropped_ids) == 1
        assert any("重复模组 ID" in item["reason"] for item in context.disabled_entries)
    finally:
        context.cleanup()


def test_end_to_end_selected_adapter_pack_report_and_originals_preserved(tmp_path):
    root = tmp_path / "翻译 目录"
    fixture = _fixture(
        root,
        tmp_path,
        [
            {
                "modid": "miners_delight",
                "display": "Miner's Delight",
                "cn_name": "矿工乐事",
                "version": "1.4.5",
                "keys": {
                    "item.miners_delight.hot_cocoa": "热可可 %s",
                    "item.miners_delight.pot": "锅",
                },
                "source_text": {
                    "item.miners_delight.hot_cocoa": "Hot Cocoa %s",
                    "item.miners_delight.pot": "Pot",
                },
            },
            {
                "modid": "other_mod",
                "display": "Other Mod",
                "cn_name": "其他模组",
                "keys": {"item.other_mod.thing": "东西"},
            },
        ],
    )
    entries = fixture["manifest"]["entries"]
    selected_id = next(e["file_id"] for e in entries if e["mod_id"] == "miners_delight")
    originals = {}
    for entry in entries:
        path = root / entry["readable_file"]
        originals[path] = (path.stat().st_size, path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
    context = build_selection_adapter(root, entries, [selected_id])
    output = tmp_path / "pack-output"
    try:
        identity = pack_identity("矿工乐事 汉化包: v1")
        core_report = _run_core(context, output, identity)
        report = build_pack_report(
            context,
            core_report,
            pack_identity_info=identity,
            zip_path=output / identity["zip_filename"],
            resource_pack_dir=output / "resource_pack",
        )
        write_pack_report(output, report)
    finally:
        context.cleanup()
    zip_path = output / "矿工乐事 汉化包 v1.zip"
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
        assert names == ["pack.mcmeta", "assets/miners_delight/lang/zh_cn.json"]
        assert not any("矿工乐事__zh_cn" in name for name in names)
        meta = json.loads(archive.read("pack.mcmeta"))
        assert meta["pack"]["description"] == "矿工乐事 汉化包: v1"
        assert meta["pack"]["pack_format"] == 15
        lang_payload = json.loads(archive.read("assets/miners_delight/lang/zh_cn.json"))
        assert lang_payload == {"item.miners_delight.hot_cocoa": "热可可 %s", "item.miners_delight.pot": "锅"}
        assert "assets/other_mod/lang/zh_cn.json" not in names
    assert report["pack_name"] == "矿工乐事 汉化包: v1"
    assert report["pack_format"] == 15
    assert report["summary"]["mods_packed"] == 1
    assert report["summary"]["successful_keys"] == 2
    assert len(report["selected_entries"]) == 1
    mapping = report["selected_entries"][0]
    assert mapping["source_readable_file"] == (root / "矿工乐事__zh_cn.json").resolve().as_posix()
    assert mapping["source_display_name"] == "矿工乐事"
    assert mapping["mod_id"] == "miners_delight"
    assert mapping["language"] == "zh_cn"
    assert mapping["adapted_file"] == "translated/miners_delight/zh_cn.json"
    assert mapping["pack_path"] == "assets/miners_delight/lang/zh_cn.json"
    assert mapping["key_count"] == 2
    assert mapping["status"] == "packed"
    assert [e["mod_id"] for e in report["unselected_entries"]] == ["other_mod"]
    assert len(report["disabled_entries"]) == 0
    assert report["json_validation"][0]["json_valid"] is True
    assert report["placeholder_consistency"]["consistent"] is True
    assert report["placeholder_consistency"]["compared_keys"] == 2
    assert report["missing_keys"] == [] and report["extra_keys"] == []
    assert report["zip_verification"]["valid"] is True
    assert report["zip_verification"]["all_selected_present"] is True
    assert report["zip_verification"]["description_matches_pack_name"] is True
    assert report["all_source_files_preserved"] is True
    assert all(item["sha256_unchanged"] and item["mtime_unchanged"] for item in report["source_files_preserved"])
    for path, (size, mtime_ns, sha) in originals.items():
        assert path.is_file()
        assert path.stat().st_size == size
        assert path.stat().st_mtime_ns == mtime_ns
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sha
    written = json.loads((output / "pack_report.json").read_text(encoding="utf-8"))
    assert written["selected_entries"][0]["pack_path"] == "assets/miners_delight/lang/zh_cn.json"
    assert written["all_source_files_preserved"] is True
    # Internal stage-2 files also untouched by GUI adaptation.
    assert (root / "translated" / "miners_delight" / "zh_cn.json").is_file()
    assert (root / "translated" / "other_mod" / "zh_cn.json").is_file()


def test_report_records_placeholder_mismatch_missing_and_extra_keys(tmp_path):
    root = tmp_path / "translation"
    keys = {"item.mod_x.a": "少了占位符", "item.mod_x.extra": "多出来的键"}
    override = {
        "target_language": "zh_cn",
        "summary": {"failed": 0},
        "results": [
            {
                "modid": "mod_x",
                "target_language": "zh_cn",
                "key": "item.mod_x.a",
                "source_text": "Value %s",
                "translated_text": "少了占位符",
                "status": "translated",
            },
            {
                "modid": "mod_x",
                "target_language": "zh_cn",
                "key": "item.mod_x.missing",
                "source_text": "Missing",
                "translated_text": "缺失",
                "status": "translated",
            },
        ],
    }
    fixture = _fixture(
        root,
        tmp_path,
        [{"modid": "mod_x", "display": "Mod X", "cn_name": "模组X", "keys": keys}],
        results_override=override,
    )
    entries = fixture["manifest"]["entries"]
    context = build_selection_adapter(root, entries, [entries[0]["file_id"]])
    try:
        output = tmp_path / "out"
        identity = pack_identity("")
        core = _run_core(context, output, identity)
        report = build_pack_report(
            context,
            core,
            pack_identity_info=identity,
            zip_path=output / identity["zip_filename"],
            resource_pack_dir=output / "resource_pack",
        )
    finally:
        context.cleanup()
    assert report["placeholder_consistency"]["consistent"] is False
    mismatch = report["placeholder_consistency"]["mismatches"][0]
    assert mismatch["key"] == "item.mod_x.a"
    assert mismatch["source_placeholders"] == ["%s"]
    assert mismatch["translated_placeholders"] == []
    assert report["missing_keys"] == [{"file_id": entries[0]["file_id"], "keys": ["item.mod_x.missing"]}]
    assert report["extra_keys"] == [{"file_id": entries[0]["file_id"], "keys": ["item.mod_x.extra"]}]
    assert report["key_checks"]["missing_key_count"] == 1
    assert report["key_checks"]["extra_key_count"] == 1
    assert report["zip_verification"]["valid"] is True


def test_pack_format_auto_mapping_and_unknown_version():
    assert map_mc_version_to_pack_format("1.20.1") == 15
    assert map_mc_version_to_pack_format("1.21.4") == 46
    assert map_mc_version_to_pack_format("1.21.8") == 64
    assert map_mc_version_to_pack_format("1.99.9") is None
    # The old default behaviour remains available when pack_description/zip are
    # omitted (no regression for the existing stage-4 CLI).
    assert FIXED_PACK_DESCRIPTION == "MC Lang Packer generated translation resource pack"
