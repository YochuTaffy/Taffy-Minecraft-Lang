"""Offline tests for strict local modId metadata resolution and scan fields."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from main import run_cli
from src.jar_scanner import scan_paths
from src.modid_resolver import (
    UNABLE_TO_CONFIRM_MESSAGE,
    inspect_jar_metadata,
    resolve_all_modids,
)


def _latest_scan_report(output: Path) -> dict:
    return json.loads((output / "scan_report.json").read_text(encoding="utf-8"))


def test_mods_toml_top_level_mods_not_dependencies(jar_factory):
    jar = jar_factory(
        "miners.jar",
        {
            "META-INF/mods.toml": (
                'modLoader="javafml"\n'
                "[[mods]]\n"
                'modId="miners_delight"\n'
                'displayName="Miner\'s Delight"\n'
                'version="1.4.5"\n'
                'authors="Sammy"\n'
                "[[dependencies.miners_delight]]\n"
                'modId="forge"\n'
                "[[dependencies.miners_delight]]\n"
                'modId="farmersdelight"\n'
            ),
            "assets/miners_delight/lang/en_us.json": json.dumps({"a": "A"}),
        },
    )
    inspection = inspect_jar_metadata(jar)
    assert inspection.modid == "miners_delight"
    assert inspection.source == "META-INF/mods.toml"
    assert inspection.confidence == 1.0
    assert [item["modid"] for item in inspection.candidates] == ["miners_delight"]
    assert inspection.candidates[0]["selected"] is True
    assert "forge" not in [item["modid"] for item in inspection.candidates]
    assert "farmersdelight" not in [item["modid"] for item in inspection.candidates]
    assert set(inspection.clues.dependency_ids) == {"forge", "farmersdelight"}
    assert "forge" in inspection.clues.loaders


@pytest.mark.parametrize(
    ("filename", "payload", "expected_source"),
    [
        (
            "META-INF/neoforge.mods.toml",
            'modLoader="javafml"\n[[mods]]\nmodId="neomod"\ndisplayName="Neo Mod"\n',
            "META-INF/neoforge.mods.toml",
        ),
        (
            "fabric.mod.json",
            json.dumps({"schemaVersion": 1, "id": "fabricmod", "name": "Fabric Mod"}),
            "fabric.mod.json",
        ),
        (
            "mcmod.info",
            json.dumps([{"modid": "mcmodid", "name": "MC Mod"}]),
            "mcmod.info",
        ),
        (
            "META-INF/MANIFEST.MF",
            "Manifest-Version: 1.0\nModId: manifestmod\n",
            "META-INF/MANIFEST.MF",
        ),
    ],
)
def test_standard_metadata_sources(jar_factory, filename, payload, expected_source):
    jar = jar_factory(
        "source.jar",
        {filename: payload, "assets/x/lang/en_us.json": json.dumps({"a": "A"})},
    )
    inspection = inspect_jar_metadata(jar)
    expected_id = {
        "META-INF/neoforge.mods.toml": "neomod",
        "fabric.mod.json": "fabricmod",
        "mcmod.info": "mcmodid",
        "META-INF/MANIFEST.MF": "manifestmod",
    }[filename]
    assert inspection.modid == expected_id
    assert inspection.source == expected_source
    assert inspection.confidence == (
        0.75 if expected_source == "META-INF/MANIFEST.MF" else 1.0
    )
    assert inspection.candidates[0]["selected"] is True


def test_mcmod_info_uses_lowercase_modid_and_multiple_candidates(jar_factory):
    jar = jar_factory(
        "mcmods.jar",
        {
            "mcmod.info": json.dumps(
                [
                    {"modid": "alpha_mod", "name": "Alpha", "modId": "wrong"},
                    {"modId": "only_upper"},
                    {"modid": "beta_mod", "name": "Beta"},
                ]
            ),
            "assets/alpha_mod/lang/en_us.json": json.dumps({"a": "A"}),
        },
    )
    inspection = inspect_jar_metadata(jar)
    assert inspection.modid is None
    assert inspection.confidence == 0.0
    assert inspection.needs_confirmation is True
    assert [item["modid"] for item in inspection.candidates] == [
        "alpha_mod",
        "beta_mod",
    ]
    assert all(item["selected"] is False for item in inspection.candidates)
    assert all(item["source"] == "mcmod.info" for item in inspection.candidates)


def test_multiple_mods_tables_conflict_requires_user_selection(jar_factory):
    jar = jar_factory(
        "conflict.jar",
        {
            "META-INF/mods.toml": (
                '[[mods]]\nmodId="first_mod"\ndisplayName="First"\n'
                '[[mods]]\nmodId="second_mod"\ndisplayName="Second"\n'
            ),
            "assets/first_mod/lang/en_us.json": json.dumps({"a": "A"}),
            "assets/second_mod/lang/en_us.json": json.dumps({"b": "B"}),
        },
    )
    inspection = inspect_jar_metadata(jar)
    assert inspection.modid is None
    assert inspection.confidence == 0.0
    assert inspection.needs_confirmation is True
    assert [item["modid"] for item in inspection.candidates] == [
        "first_mod",
        "second_mod",
    ]
    assert all(item["selected"] is False for item in inspection.candidates)
    assert any(
        warning["code"] == "MODID_CONFLICT" for warning in inspection.warnings
    )
    report = scan_paths([jar], auto_modid=True)
    record = report["jars"][0]
    assert record["modid"] is None
    assert record["modid_source"] == "none"
    assert record["modid_confidence"] == 0.0
    assert all(
        item["selected"] is False for item in record["modid_candidates"]
    )


def test_game_manifest_implementation_title_is_not_modid(jar_factory):
    jar = jar_factory(
        "manifest-title.jar",
        {
            "META-INF/MANIFEST.MF": (
                "Manifest-Version: 1.0\n"
                "Specification-Title: Miner's Delight\n"
                "Implementation-Title: miners_delight\n"
                "Implementation-Vendor: Sammy Semicolon\n"
            ),
        },
    )
    inspection = inspect_jar_metadata(jar)
    assert inspection.modid is None
    assert inspection.candidates == []
    codes = [item["code"] for item in inspection.warnings]
    assert "MANIFEST_TITLE_NOT_MODID" in codes
    assert any(
        "Implementation-Title" in item["message"] for item in inspection.warnings
    )


def test_manifest_explicit_modid_and_generic_value_confirmation(jar_factory):
    explicit = jar_factory(
        "explicit.jar",
        {"META-INF/MANIFEST.MF": "Manifest-Version: 1.0\nX-ModId: explicitmod\n"},
    )
    inspection = inspect_jar_metadata(explicit)
    assert inspection.modid == "explicitmod"
    assert inspection.source == "META-INF/MANIFEST.MF"
    assert inspection.confidence == 0.75

    # A generic title value may only be used when another metadata clue
    # corroborates it; a lone Implementation-Title never creates an ID.
    generic = jar_factory(
        "generic.jar",
        {
            "META-INF/MANIFEST.MF": (
                "Manifest-Version: 1.0\n"
                "Specification-Title: Confirmed Mod\n"
                "Implementation-Title: confirmed_mod\n"
            )
        },
    )
    generic_result = inspect_jar_metadata(generic)
    assert generic_result.modid in (None, "confirmed_mod")
    if generic_result.modid is not None:
        assert generic_result.source == "META-INF/MANIFEST.MF"
        assert generic_result.confidence == 0.75


def test_nested_jars_are_recorded_but_never_expanded(tmp_path, jar_factory):
    inner = tmp_path / "inner_mod.jar"
    with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "META-INF/mods.toml", '[[mods]]\nmodId="inner_mod"\n'
        )
        archive.writestr(
            "assets/inner_mod/lang/en_us.json", json.dumps({"inner": "INNER"})
        )
    jar = jar_factory(
        "outer.jar",
        {
            "META-INF/mods.toml": (
                '[[mods]]\nmodId="outer_mod"\ndisplayName="Outer"\n'
                '[[dependencies.outer_mod]]\nmodId="forge"\n'
            ),
            "META-INF/jarjar/inner.jar": inner.read_bytes(),
            "assets/outer_mod/lang/en_us.json": json.dumps({"outer": "OUTER"}),
        },
    )
    report = scan_paths([jar], auto_modid=True)
    record = report["jars"][0]
    assert record["modid"] == "outer_mod"
    assert record["modid_source"] == "META-INF/mods.toml"
    assert record["nested_jars"] == [
        {
            "entry_path": "META-INF/jarjar/inner.jar",
            "size": inner.stat().st_size,
            "parsed": False,
            "reason": "nested_jar_not_expanded",
        }
    ]
    # Only the parent JAR is a scan input; inner_mod is never discovered.
    assert [item["path"] for item in report["language_files"]] == [
        "assets/outer_mod/lang/en_us.json"
    ]
    assert all(jar["modid"] != "inner_mod" for jar in report["jars"])


def test_scan_cli_auto_modid_fields_and_confirmation_exit(jar_factory, tmp_path):
    jar = jar_factory(
        "miners_delight-1.20.1-1.4.5-backport.jar",
        {
            "META-INF/mods.toml": (
                '[[mods]]\nmodId="miners_delight"\ndisplayName="Miner\'s Delight"\n'
                'version="1.4.5"\nauthors="Sammy"\n'
                '[[dependencies.miners_delight]]\nmodId="forge"\n'
            ),
            "META-INF/MANIFEST.MF": (
                "Manifest-Version: 1.0\nSpecification-Title: Miner's Delight\n"
                "Implementation-Title: miners_delight\n"
            ),
            "assets/miners_delight/lang/en_us.json": json.dumps({"a": "A"}),
        },
    )
    out = tmp_path / "scan-out"
    assert (
        run_cli(
            [
                "scan",
                str(jar),
                "--output",
                str(out),
                "--auto-modid",
                "--mc-version",
                "1.20.1",
            ]
        )
        == 0
    )
    report = _latest_scan_report(out)
    record = report["jars"][0]
    assert record["modid"] == "miners_delight"
    assert record["modid_source"] == "META-INF/mods.toml"
    assert record["modid_confidence"] == 1.0
    assert record["modid_candidates"] == [
        {
            "modid": "miners_delight",
            "source": "META-INF/mods.toml",
            "confidence": 1.0,
            "display_name": "Miner's Delight",
            "selected": True,
        }
    ]
    assert record["modid_search_query"] is None
    assert record["modid_search_results"] == []
    assert record["modid_download_path"] is None
    assert record["nested_jars"] == []
    assert all(
        set(item) == {"code", "message"}
        for item in record["modid_resolution_warnings"]
    )
    assert any(
        item["code"] == "MANIFEST_TITLE_NOT_MODID"
        for item in record["modid_resolution_warnings"]
    )

    conflict = jar_factory(
        "conflict.jar",
        {
            "META-INF/mods.toml": (
                '[[mods]]\nmodId="one_mod"\n[[mods]]\nmodId="two_mod"\n'
            ),
        },
    )
    conflict_out = tmp_path / "conflict-out"
    assert (
        run_cli(
            [
                "scan",
                str(conflict),
                "--output",
                str(conflict_out),
                "--auto-modid",
                "--mc-version",
                "1.20.1",
            ]
        )
        == 3
    )
    conflict_report = _latest_scan_report(conflict_out)
    assert conflict_report["jars"][0]["modid"] is None
    assert conflict_report["jars"][0]["modid_confidence"] == 0.0


def test_user_selection_marks_only_chosen_candidate(jar_factory, tmp_path):
    jar = jar_factory(
        "conflict.jar",
        {
            "META-INF/mods.toml": (
                '[[mods]]\nmodId="one_mod"\ndisplayName="One"\n'
                '[[mods]]\nmodId="two_mod"\ndisplayName="Two"\n'
            ),
            "assets/one_mod/lang/en_us.json": json.dumps({"a": "A"}),
            "assets/two_mod/lang/en_us.json": json.dumps({"b": "B"}),
        },
    )
    out = tmp_path / "out"
    assert (
        run_cli(
            [
                "scan",
                str(jar),
                "--output",
                str(out),
                "--auto-modid",
                "--mc-version",
                "1.20.1",
            ]
        )
        == 3
    )
    report = _latest_scan_report(out)
    record = report["jars"][0]
    candidates = record["modid_candidates"]
    chosen = dict(candidates[1])
    selection_file = tmp_path / "selection.json"
    selection_file.write_text(
        json.dumps(
            {
                "version": 1,
                "selections": [
                    {
                        "jar": record["path"],
                        "chosen": chosen,
                        "candidates": candidates,
                        "nested_jars": record["nested_jars"],
                        "modid_resolution_warnings": record[
                            "modid_resolution_warnings"
                        ],
                        "modid_search_query": record["modid_search_query"],
                        "modid_search_results": record["modid_search_results"],
                        "modid_download_path": record["modid_download_path"],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert (
        run_cli(
            [
                "scan",
                str(jar),
                "--output",
                str(out),
                "--auto-modid",
                "--mc-version",
                "1.20.1",
                "--modid-selection",
                str(selection_file),
            ]
        )
        == 0
    )
    final = _latest_scan_report(out)
    final_record = final["jars"][0]
    assert final_record["modid"] == "two_mod"
    assert final_record["modid_source"] == "META-INF/mods.toml"
    assert final_record["modid_confidence"] == 1.0
    assert [(item["modid"], item["selected"]) for item in final_record["modid_candidates"]] == [
        ("one_mod", False),
        ("two_mod", True),
    ]
    assert all(item["modid"] == "two_mod" for item in final["language_files"])


def test_scan_without_auto_modid_keeps_legacy_fields(jar_factory):
    jar = jar_factory(
        "legacy-example.jar",
        {"assets/legacy_mod/lang/en_us.json": json.dumps({"a": "A"})},
    )
    report = scan_paths([jar])
    record = report["jars"][0]
    assert record["modid_source"] == "path"
    assert "modid_candidates" not in record


def test_resolution_warnings_not_copied_into_pack_warnings(jar_factory, tmp_path):
    jar = jar_factory(
        "warnmod.jar",
        {
            "META-INF/mods.toml": (
                '[[mods]]\nmodId="warnmod"\ndisplayName="Warn Mod"\nversion="1.0.0"\n'
            ),
            "META-INF/MANIFEST.MF": (
                "Manifest-Version: 1.0\nImplementation-Title: warnmod\n"
            ),
            "assets/warnmod/lang/en_us.json": json.dumps({"greeting": "Hello"}),
        },
    )
    scan_out = tmp_path / "scan"
    trans_out = tmp_path / "translate"
    pack_out = tmp_path / "pack"
    assert (
        run_cli(
            [
                "scan",
                str(jar),
                "--output",
                str(scan_out),
                "--auto-modid",
                "--mc-version",
                "1.20.1",
            ]
        )
        == 0
    )
    assert (
        run_cli(
            [
                "translate",
                str(scan_out / "scan_report.json"),
                "--output",
                str(trans_out),
                "--backend",
                "mock",
            ]
        )
        == 0
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans_out),
                "--output",
                str(pack_out),
                "--mc-version",
                "1.20.1",
            ]
        )
        == 0
    )
    pack_report = json.loads(
        (pack_out / "pack_report.json").read_text(encoding="utf-8")
    )
    assert not any(
        isinstance(item, dict)
        and item.get("code") in {"MANIFEST_TITLE_NOT_MODID", "MODID_CONFLICT"}
        for item in pack_report.get("warnings", [])
    )
    assert "modid_resolution_warnings" not in json.dumps(pack_report)
