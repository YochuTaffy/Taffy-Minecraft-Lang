"""Offline tests for stage-4 resource-pack generation and ZIP packaging."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from main import run_cli
from src import resource_pack_builder as rpb
from src.resource_pack_builder import (
    CANONICAL_ERROR_CODE_MAP,
    FIXED_PACK_DESCRIPTION,
    PackCommandError,
    ResourcePackOptions,
    _report_relative_path,
    canonicalize_error_code,
    map_mc_version_to_pack_format,
    pack_mcmeta_bytes,
    resolve_pack_format,
    run_pack_command,
    validate_zip_archive,
)


@pytest.fixture(autouse=True)
def _work_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Make report paths simple and deterministic relative to tmp_path."""

    monkeypatch.chdir(tmp_path)


def _entry(
    key: str,
    *,
    modid: str = "example_mod",
    source_text: str = "Hello",
    translated_text: str | None = "你好",
    status: str = "translated",
    fmt: str = "json",
    target_language: str = "zh_cn",
    validation: dict[str, Any] | None = None,
    error_code: str | None = None,
    source_path: str | None = None,
    jar: str | None = None,
    skip_reason: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "modid": modid,
        "source_language": "en_us",
        "target_language": target_language,
        "jar": jar or "",
        "source_path": source_path
        or f"assets/{modid}/lang/en_us.{fmt}",
        "target_path": f"assets/{modid}/lang/{target_language}.{fmt}",
        "format": fmt,
        "key": key,
        "source_text": source_text,
        "translated_text": translated_text,
        "status": status,
        "cache_hit": False,
        "validation": validation
        if validation is not None
        else {"passed": True, "errors": [], "warnings": []},
    }
    if error_code is not None:
        result["error_code"] = error_code
    if skip_reason is not None:
        result["skip_reason"] = skip_reason
    result.update(extra)
    return result


def _failed_validation(
    code: str = "placeholder_missing", message: str = "validation failed"
) -> dict[str, Any]:
    return {
        "passed": False,
        "errors": [{"code": code, "message": message}],
        "warnings": [],
    }


def _write_translation(
    tmp_path: Path,
    results: list[dict[str, Any]] | None,
    drafts: dict[tuple[str, str, str], str | bytes] | None = None,
    *,
    target_language: str = "zh_cn",
) -> Path:
    trans = tmp_path / "trans"
    (trans / "translated").mkdir(parents=True, exist_ok=True)
    if results is not None:
        payload = {
            "version": 1,
            "source_language": "en_us",
            "target_language": target_language,
            "model_name": "mock-model",
            "prompt_version": "mock-prompt",
            "summary": {},
            "results": results,
        }
        (trans / "translation_results.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    for (modid, language, fmt), content in (drafts or {}).items():
        path = trans / "translated" / modid / f"{language}.{fmt}"
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            page = path
            page.write_text(content, encoding="utf-8", newline="")
        else:
            path.write_bytes(content)
    return trans


def _report(out: Path) -> dict[str, Any]:
    return json.loads((out / "pack_report.json").read_text(encoding="utf-8"))


def _failures(out: Path) -> list[dict[str, Any]]:
    path = out / "pack_failures.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def _reviews(out: Path) -> list[dict[str, Any]]:
    path = out / "pack_review_items.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Basic directory / format generation
# ---------------------------------------------------------------------------


def test_json_draft_generates_standard_pack_directory(tmp_path, capsys):
    results = [
        _entry("block.alpha", source_text="Alpha", translated_text="方块甲"),
        _entry("block.beta", source_text="Beta", translated_text="方块乙"),
    ]
    draft = json.dumps(
        {"block.alpha": "方块甲", "block.beta": "方块乙"},
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): draft}
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--mc-version", "1.20.1"]) == 0

    out = tmp_path / "out"
    assert (out / "resource_pack" / "pack.mcmeta").is_file()
    json_path = out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    assert json_path.read_text(encoding="utf-8") == draft
    meta = json.loads((out / "resource_pack" / "pack.mcmeta").read_text(encoding="utf-8"))
    assert meta == {
        "pack": {
            "pack_format": 15,
            "description": FIXED_PACK_DESCRIPTION,
        }
    }
    meta_raw = (out / "resource_pack" / "pack.mcmeta").read_text(encoding="utf-8")
    assert "2026" not in meta_raw and "何" not in meta_raw and "mc-lang-packer" not in meta_raw

    report = _report(out)
    assert report["target_language"] == "zh_cn"
    assert report["mc_version"] == "1.20.1"
    assert report["pack_format"] == 15
    assert report["summary"]["mods_total"] == 1
    assert report["summary"]["mods_packed"] == 1
    assert report["summary"]["files_written"] == 1
    assert report["summary"]["successful_keys"] == 2
    mod = report["mods"][0]
    assert mod["status"] == "packed"
    assert mod["json_files"] == ["assets/example_mod/lang/zh_cn.json"]
    support = mod["format_support"][0]
    assert support["format"] == "json"
    assert support["path"] == "assets/example_mod/lang/zh_cn.json"
    assert support["supported_loaders"] == [
        "vanilla_minecraft",
        "fabric",
        "neoforge",
        "forge_1_13_plus",
    ]
    assert report["zip_sha256"] == _sha256(out / "mc-lang-pack.zip")
    assert report["zip_size_bytes"] == (out / "mc-lang-pack.zip").stat().st_size
    assert report["warnings"] == []
    assert report["errors"] == []
    assert "ZIP SHA-256" in (out / "pack_summary.md").read_text(encoding="utf-8")


def test_lang_draft_generates_standard_pack_and_preserves_layout(tmp_path):
    results = [
        _entry(
            "item.alpha",
            source_text="Alpha sword",
            translated_text="[ZH_CN] 阿尔法剑",
            fmt="lang",
        ),
        _entry(
            "item.beta",
            source_text="Line\\nNext",
            translated_text="[ZH_CN] 行\\n下",
            fmt="lang",
        ),
    ]
    draft_bytes = (
        b"# Header comment\r\n"
        b"\r\n"
        b"item.alpha=[ZH_CN] \xe9\x98\xbf\xe5\xb0\x94\xe6\xb3\x95\xe5\x89\x91\r\n"
        b"# Section\r\n"
        b"item.beta=[ZH_CN] \xe8\xa1\x8c\\n\xe4\xb8\x8b\r\n"
    )
    trans = _write_translation(
        tmp_path, results, {("lang_mod", "zh_cn", "lang"): draft_bytes}
    )
    # The results belong to example_mod; rewrite to lang_mod consistently.
    for result in results:
        result["modid"] = "lang_mod"
        result["source_path"] = "assets/lang_mod/lang/en_us.lang"
        result["target_path"] = "assets/lang_mod/lang/zh_cn.lang"
    payload = json.loads((trans / "translation_results.json").read_text(encoding="utf-8"))
    payload["results"] = results
    (trans / "translation_results.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    draft_path = trans / "translated" / "lang_mod" / "zh_cn.lang"
    draft_path.parent.mkdir(parents=True, exist_ok=True)
    draft_path.write_bytes(draft_bytes)
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0

    lang_path = (
        tmp_path / "out" / "resource_pack" / "assets" / "lang_mod" / "lang" / "zh_cn.lang"
    )
    assert lang_path.read_bytes() == draft_bytes
    mod = _report(tmp_path / "out")["mods"][0]
    assert mod["lang_files"] == ["assets/lang_mod/lang/zh_cn.lang"]
    assert mod["format_support"][0]["format"] == "lang"
    assert mod["format_support"][0]["supported_loaders"] == [
        "forge_1_12_x_or_older",
        "other_loaders_explicitly_using_lang",
    ]


def test_json_and_lang_drafts_coexist_without_overwriting_each_other(tmp_path):
    results = [
        _entry(
            "key.same",
            source_text="Hello",
            translated_text="JSON 译文",
            fmt="json",
            modid="both_mod",
        ),
        _entry(
            "key.same",
            source_text="Hello",
            translated_text="Lang 译文",
            fmt="lang",
            modid="both_mod",
        ),
    ]
    drafts = {
        ("both_mod", "zh_cn", "json"): json.dumps(
            {"key.same": "JSON 译文"}, ensure_ascii=False, indent=2
        )
        + "\n",
        ("both_mod", "zh_cn", "lang"): "# keep\nkey.same=Lang 译文\n",
    }
    trans = _write_translation(tmp_path, results, drafts)
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0

    out = tmp_path / "out"
    base = out / "resource_pack" / "assets" / "both_mod" / "lang"
    assert json.loads((base / "zh_cn.json").read_text(encoding="utf-8")) == {
        "key.same": "JSON 译文"
    }
    assert (base / "zh_cn.lang").read_text(encoding="utf-8") == "# keep\nkey.same=Lang 译文\n"
    report = _report(out)
    mod = report["mods"][0]
    assert mod["json_files"] == ["assets/both_mod/lang/zh_cn.json"]
    assert mod["lang_files"] == ["assets/both_mod/lang/zh_cn.lang"]
    assert [item["format"] for item in mod["format_support"]] == ["json", "lang"]
    assert mod["successful_keys"] == 2
    assert mod["duplicate_keys"] == []
    assert report["summary"]["files_written"] == 2


def test_draft_only_input_infers_target_language(tmp_path):
    trans = _write_translation(
        tmp_path,
        None,
        {
            ("example_mod", "zh_cn", "json"): json.dumps(
                {"greeting": "你好", "farewell": "再见"}, ensure_ascii=False, indent=2
            )
            + "\n"
        },
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    report = _report(tmp_path / "out")
    assert report["target_language"] == "zh_cn"
    assert report["summary"]["mods_packed"] == 1
    assert report["summary"]["successful_keys"] == 2
    assert (
        tmp_path / "out" / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    ).is_file()


def test_multiple_modids_in_one_reproducible_zip(tmp_path):
    results = [
        _entry("a.one", source_text="One", translated_text="一", modid="alpha_mod"),
        _entry("b.two", source_text="Two", translated_text="二", modid="beta_mod"),
    ]
    drafts = {
        ("alpha_mod", "zh_cn", "json"): '{\n  "a.one": "一"\n}\n',
        ("beta_mod", "zh_cn", "json"): '{\n  "b.two": "二"\n}\n',
    }
    trans = _write_translation(tmp_path, results, drafts)
    for output in ("out-a", "out-b"):
        assert (
            run_cli(["pack", str(trans), "--output", output, "--pack-format", "15"]) == 0
        )
    zip_a = tmp_path / "out-a" / "mc-lang-pack.zip"
    zip_b = tmp_path / "out-b" / "mc-lang-pack.zip"
    assert zip_a.read_bytes() == zip_b.read_bytes()
    report = _report(tmp_path / "out-a")
    assert report["zip_sha256"] == _sha256(zip_a)
    assert report["zip_size_bytes"] == zip_a.stat().st_size
    with zipfile.ZipFile(zip_a) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert names[0] == "pack.mcmeta"
        assert set(names) == {
            "pack.mcmeta",
            "assets/alpha_mod/lang/zh_cn.json",
            "assets/beta_mod/lang/zh_cn.json",
        }
        assert not any(name.startswith("resource_pack/") for name in names)
        for info in archive.infolist():
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
            assert (info.external_attr >> 16) & 0o777 == 0o644
            assert info.compress_type == zipfile.ZIP_DEFLATED
        assert json.loads(archive.read("assets/alpha_mod/lang/zh_cn.json")) == {
            "a.one": "一"
        }
        assert json.loads(archive.read("assets/beta_mod/lang/zh_cn.json")) == {
            "b.two": "二"
        }
    assert len(report["mods"]) == 2
    assert report["summary"]["mods_packed"] == 2
    validated = validate_zip_archive(
        zip_a,
        expected_files=set(n for n in names),
        target_language="zh_cn",
        pack_format=15,
    )
    assert validated["entry_count"] == 3
    assert validated["sha256"] == report["zip_sha256"]


def test_mcmeta_description_is_fixed_across_runs(tmp_path):
    trans = _write_translation(
        tmp_path,
        [_entry("k", source_text="Hello", translated_text="你好")],
        {("example_mod", "zh_cn", "json"): '{"k":"你好"}\n'},
    )
    assert run_cli(["pack", str(trans), "--output", "one", "--pack-format", "15"]) == 0
    assert run_cli(["pack", str(trans), "--output", "two", "--pack-format", "15"]) == 0
    one = (tmp_path / "one" / "resource_pack" / "pack.mcmeta").read_bytes()
    two = (tmp_path / "two" / "resource_pack" / "pack.mcmeta").read_bytes()
    assert one == two == pack_mcmeta_bytes(15)
    text = one.decode("utf-8")
    assert FIXED_PACK_DESCRIPTION in text
    assert "generated_at" not in text and str(tmp_path) not in text


def test_archive_is_rebuilt_from_results_and_original_jar_when_draft_missing(tmp_path, jar_factory):
    jar = jar_factory(
        "source.jar",
        {
            "META-INF/mods.toml": 'modId="jar_mod"\n',
            "assets/jar_mod/lang/en_us.json": json.dumps(
                {"first": "First text", "second": "Second text"}, ensure_ascii=False
            ),
        },
    )
    results = [
        _entry("first", source_text="First text", translated_text="第一段", modid="jar_mod", jar=str(jar)),
        _entry("second", source_text="Second text", translated_text="第二段", modid="jar_mod", jar=str(jar)),
    ]
    trans = _write_translation(tmp_path, results)
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    output = (
        tmp_path / "out" / "resource_pack" / "assets" / "jar_mod" / "lang" / "zh_cn.json"
    )
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data == {"first": "第一段", "second": "第二段"}
    assert list(data) == ["first", "second"]
    assert _report(tmp_path / "out")["warnings"] == []


def test_archive_is_rebuilt_from_lang_source_with_comments_and_crlf(tmp_path, jar_factory):
    lang = (
        "# Source header\r\n"
        "\r\n"
        "item.a=Alpha item\r\n"
        "# Between\r\n"
        "item.b=Beta item\r\n"
        "item.empty=\r\n"
    )
    jar = jar_factory(
        "lang-source.jar",
        {
            "META-INF/mods.toml": 'modId="lang_source_mod"\n',
            "assets/lang_source_mod/lang/en_us.lang": lang.encode("utf-8"),
        },
    )
    results = [
        _entry("item.a", source_text="Alpha item", translated_text="甲物品", fmt="lang", modid="lang_source_mod", jar=str(jar)),
        _entry("item.b", source_text="Beta item", translated_text="乙物品", fmt="lang", modid="lang_source_mod", jar=str(jar)),
        _entry("item.empty", source_text="", translated_text=None, fmt="lang", modid="lang_source_mod", jar=str(jar), status="skipped", skip_reason="empty_value", validation={"passed": True, "errors": [], "warnings": []}),
    ]
    trans = _write_translation(tmp_path, results)
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    output = (
        tmp_path / "out" / "resource_pack" / "assets" / "lang_source_mod" / "lang" / "zh_cn.lang"
    ).read_bytes()
    assert output == "# Source header\r\n\r\nitem.a=甲物品\r\n# Between\r\nitem.b=乙物品\r\n".encode("utf-8")


def test_unknown_key_is_excluded_using_original_jar(tmp_path, jar_factory):
    jar = jar_factory(
        "keys.jar",
        {
            "META-INF/mods.toml": 'modId="keys_mod"\n',
            "assets/keys_mod/lang/en_us.json": '{"real.key": "Real"}\n',
        },
    )
    results = [
        _entry("real.key", source_text="Real", translated_text="真实", modid="keys_mod", jar=str(jar)),
        _entry("ghost.key", source_text="Ghost", translated_text="幽灵", modid="keys_mod", jar=str(jar)),
    ]
    draft = '{"real.key": "真实", "ghost.key": "幽灵"}\n'
    trans = _write_translation(
        tmp_path, results, {("keys_mod", "zh_cn", "json"): draft}
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    output = (
        tmp_path / "out" / "resource_pack" / "assets" / "keys_mod" / "lang" / "zh_cn.json"
    ).read_text(encoding="utf-8")
    assert json.loads(output) == {"real.key": "真实"}
    failures = _failures(tmp_path / "out")
    assert [(item["language_key"], item["error_code"]) for item in failures] == [
        ("ghost.key", "unknown_key")
    ]


# ---------------------------------------------------------------------------
# Success filtering, failures, review items and mismatch handling
# ---------------------------------------------------------------------------


def test_success_filter_and_all_required_failure_codes(tmp_path):
    results = [
        _entry("k.good", source_text="Good", translated_text="好的"),
        _entry(
            "k.skip",
            source_text="",
            translated_text=None,
            status="skipped",
            skip_reason="empty_value",
        ),
        _entry(
            "k.empty",
            source_text="Empty",
            translated_text="",
            status="failed",
            validation=_failed_validation("empty_translation", "empty translation"),
            error_code="empty_translation",
        ),
        _entry(
            "k.placeholder",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
        _entry(
            "k.color",
            source_text="Red §c",
            translated_text="红",
            status="failed",
            validation=_failed_validation("color_code_missing", "missing color code"),
            error_code="validation_failed",
        ),
        _entry(
            "k.escape",
            source_text="Line\\nNext",
            translated_text="行\\n下",
            status="failed",
            validation=_failed_validation("escape_sequence_mismatch", "escape differs"),
            error_code="validation_failed",
        ),
        _entry(
            "k.invalid",
            source_text='Say "hi"',
            translated_text="说",
            status="failed",
            validation=_failed_validation("invalid_json_string", "invalid JSON string"),
            error_code="validation_failed",
        ),
        _entry(
            "k.untranslated",
            source_text="Same",
            translated_text="Same",
            validation={
                "passed": True,
                "errors": [],
                "warnings": [
                    {"code": "untranslated_text", "message": "identical to source"}
                ],
            },
        ),
        _entry(
            "k.truncated",
            source_text="Long text",
            translated_text="部分",
            status="failed",
            error_code="truncated",
        ),
        _entry(
            "k.emptyjson",
            source_text="JSON",
            translated_text="",
            status="failed",
            validation=_failed_validation("empty_translation", "empty JSON content"),
            error_code="empty_json_content",
        ),
        _entry(
            "k.budget",
            source_text="Budget",
            translated_text=None,
            status="failed",
            error_code="budget_exceeded",
        ),
        _entry(
            "k.params",
            source_text="Parameters",
            translated_text=None,
            status="failed",
            error_code="invalid_parameters",
        ),
        _entry(
            "k.auth",
            source_text="Auth",
            translated_text=None,
            status="failed",
            error_code="authentication_failed",
        ),
        _entry(
            "k.balance",
            source_text="Balance",
            translated_text=None,
            status="failed",
            error_code="insufficient_balance",
        ),
        _entry(
            "k.payload",
            source_text="Payload",
            translated_text=None,
            status="failed",
            error_code="payload_too_large",
        ),
    ]
    # No draft file: this test isolates result-only filtering and the original
    # stage-2/3 failure-code mapping.  With a draft present, validation failures
    # whose draft value is also invalid are reported as draft_and_result_invalid
    # (covered by the patch tests below).
    trans = _write_translation(tmp_path, results)
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    output = (
        out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    ).read_text(encoding="utf-8")
    assert json.loads(output) == {"k.good": "好的"}
    report = _report(out)
    mod = report["mods"][0]
    assert mod["successful_keys"] == 1
    assert mod["skipped_keys"] == 1
    assert mod["failed_keys"] == 13
    assert report["summary"]["successful_keys"] == 1
    assert report["summary"]["skipped_keys"] == 1
    assert report["summary"]["failed_keys"] == 13
    assert report["summary"]["review_items"] == 4

    failures = _failures(out)
    codes = {item["error_code"] for item in failures}
    assert {
        "empty_translation",
        "placeholder_mismatch",
        "color_code_mismatch",
        "escape_error",
        "invalid_json",
        "untranslated",
        "truncated",
        "empty_json_content",
        "budget_exceeded",
        "invalid_parameters",
        "authentication_failed",
        "insufficient_balance",
        "payload_too_large",
        "empty_value",
    }.issubset(codes)
    # No failed or skipped language entry leaked into assets/.
    assert "k.good" in json.loads(output)
    for forbidden_key in (
        "k.skip",
        "k.empty",
        "k.placeholder",
        "k.color",
        "k.escape",
        "k.invalid",
        "k.untranslated",
        "k.truncated",
        "k.emptyjson",
        "k.budget",
        "k.params",
        "k.auth",
        "k.balance",
        "k.payload",
    ):
        assert forbidden_key not in json.loads(output)

    reviews = _reviews(out)
    assert {item["error_code"] for item in reviews} == {
        "placeholder_mismatch",
        "color_code_mismatch",
        "escape_error",
        "untranslated",
    }
    assert all(item["language_key"] != "k.empty" for item in reviews)
    expected_fields = {
        "modid",
        "language_key",
        "source_file",
        "target_file",
        "error_code",
        "source_text",
        "attempted_translation",
        "message",
    }
    for item in reviews:
        assert set(item) == expected_fields
        assert item["source_file"] == "assets/example_mod/lang/en_us.json"
        assert item["target_file"] == "assets/example_mod/lang/zh_cn.json"
        assert item["attempted_translation"]
    assert all("\\" not in item["source_file"] for item in failures)
    assert all(not str(item["source_file"]).startswith(("/", "C:")) for item in failures)


def test_review_file_is_absent_without_include_failed(tmp_path):
    results = [
        _entry("k.good", source_text="Good", translated_text="好的"),
        _entry(
            "k.bad",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
    ]
    trans = _write_translation(tmp_path, results)
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    assert not (out / "pack_review_items.json").exists()
    assert (out / "pack_failures.json").exists()
    assert _failures(out)[0]["error_code"] == "placeholder_mismatch"


def test_untranslated_equality_without_warning_is_excluded(tmp_path):
    results = [
        _entry("k.same", source_text="Sword", translated_text="Sword"),
        _entry("k.good", source_text="Good", translated_text="好的"),
    ]
    trans = _write_translation(tmp_path, results)
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    output = json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    )
    assert output == {"k.good": "好的"}
    failures = _failures(out)
    assert [(item["language_key"], item["error_code"]) for item in failures] == [
        ("k.same", "untranslated")
    ]
    reviews = _reviews(out)
    assert [(item["language_key"], item["error_code"]) for item in reviews] == [
        ("k.same", "untranslated")
    ]


def test_draft_result_mismatch_value_missing_and_extra(tmp_path):
    results = [
        _entry("k.changed", source_text="One", translated_text="结果一"),
        _entry("k.missing", source_text="Two", translated_text="结果二"),
        _entry(
            "k.failed",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
    ]
    draft = {
        "k.changed": "草稿一",
        "k.failed": "Hi %s",
        "extra.key": "幽灵",
    }
    trans = _write_translation(
        tmp_path,
        results,
        {
            ("example_mod", "zh_cn", "json"): json.dumps(
                draft, ensure_ascii=False, indent=2
            )
            + "\n"
        },
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    output = json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    )
    assert output == {"k.changed": "草稿一", "k.missing": "结果二"}
    report = _report(out)
    mismatches = report["draft_result_mismatches"]
    assert {
        (item["key"], item["difference_type"]) for item in mismatches
    } == {
        ("k.changed", "value_mismatch"),
        ("k.missing", "missing_in_draft"),
        ("extra.key", "extra_in_draft"),
    }
    for item in mismatches:
        assert item["code"] == "draft_result_mismatch"
        assert item["modid"] == "example_mod"
        assert item["language"] == "zh_cn"
        assert item["key"]
        assert item["difference_type"]
    assert any(item["code"] == "draft_result_mismatch" for item in report["warnings"])
    assert any(item["code"] == "draft_result_mismatch" for item in report["mods"][0]["warnings"])
    assert report["mods"][0]["failed_keys"] == 1
    assert _failures(out)[0]["language_key"] == "k.failed"


def test_duplicate_key_overwritten_and_unresolved_conflict(tmp_path):
    results = [
        _entry("k.same", source_text="Same", translated_text="相同", source_path="assets/dup_mod/lang/a.json", modid="dup_mod"),
        _entry("k.same", source_text="Same", translated_text="相同", source_path="assets/dup_mod/lang/b.json", modid="dup_mod"),
        _entry("k.conflict", source_text="Conflict", translated_text="冲突甲", source_path="assets/dup_mod/lang/a.json", modid="dup_mod"),
        _entry("k.conflict", source_text="Conflict", translated_text="冲突乙", source_path="assets/dup_mod/lang/b.json", modid="dup_mod"),
        _entry("k.only", source_text="Only", translated_text="唯一", source_path="assets/dup_mod/lang/a.json", modid="dup_mod"),
    ]
    trans = _write_translation(tmp_path, results)
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    output = json.loads(
        (
            out / "resource_pack" / "assets" / "dup_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    )
    assert output == {"k.same": "相同", "k.only": "唯一"}
    mod = _report(out)["mods"][0]
    records = {item["key"]: item for item in mod["duplicate_keys"]}
    assert records["k.same"]["code"] == "duplicate_key_overwritten"
    assert records["k.same"]["source_files"] == [
        "assets/dup_mod/lang/a.json",
        "assets/dup_mod/lang/b.json",
    ]
    assert records["k.same"]["selected_source_file"] == "assets/dup_mod/lang/b.json"
    assert records["k.conflict"]["code"] == "duplicate_key_conflict"
    assert "selected_source_file" not in records["k.conflict"]
    assert "k.conflict" not in output
    failures = _failures(out)
    assert [(item["language_key"], item["error_code"]) for item in failures] == [
        ("k.conflict", "duplicate_key_conflict")
    ]
    assert mod["successful_keys"] == 2
    assert mod["failed_keys"] == 1
    assert _report(out)["summary"]["duplicate_keys"] == 2


def test_formal_draft_resolves_duplicate_key_conflict(tmp_path):
    results = [
        _entry("k.x", source_text="Hello", translated_text="结果甲", source_path="assets/dup_mod/lang/a.json", modid="dup_mod"),
        _entry("k.x", source_text="Hello", translated_text="结果乙", source_path="assets/dup_mod/lang/b.json", modid="dup_mod"),
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {("dup_mod", "zh_cn", "json"): '{\n  "k.x": "草稿统一"\n}\n'},
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    output = json.loads(
        (
            out / "resource_pack" / "assets" / "dup_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    )
    assert output == {"k.x": "草稿统一"}
    report = _report(out)
    records = report["mods"][0]["duplicate_keys"]
    assert len(records) == 1
    assert records[0]["code"] == "duplicate_key_overwritten"
    assert records[0]["selected_source_file"] == "assets/dup_mod/lang/b.json"
    assert report["mods"][0]["failed_keys"] == 0
    assert report["mods"][0]["successful_keys"] == 1


def test_json_raw_layout_order_indent_escapes_and_crlf_preserved(tmp_path):
    results = [
        _entry("k.one", source_text="One", translated_text="你好"),
        _entry("k.two", source_text="Two", translated_text="世界"),
    ]
    draft = b'{\r\n    "k.one": "\\u4f60\\u597d",\r\n    "k.two": "\xe4\xb8\x96\xe7\x95\x8c"\r\n}\r\n'
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): draft}
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    output = (
        tmp_path / "out" / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    ).read_bytes()
    assert output == draft


def test_json_rebuild_after_filtering_keeps_indent_crlf_and_order(tmp_path):
    results = [
        _entry("k.one", source_text="One", translated_text="一"),
        _entry(
            "k.bad",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
        _entry("k.two", source_text="Two", translated_text="二"),
    ]
    draft = (
        '{\r\n'
        '    "k.one": "一",\r\n'
        '    "k.bad": "你好",\r\n'
        '    "k.two": "二"\r\n'
        '}\r\n'
    )
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): draft}
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    output = (
        tmp_path / "out" / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    ).read_bytes()
    assert output == b'{\r\n    "k.one": "\xe4\xb8\x80",\r\n    "k.two": "\xe4\xba\x8c"\r\n}\r\n'


def test_lang_filtering_preserves_comments_blanks_order_and_escapes(tmp_path):
    results = [
        _entry("k.a", source_text="Alpha", translated_text="甲", fmt="lang"),
        _entry(
            "k.bad",
            source_text="Hi %s",
            translated_text="你好",
            fmt="lang",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
        _entry("k.b", source_text="Line\\nNext", translated_text="行\\n下", fmt="lang"),
    ]
    draft = (
        "# top\r\n"
        "\r\n"
        "k.a=旧甲\r\n"
        "k.a=甲\r\n"
        "k.bad=你好\r\n"
        "# keep me\r\n"
        "k.b=行\\n下\r\n"
        "stray line without equals\r\n"
    )
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "lang"): draft}
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    output = (
        tmp_path / "out" / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.lang"
    ).read_bytes()
    assert output == "# top\r\n\r\nk.a=甲\r\n# keep me\r\nk.b=行\\n下\r\n".encode("utf-8")


# ---------------------------------------------------------------------------
# Output protection, backups, clean output, dry-run, no-zip and filtering
# ---------------------------------------------------------------------------


def test_existing_target_file_is_skipped_by_default(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "好的"}\n'},
    )
    out = tmp_path / "out"
    target = out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    target.parent.mkdir(parents=True)
    old = '{"old": "旧资源"}\n'
    target.write_text(old, encoding="utf-8")
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--no-zip",
            ]
        )
        == 0
    )
    assert target.read_text(encoding="utf-8") == old
    report = _report(out)
    assert report["summary"]["files_skipped"] == 1
    assert report["summary"]["files_written"] == 0
    assert report["summary"]["files_backed_up"] == 0
    assert report["summary"]["mods_packed"] == 1
    assert report["mods"][0]["warnings"][0]["code"] == "existing_target_skipped"
    assert any(item["code"] == "existing_target_skipped" for item in report["warnings"])
    assert not (out / "backups").exists()
    assert not (out / "mc-lang-pack.zip").exists()
    assert json.loads((out / "resource_pack" / "pack.mcmeta").read_text(encoding="utf-8"))[
        "pack"
    ]["pack_format"] == 15


def test_overwrite_output_backs_up_language_and_mcmeta(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="新译文")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "新译文"}\n'},
    )
    out = tmp_path / "out"
    pack_dir = out / "resource_pack"
    target = pack_dir / "assets" / "example_mod" / "lang" / "zh_cn.json"
    target.parent.mkdir(parents=True)
    old_json = '{"k.good": "旧译文"}\n'
    old_meta = pack_mcmeta_bytes(1)
    target.write_text(old_json, encoding="utf-8")
    (pack_dir / "pack.mcmeta").write_bytes(old_meta)
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--no-zip",
                "--overwrite-output",
            ]
        )
        == 0
    )
    report = _report(out)
    assert report["summary"]["files_written"] == 1
    assert report["summary"]["files_skipped"] == 0
    assert report["summary"]["files_backed_up"] == 2
    assert report["mods"][0]["warnings"] == []
    assert report["backup_dir"] is not None
    backup_root = Path(report["backup_dir"])
    assert backup_root.is_dir()
    backed_language = backup_root / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    backed_meta = backup_root / "resource_pack" / "pack.mcmeta"
    assert backed_language.read_text(encoding="utf-8") == old_json
    assert backed_meta.read_bytes() == old_meta
    assert json.loads(target.read_text(encoding="utf-8")) == {"k.good": "新译文"}
    assert (pack_dir / "pack.mcmeta").read_bytes() == pack_mcmeta_bytes(15)
    assert {item["kind"] for item in report["backups"]} == {"language", "pack_mcmeta"}
    assert report["zip_sha256"] is None


def test_overwrite_zip_backs_up_old_zip_and_rebuilds_it(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "好的"}\n'},
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    zip_path = out / "mc-lang-pack.zip"
    old_zip = zip_path.read_bytes()
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--overwrite-zip",
            ]
        )
        == 0
    )
    report = _report(out)
    assert report["summary"]["files_skipped"] == 1
    assert report["summary"]["files_written"] == 0
    assert report["summary"]["files_backed_up"] == 1
    assert report["zip_backed_up"] is True
    assert report["backup_dir"] is not None
    backup_root = Path(report["backup_dir"])
    backup_zip = backup_root / "mc-lang-pack.zip"
    assert backup_zip.read_bytes() == old_zip
    assert zip_path.read_bytes() == old_zip
    assert any(item["kind"] == "zip" for item in report["backups"])
    assert report["zip_sha256"] == _sha256(zip_path)


def test_existing_zip_without_overwrite_fails_with_hint(tmp_path, capsys):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "好的"}\n'},
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    before_zip = (out / "mc-lang-pack.zip").read_bytes()
    before_target = (
        out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    ).read_bytes()
    capsys.readouterr()
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 1
    captured = capsys.readouterr()
    assert "--overwrite-zip" in captured.err
    assert "PACK_ZIP_EXISTS" in captured.err
    assert (out / "mc-lang-pack.zip").read_bytes() == before_zip
    assert (
        out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    ).read_bytes() == before_target


def test_clean_output_rebuilds_and_keeps_unrelated_files(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "好的"}\n'},
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    old_zip = (out / "mc-lang-pack.zip").read_bytes()
    target = out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
    target.write_text("OLD CORRUPT", encoding="utf-8")
    note = out / "user_note.txt"
    note.write_text("do not delete", encoding="utf-8")
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--clean-output",
            ]
        )
        == 0
    )
    report = _report(out)
    assert note.read_text(encoding="utf-8") == "do not delete"
    assert json.loads(target.read_text(encoding="utf-8")) == {"k.good": "好的"}
    assert (out / "mc-lang-pack.zip").read_bytes() == old_zip
    assert report["summary"]["files_written"] == 1
    assert report["summary"]["files_backed_up"] == 0
    assert report["backup_dir"] is None
    assert "mc-lang-pack.zip" in report["cleanup_deleted"]
    assert "resource_pack/assets/example_mod/lang/zh_cn.json" in report["cleanup_deleted"]
    assert "resource_pack/pack.mcmeta" in report["cleanup_deleted"]
    assert not (out / "backups").exists()
    assert "clean-output" in (out / "pack_summary.md").read_text(encoding="utf-8") or "cleanup" in (
        out / "pack_summary.md"
    ).read_text(encoding="utf-8").lower()


def test_clean_output_refuses_non_tool_directory(tmp_path, capsys):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "好的"}\n'},
    )
    out = tmp_path / "out"
    pack_dir = out / "resource_pack"
    pack_dir.mkdir(parents=True)
    sentinel = pack_dir / "keep.txt"
    sentinel.write_text("user data", encoding="utf-8")
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--clean-output",
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "PACK_CLEAN_REFUSED" in captured.err
    assert sentinel.read_text(encoding="utf-8") == "user data"
    assert not (out / "pack_report.json").exists()
    assert not (out / "mc-lang-pack.zip").exists()


def test_dry_run_writes_nothing(tmp_path, capsys):
    results = [
        _entry("k.good", source_text="Good", translated_text="好的"),
        _entry(
            "k.bad",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good":"好的","k.bad":"你好"}\n'},
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--mc-version",
                "1.20.1",
                "--include-failed",
                "--dry-run",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "Dry run" in captured.out
    assert "Planned actions" in captured.out
    assert "CREATE" in captured.out
    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "out" / "pack_report.json").exists()
    assert not (tmp_path / "out" / "mc-lang-pack.zip").exists()


def test_dry_run_plans_overwrite_and_backup_without_touching_files(tmp_path, capsys):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "好的"}\n'},
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    snapshot = {
        path: path.read_bytes()
        for path in out.rglob("*")
        if path.is_file()
    }
    capsys.readouterr()
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--overwrite-output",
                "--overwrite-zip",
                "--dry-run",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "OVERWRITE (backup first)" in captured.out
    assert "Planned backups" in captured.out
    assert "BACKUP:" in captured.out
    assert not (out / "backups").exists()
    assert {
        path: path.read_bytes()
        for path in out.rglob("*")
        if path.is_file()
    } == snapshot


def test_clean_output_dry_run_does_not_delete(tmp_path, capsys):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "好的"}\n'},
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    before = {
        path: path.read_bytes() for path in out.rglob("*") if path.is_file()
    }
    capsys.readouterr()
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--clean-output",
                "--dry-run",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "DELETE (clean-output)" in captured.out
    assert {
        path: path.read_bytes() for path in out.rglob("*") if path.is_file()
    } == before


def test_no_zip_generates_directory_only(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "好的"}\n'},
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--no-zip",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    assert (out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json").is_file()
    assert not (out / "mc-lang-pack.zip").exists()
    report = _report(out)
    assert report["zip_path"] is None
    assert report["zip_sha256"] is None
    assert report["zip_size_bytes"] == 0
    assert report["summary"]["files_written"] == 1


def test_modid_filter_packs_only_selected_mods(tmp_path):
    results = [
        _entry("alpha.key", source_text="Alpha", translated_text="甲", modid="alpha_mod"),
        _entry("beta.key", source_text="Beta", translated_text="乙", modid="beta_mod"),
    ]
    drafts = {
        ("alpha_mod", "zh_cn", "json"): '{"alpha.key":"甲"}\n',
        ("beta_mod", "zh_cn", "json"): '{"beta.key":"乙"}\n',
    }
    trans = _write_translation(tmp_path, results, drafts)
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--modid",
                "beta_mod",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    report = _report(out)
    assert [mod["modid"] for mod in report["mods"]] == ["beta_mod"]
    assert report["summary"]["mods_total"] == 1
    assert not (
        out / "resource_pack" / "assets" / "alpha_mod" / "lang" / "zh_cn.json"
    ).exists()
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert archive.namelist() == [
            "pack.mcmeta",
            "assets/beta_mod/lang/zh_cn.json",
        ]
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "missing-out",
                "--pack-format",
                "15",
                "--modid",
                "does_not_exist",
            ]
        )
        == 1
    )
    missing_report = _report(tmp_path / "missing-out")
    assert missing_report["summary"]["mods_packed"] == 0
    assert missing_report["mods"][0]["status"] == "no_successful_entries"
    assert not (tmp_path / "missing-out" / "resource_pack").exists()


def test_target_language_selects_matching_results(tmp_path):
    results = [
        _entry("k.good", source_text="Good", translated_text="好的", target_language="zh_cn"),
        _entry("k.good", source_text="Good", translated_text="良い", target_language="ja_jp"),
    ]
    drafts = {
        ("example_mod", "zh_cn", "json"): '{"k.good":"好的"}\n',
        ("example_mod", "ja_jp", "json"): '{"k.good":"良い"}\n',
    }
    trans = _write_translation(tmp_path, results, drafts, target_language="mixed")
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--target-language",
                "ja_jp",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    path = out / "resource_pack" / "assets" / "example_mod" / "lang" / "ja_jp.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"k.good": "良い"}
    report = _report(out)
    assert report["target_language"] == "ja_jp"
    assert report["target_language"] and report["mods"][0]["json_files"] == [
        "assets/example_mod/lang/ja_jp.json"
    ]
    assert not any(item["code"] == "target_language_override" for item in report["warnings"])


def test_target_language_override_relabels_when_results_only_have_other_language(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good":"好的"}\n'},
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--target-language",
                "ja_jp",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    assert json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "ja_jp.json"
        ).read_text(encoding="utf-8")
    ) == {"k.good": "好的"}
    report = _report(out)
    assert report["target_language"] == "ja_jp"
    assert any(item["code"] == "target_language_override" for item in report["warnings"])


# ---------------------------------------------------------------------------
# Pack formats, version mapping, exit codes, path handling and ZIP security
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1.20", 15),
        ("1.20.1", 15),
        ("1.20.2", 18),
        ("1.20.3", 22),
        ("1.20.4", 22),
        ("1.20.5", 32),
        ("1.20.6", 32),
        ("1.21", 34),
        ("1.21.1", 34),
        ("1.21.2", 42),
        ("1.21.3", 42),
        ("1.21.4", 46),
        ("1.21.5", 55),
        ("1.21.6", 63),
        ("1.21.7", 64),
        ("1.21.8", 64),
    ],
)
def test_verified_mc_version_mapping(version, expected):
    assert map_mc_version_to_pack_format(version) == expected
    assert resolve_pack_format(version, None) == expected


def test_unknown_mc_versions_are_not_guessed():
    for version in ("1.19.4", "1.20.7", "1.21.9", "1.22", "1.20.1-pre1", "not-a-version"):
        assert map_mc_version_to_pack_format(version) is None
    with pytest.raises(PackCommandError) as exc:
        resolve_pack_format("1.21.9", None)
    assert exc.value.code == "PACK_FORMAT_UNKNOWN"
    assert "cannot determine resource pack format for Minecraft version 1.21.9" in str(exc.value)
    assert "Use --pack-format" in str(exc.value)


def test_cli_uses_version_mapping_and_explicit_pack_format_priority(tmp_path):
    results = [_entry("k", source_text="Hello", translated_text="你好")]
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): '{"k":"你好"}\n'}
    )
    assert run_cli(["pack", str(trans), "--output", "mapped", "--mc-version", "1.20.2"]) == 0
    mapped_report = _report(tmp_path / "mapped")
    assert mapped_report["pack_format"] == 18
    assert mapped_report["mc_version"] == "1.20.2"
    assert (
        json.loads(
            (tmp_path / "mapped" / "resource_pack" / "pack.mcmeta").read_text(encoding="utf-8")
        )["pack"]["pack_format"]
        == 18
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "explicit",
                "--mc-version",
                "1.20.2",
                "--pack-format",
                "15",
            ]
        )
        == 0
    )
    explicit_report = _report(tmp_path / "explicit")
    assert explicit_report["pack_format"] == 15
    assert explicit_report["mc_version"] == "1.20.2"
    assert (
        json.loads(
            (tmp_path / "explicit" / "resource_pack" / "pack.mcmeta").read_text(encoding="utf-8")
        )["pack"]["pack_format"]
        == 15
    )


def test_cli_unknown_or_missing_version_fails_with_pack_format_unknown(tmp_path, capsys):
    results = [_entry("k", source_text="Hello", translated_text="你好")]
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): '{"k":"你好"}\n'}
    )
    assert run_cli(["pack", str(trans), "--output", "unknown", "--mc-version", "1.19.4"]) == 1
    err = capsys.readouterr().err
    assert "PACK_FORMAT_UNKNOWN" in err
    assert "1.19.4" in err
    assert "Use --pack-format" in err
    assert not (tmp_path / "unknown").exists()
    assert run_cli(["pack", str(trans), "--output", "missing-version"]) == 1
    err = capsys.readouterr().err
    assert "PACK_FORMAT_UNKNOWN" in err
    assert not (tmp_path / "missing-version").exists()


def test_1_21_9_never_guessed_but_explicit_legacy_pack_format_is_allowed(tmp_path, capsys):
    results = [_entry("k", source_text="Hello", translated_text="你好")]
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): '{"k":"你好"}\n'}
    )
    assert run_cli(["pack", str(trans), "--output", "auto", "--mc-version", "1.21.9"]) == 1
    err = capsys.readouterr().err
    assert "PACK_FORMAT_UNKNOWN" in err
    assert "min_format" in err and "max_format" in err
    assert not (tmp_path / "auto").exists()
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "explicit",
                "--mc-version",
                "1.21.9",
                "--pack-format",
                "69",
            ]
        )
        == 0
    )
    out = tmp_path / "explicit"
    meta = json.loads(
        (out / "resource_pack" / "pack.mcmeta").read_text(encoding="utf-8")
    )
    assert meta["pack"] == {
        "pack_format": 69,
        "description": FIXED_PACK_DESCRIPTION,
    }
    assert "min_format" not in meta["pack"] and "max_format" not in meta["pack"]
    report = _report(out)
    assert report["pack_format"] == 69
    assert report["mc_version"] == "1.21.9"


def test_config_json_pack_format_is_never_read(tmp_path, capsys):
    results = [_entry("k", source_text="Hello", translated_text="你好")]
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): '{"k":"你好"}\n'}
    )
    (tmp_path / "config.json").write_text(
        json.dumps({"pack_format": 99, "translation": {"backend": "mock"}}),
        encoding="utf-8",
    )
    assert run_cli(["pack", str(trans), "--output", "no-format"]) == 1
    assert "PACK_FORMAT_UNKNOWN" in capsys.readouterr().err
    assert not (tmp_path / "no-format").exists()
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "from-version",
                "--mc-version",
                "1.20.1",
            ]
        )
        == 0
    )
    report = _report(tmp_path / "from-version")
    assert report["pack_format"] == 15
    meta = json.loads(
        (
            tmp_path / "from-version" / "resource_pack" / "pack.mcmeta"
        ).read_text(encoding="utf-8")
    )
    assert meta["pack"]["pack_format"] == 15


def test_all_modids_failed_exit_1_and_no_language_files(tmp_path):
    results = [
        _entry(
            "k.bad",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        )
    ]
    trans = _write_translation(tmp_path, results)
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 1
    )
    out = tmp_path / "out"
    assert not (out / "resource_pack").exists()
    assert not (out / "mc-lang-pack.zip").exists()
    report = _report(out)
    assert report["summary"]["mods_packed"] == 0
    assert report["summary"]["mods_failed"] == 1
    assert report["summary"]["successful_keys"] == 0
    assert report["mods"][0]["status"] == "no_successful_entries"
    assert report["mods"][0]["json_files"] == []
    assert report["mods"][0]["lang_files"] == []
    assert _failures(out)[0]["error_code"] == "placeholder_mismatch"
    assert _reviews(out)[0]["error_code"] == "placeholder_mismatch"
    assert report["errors"]
    assert report["zip_path"] is None


def test_partial_failure_exit_0_and_reports(tmp_path):
    results = [
        _entry("good.key", source_text="Good", translated_text="好的", modid="good_mod"),
        _entry(
            "bad.key",
            source_text="Bad",
            translated_text="",
            status="failed",
            validation=_failed_validation("empty_translation", "empty translation"),
            error_code="empty_translation",
            modid="bad_mod",
        ),
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {
            ("good_mod", "zh_cn", "json"): '{"good.key":"好的"}\n',
        },
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    report = _report(out)
    assert report["summary"]["mods_packed"] == 1
    assert report["summary"]["mods_failed"] == 1
    statuses = {mod["modid"]: mod["status"] for mod in report["mods"]}
    assert statuses == {"good_mod": "packed", "bad_mod": "no_successful_entries"}
    assert (out / "resource_pack" / "assets" / "good_mod" / "lang" / "zh_cn.json").is_file()
    assert not (out / "resource_pack" / "assets" / "bad_mod").exists()
    assert [(item["modid"], item["error_code"]) for item in _failures(out)] == [
        ("bad_mod", "empty_translation")
    ]
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert archive.namelist() == [
            "pack.mcmeta",
            "assets/good_mod/lang/zh_cn.json",
        ]


def test_invalid_input_directory_returns_1(tmp_path, capsys):
    assert run_cli(["pack", str(tmp_path / "not-there"), "--pack-format", "15"]) == 1
    err = capsys.readouterr().err
    assert "PACK_INPUT_INVALID" in err
    assert not (tmp_path / "out").exists()
    file_path = tmp_path / "not-a-dir.txt"
    file_path.write_text("x", encoding="utf-8")
    assert run_cli(["pack", str(file_path), "--pack-format", "15"]) == 1
    assert "PACK_INPUT_INVALID" in capsys.readouterr().err


def test_parameter_errors_return_2(tmp_path, capsys):
    results = [_entry("k", source_text="Hello", translated_text="你好")]
    trans = _write_translation(tmp_path, results)
    with pytest.raises(SystemExit) as exc:
        run_cli(["pack", str(trans), "--pack-format", "0"])
    assert exc.value.code == 2
    assert "must be > 0" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        run_cli(["pack", str(trans), "--not-a-real-option"])
    assert exc.value.code == 2
    capsys.readouterr()


def test_pack_cli_works_in_a_real_subprocess(tmp_path):
    results = [_entry("k", source_text="Hello", translated_text="你好")]
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): '{"k":"你好"}\n'}
    )
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    project_root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [
            sys.executable,
            str(project_root / "main.py"),
            "pack",
            str(trans),
            "--output",
            "out",
            "--pack-format",
            "15",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert completed.returncode == 0, completed.stderr
    assert "mc-lang-pack.zip" in completed.stdout
    assert (tmp_path / "out" / "resource_pack" / "pack.mcmeta").is_file()
    assert (tmp_path / "out" / "pack_report.json").is_file()


def test_original_jar_draft_cache_unchanged_and_excluded_from_zip(tmp_path, jar_factory):
    jar = jar_factory(
        "precious.jar",
        {
            "META-INF/mods.toml": 'modId="precious_mod"\n',
            "assets/precious_mod/lang/en_us.json": '{"precious.key": "Precious"}\n',
        },
    )
    results = [
        _entry(
            "precious.key",
            source_text="Precious",
            translated_text="珍贵",
            modid="precious_mod",
            jar=str(jar),
        )
    ]
    draft_text = '{"precious.key": "珍贵"}\n'
    trans = _write_translation(
        tmp_path,
        results,
        {("precious_mod", "zh_cn", "json"): draft_text},
    )
    secret = "sk-stage4-secret-token-do-not-leak"
    extra_files = {
        "translation_cache.json": json.dumps({"precious.key": secret}),
        "api_usage.json": json.dumps({"authorization": f"Bearer {secret}"}),
        "failed_translations.json": json.dumps(
            {"version": 1, "target_language": "zh_cn", "items": []}
        ),
        "translation_summary.md": "# old summary " + secret + "\n",
    }
    for name, content in extra_files.items():
        (trans / name).write_text(content, encoding="utf-8")
    draft_path = trans / "translated" / "precious_mod" / "zh_cn.json"
    monitored = [jar, draft_path, trans / "translation_results.json", *[
        trans / name for name in extra_files
    ]]
    before = {path: _sha256(path) for path in monitored}
    before_entries = sorted(p.name for p in jar.parent.iterdir())
    old_env = os.environ.get("DEEPSEEK_API_KEY")
    os.environ["DEEPSEEK_API_KEY"] = secret
    try:
        assert (
            run_cli(
                [
                    "pack",
                    str(trans),
                    "--output",
                    "out",
                    "--pack-format",
                    "15",
                    "--include-failed",
                ]
            )
            == 0
        )
    finally:
        if old_env is None:
            os.environ.pop("DEEPSEEK_API_KEY", None)
        else:
            os.environ["DEEPSEEK_API_KEY"] = old_env
    assert {path: _sha256(path) for path in monitored} == before
    assert sorted(p.name for p in jar.parent.iterdir()) == before_entries
    out = tmp_path / "out"
    zip_path = out / "mc-lang-pack.zip"
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
        assert names == ["pack.mcmeta", "assets/precious_mod/lang/zh_cn.json"]
        for name in names:
            assert secret.encode() not in archive.read(name)
            assert b"precious.jar" not in archive.read(name)
        assert all(not name.endswith(".jar") for name in names)
        assert "translation_cache.json" not in names
        assert "api_usage.json" not in names
        assert "failed_translations.json" not in names
        assert "pack_report.json" not in names
    for name in ("pack_report.json", "pack_summary.md", "pack_failures.json", "pack_review_items.json"):
        path = out / name
        if path.exists():
            assert secret not in path.read_text(encoding="utf-8")


def _write_zip(path: Path, entries: dict[str, bytes | str]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            # ZipInfo.__init__ normalizes backslashes on Windows; assign the
            # hostile name afterwards so the validator really sees it.
            info.filename = name
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)


@pytest.mark.parametrize(
    "extra_entries",
    [
        {"../evil.json": b"{}"},
        {"/absolute.json": b"{}"},
        {"C:/evil.json": b"{}"},
        {"assets/m/lang/zh_cn.json": b"{not json"},
        {"assets/m/lang/zh_cn.json": b'{"k": 1}'},
        {"assets/m/lang/zh_cn.json": b'[]'},
        {"assets/m/lang/zh_cn.lang": b"bad line without equals\n"},
        {"assets/m/lang/zh_cn.lang": b"=empty-key\n"},
        {"translation_cache.json": b"{}"},
        {"resource_pack/assets/m/lang/zh_cn.json": b"{}"},
        {"assets/m/lang/zh_cn.txt": b"text"},
        {"assets/m/lang/en_us.json": b"{}"},
    ],
)
def test_validate_zip_archive_rejects_unsafe_or_invalid_entries(tmp_path, extra_entries):
    path = tmp_path / "bad.zip"
    entries: dict[str, bytes | str] = {"pack.mcmeta": pack_mcmeta_bytes(15)}
    entries.update(extra_entries)
    _write_zip(path, entries)
    with pytest.raises(PackCommandError) as exc:
        validate_zip_archive(path, target_language="zh_cn", pack_format=15)
    assert exc.value.code == "PACK_ZIP_VALIDATION_FAILED"


def test_validate_zip_archive_rejects_missing_mcmeta_and_outer_directory(tmp_path):
    path = tmp_path / "no-meta.zip"
    _write_zip(path, {"assets/m/lang/zh_cn.json": b"{}"})
    with pytest.raises(PackCommandError) as exc:
        validate_zip_archive(path)
    assert exc.value.code == "PACK_ZIP_VALIDATION_FAILED"
    path2 = tmp_path / "outer.zip"
    _write_zip(
        path2,
        {"resource_pack/pack.mcmeta": pack_mcmeta_bytes(15)},
    )
    with pytest.raises(PackCommandError) as exc:
        validate_zip_archive(path2)
    assert exc.value.code == "PACK_ZIP_VALIDATION_FAILED"


def test_malicious_modid_cannot_create_zip_path_traversal(tmp_path):
    results = [
        _entry(
            "k",
            source_text="Hello",
            translated_text="你好",
            modid="../evil",
        )
    ]
    trans = _write_translation(tmp_path, results)
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    with zipfile.ZipFile(tmp_path / "out" / "mc-lang-pack.zip") as archive:
        names = archive.namelist()
        assert names
        for name in names:
            assert ".." not in name.replace(".._", "").split("/")
            assert not name.startswith("/")
            assert "\\" not in name
        assert all(name == "pack.mcmeta" or name.startswith("assets/") for name in names)


def test_report_paths_are_relative_to_cwd(tmp_path):
    results = [_entry("k", source_text="Hello", translated_text="你好")]
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): '{"k":"你好"}\n'}
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    report = _report(tmp_path / "out")
    assert report["input_dir"] == "trans"
    assert report["resource_pack_dir"] == "out/resource_pack"
    assert report["zip_path"] == "out/mc-lang-pack.zip"
    assert report["backup_dir"] is None
    for field in ("input_dir", "resource_pack_dir", "zip_path"):
        assert not report[field].startswith(("/", "C:", "D:"))
        assert "\\" not in report[field]
    raw = (tmp_path / "out" / "pack_report.json").read_text(encoding="utf-8")
    assert str(tmp_path).replace("\\", "/") not in raw
    assert not any(item["code"] == "absolute_path_used" for item in report["warnings"])


def test_report_absolute_path_used_warning(tmp_path, monkeypatch):
    results = [_entry("k", source_text="Hello", translated_text="你好")]
    trans = _write_translation(
        tmp_path, results, {("example_mod", "zh_cn", "json"): '{"k":"你好"}\n'}
    )
    real = rpb._report_relative_path

    def force_absolute(path, cwd=None):
        text, _used = real(path, cwd)
        return text, True

    monkeypatch.setattr(rpb, "_report_relative_path", force_absolute)
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    report = _report(tmp_path / "out")
    warning = next(item for item in report["warnings"] if item["code"] == "absolute_path_used")
    assert warning["fields"] == ["input_dir", "resource_pack_dir", "zip_path"]
    assert warning["message"] == (
        "Some report paths could not be represented relative to the current working directory."
    )


def test_report_relative_path_helper_handles_different_root(tmp_path):
    source = tmp_path / "same-root.txt"
    text, absolute = _report_relative_path(source, cwd=tmp_path)
    assert text == "same-root.txt" and absolute is False
    if os.name != "nt":
        pytest.skip("Windows drive-letter relative-path edge")
    absolute_text, used_absolute = _report_relative_path(
        source, cwd=Path("Z:/definitely-another-root")
    )
    assert used_absolute is True
    assert ":" in absolute_text and "\\" not in absolute_text


def test_pack_summary_contains_loader_priority_and_review_guidance(tmp_path):
    results = [
        _entry("k.good", source_text="Good", translated_text="好的"),
        _entry(
            "k.bad",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
        _entry(
            "k.empty",
            source_text="Empty",
            translated_text="",
            status="failed",
            validation=_failed_validation("empty_translation", "empty"),
            error_code="empty_translation",
        ),
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good":"草稿好","k.bad":"你好","k.empty":""}\n'},
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--mc-version",
                "1.20.1",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    report = _report(out)
    summary = (out / "pack_summary.md").read_text(encoding="utf-8")
    assert "`zh_cn`" in summary and "`1.20.1`" in summary and "`15`" in summary
    assert report["zip_path"] in summary and report["zip_sha256"] in summary
    assert "Forge 1.13+" in summary and "Forge 1.12.x" in summary
    assert "同时生成两种格式不会自动选择" in summary
    assert "empty_translation" in summary
    assert "pack_review_items.json" in summary
    assert "同时生成两种格式不会导致加载错误" in summary
    assert (
        "生成资源包后，请在 Minecraft 的“资源包”界面中将汉化资源包放在模组资源之上，通常拖到资源包列表顶部。"
        in summary
    )
    assert (
        "原版、Fabric、NeoForge 和 Forge 1.13+ 通常使用 `.json`；Forge 1.12.x 及更早版本使用 `.lang`。"
        in summary
    )
    assert "草稿与结果不一致" in summary or "draft_result_mismatch" in summary


# ---------------------------------------------------------------------------
# Stage-4 patch: canonical error codes, draft conflicts and fallback rules
# ---------------------------------------------------------------------------


def test_canonical_error_code_mapping_function_and_readme():
    assert CANONICAL_ERROR_CODE_MAP == {"empty_value": "empty_translation"}
    assert canonicalize_error_code("empty_value") == "empty_translation"
    assert canonicalize_error_code("empty_translation") == "empty_translation"
    assert canonicalize_error_code("placeholder_mismatch") == "placeholder_mismatch"
    assert canonicalize_error_code("draft_and_result_invalid") == "draft_and_result_invalid"
    readme = (
        Path(__file__).resolve().parents[1] / "README.md"
    ).read_text(encoding="utf-8")
    assert "empty_value" in readme
    assert "canonical_error_code" in readme
    assert "empty_translation" in readme
    assert "empty_value" in readme and "映射" in readme


def test_canonical_empty_value_preserved_with_mapping(tmp_path):
    results = [
        _entry(
            "k.empty",
            source_text="",
            translated_text=None,
            status="skipped",
            skip_reason="empty_value",
        )
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.empty": ""}\n'},
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 1
    )
    out = tmp_path / "out"
    failures = _failures(out)
    assert len(failures) == 1
    item = failures[0]
    assert item["error_code"] == "empty_value"
    assert item["canonical_error_code"] == "empty_translation"
    assert item["status"] == "skipped"
    assert not (out / "resource_pack").exists()
    assert not (out / "mc-lang-pack.zip").exists()
    reviews = _reviews(out)
    assert all(entry["language_key"] != "k.empty" for entry in reviews)
    review_payload = json.loads((out / "pack_review_items.json").read_text(encoding="utf-8"))
    assert review_payload["items"] == []
    assert all("canonical_error_code" not in entry for entry in review_payload["items"])


def test_canonical_error_code_always_present_and_same_for_other_codes(tmp_path):
    results = [
        _entry("k.good", source_text="Good", translated_text="好的"),
        _entry(
            "k.placeholder",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
        _entry(
            "k.color",
            source_text="Red §c",
            translated_text="红",
            status="failed",
            validation=_failed_validation("color_code_missing", "missing color code"),
            error_code="validation_failed",
        ),
        _entry(
            "k.invalid",
            source_text='Say "hi"',
            translated_text="说",
            status="failed",
            validation=_failed_validation("invalid_json_string", "invalid JSON string"),
            error_code="validation_failed",
        ),
        _entry(
            "k.auth",
            source_text="Auth",
            translated_text=None,
            status="failed",
            error_code="authentication_failed",
        ),
        _entry(
            "k.truncated",
            source_text="Long text",
            translated_text="部分",
            status="failed",
            error_code="truncated",
        ),
    ]
    trans = _write_translation(tmp_path, results)
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    failures = _failures(out)
    by_key = {item["language_key"]: item for item in failures}
    assert by_key["k.placeholder"]["error_code"] == "placeholder_mismatch"
    assert by_key["k.placeholder"]["canonical_error_code"] == "placeholder_mismatch"
    assert by_key["k.color"]["error_code"] == "color_code_mismatch"
    assert by_key["k.color"]["canonical_error_code"] == "color_code_mismatch"
    assert by_key["k.invalid"]["error_code"] == "invalid_json"
    assert by_key["k.invalid"]["canonical_error_code"] == "invalid_json"
    assert by_key["k.auth"]["canonical_error_code"] == "authentication_failed"
    assert by_key["k.truncated"]["canonical_error_code"] == "truncated"
    for item in failures:
        assert "canonical_error_code" in item
        if item["error_code"] != "empty_value":
            assert item["canonical_error_code"] == item["error_code"]
    review_payload = json.loads((out / "pack_review_items.json").read_text(encoding="utf-8"))
    for item in review_payload["items"]:
        assert "canonical_error_code" not in item
    assert {item["language_key"] for item in review_payload["items"]} == {
        "k.placeholder",
        "k.color",
    }


def test_empty_translation_not_in_review_or_json_lang_or_zip(tmp_path):
    results = [
        _entry("k.good", source_text="Good", translated_text="好的", modid="json_mod"),
        _entry(
            "k.empty",
            source_text="Empty",
            translated_text="",
            status="failed",
            validation=_failed_validation("empty_translation", "empty translation"),
            error_code="empty_translation",
            modid="json_mod",
        ),
        _entry("k.good", source_text="Good", translated_text="好的", fmt="lang", modid="lang_mod"),
        _entry(
            "k.empty",
            source_text="",
            translated_text=None,
            status="skipped",
            skip_reason="empty_value",
            fmt="lang",
            modid="lang_mod",
        ),
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {
            # Keep the empty-translation result key out of the draft so the
            # original empty_translation failure is preserved (with a draft
            # value present, an empty draft + empty result is both-invalid).
            ("json_mod", "zh_cn", "json"): '{"k.good":"好的"}\n',
            ("lang_mod", "zh_cn", "lang"): "k.good=好的\nk.empty=\n",
        },
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    assert json.loads(
        (
            out / "resource_pack" / "assets" / "json_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    ) == {"k.good": "好的"}
    assert (
        out / "resource_pack" / "assets" / "lang_mod" / "lang" / "zh_cn.lang"
    ).read_text(encoding="utf-8") == "k.good=好的\n"
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        names = archive.namelist()
        assert names == [
            "pack.mcmeta",
            "assets/json_mod/lang/zh_cn.json",
            "assets/lang_mod/lang/zh_cn.lang",
        ]
        for name in names[1:]:
            assert "k.empty" not in archive.read(name).decode("utf-8")
    failures = _failures(out)
    by_code = {item["error_code"]: item for item in failures}
    assert by_code["empty_translation"]["canonical_error_code"] == "empty_translation"
    assert by_code["empty_value"]["canonical_error_code"] == "empty_translation"
    assert _reviews(out) == []


def test_valid_draft_differs_selects_draft_with_full_conflict_fields(tmp_path):
    results = [
        _entry("k.diff", source_text="Hello", translated_text="结果译文"),
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.diff":"草稿译文"}\n'},
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    assert json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    ) == {"k.diff": "草稿译文"}
    report = _report(out)
    assert report["draft_result_mismatches"] == [
        {
            "code": "draft_result_mismatch",
            "type": "value_mismatch",
            "modid": "example_mod",
            "language": "zh_cn",
            "format": "json",
            "key": "k.diff",
            "selected_source": "draft",
            "selected_value": "草稿译文",
            "rejected_source": "translation_results",
            "rejected_value": "结果译文",
            "rejected_reason": "value_differs",
            "difference_type": "value_mismatch",
            "message": report["draft_result_mismatches"][0]["message"],
        }
    ]
    assert _failures(out) == []
    assert _reviews(out) == []
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert json.loads(archive.read("assets/example_mod/lang/zh_cn.json")) == {
            "k.diff": "草稿译文"
        }


def test_invalid_draft_empty_placeholder_color_escape_untranslated_fall_back(tmp_path):
    results = [
        _entry("k.empty", source_text="Empty", translated_text="结果空"),
        _entry("k.placeholder", source_text="Hi %s", translated_text="结果 %s"),
        _entry("k.color", source_text="Red §c", translated_text="结果 §c"),
        _entry("k.escape", source_text="Line\\nNext", translated_text="结果\\n下"),
        _entry("k.untranslated", source_text="Same", translated_text="结果原文"),
    ]
    draft = {
        "k.empty": "",
        "k.placeholder": "结果缺",
        "k.color": "结果色",
        "k.escape": "结果下",
        "k.untranslated": "Same",
    }
    trans = _write_translation(
        tmp_path,
        results,
        {
            ("example_mod", "zh_cn", "json"): json.dumps(
                draft, ensure_ascii=False, indent=2
            )
            + "\n"
        },
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    expected = {
        "k.empty": "结果空",
        "k.placeholder": "结果 %s",
        "k.color": "结果 §c",
        "k.escape": "结果\\n下",
        "k.untranslated": "结果原文",
    }
    output = json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    )
    assert output == expected
    report = _report(out)
    mismatches = {item["key"]: item for item in report["draft_result_mismatches"]}
    assert mismatches["k.empty"]["selected_source"] == "translation_results"
    assert mismatches["k.empty"]["selected_value"] == "结果空"
    assert mismatches["k.empty"]["rejected_source"] == "draft"
    assert mismatches["k.empty"]["rejected_value"] == ""
    assert mismatches["k.empty"]["rejected_reason"] == "empty_translation"
    expected_reasons = {
        "k.placeholder": "placeholder_mismatch",
        "k.color": "color_code_mismatch",
        "k.escape": "escape_error",
        "k.untranslated": "untranslated",
    }
    for key, reason in expected_reasons.items():
        item = mismatches[key]
        assert item["selected_source"] == "translation_results"
        assert item["selected_value"] == expected[key]
        assert item["rejected_source"] == "draft"
        assert item["rejected_value"] == draft[key]
        assert item["rejected_reason"] == reason
    assert _failures(out) == []
    assert _reviews(out) == []
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert json.loads(archive.read("assets/example_mod/lang/zh_cn.json")) == expected


def test_invalid_lang_draft_value_is_replaced_by_result_value(tmp_path):
    results = [
        _entry(
            "k.a",
            source_text="Hi %s",
            translated_text="结果 %s",
            fmt="lang",
        ),
        _entry(
            "k.keep",
            source_text="Keep",
            translated_text="保留",
            fmt="lang",
        ),
    ]
    draft = "# comment\nk.a=坏译\nk.keep=草稿保留\n"
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "lang"): draft},
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    output = (
        out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.lang"
    ).read_text(encoding="utf-8")
    assert output == "# comment\nk.a=结果 %s\nk.keep=草稿保留\n"
    assert "坏译" not in output
    report = _report(out)
    mismatches = {item["key"]: item for item in report["draft_result_mismatches"]}
    assert mismatches["k.a"]["selected_source"] == "translation_results"
    assert mismatches["k.a"]["rejected_reason"] == "placeholder_mismatch"
    assert mismatches["k.a"]["selected_value"] == "结果 %s"
    assert mismatches["k.keep"]["selected_source"] == "draft"
    assert mismatches["k.keep"]["rejected_reason"] == "value_differs"
    assert _failures(out) == []


def test_draft_file_invalid_json_falls_back_and_warns(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": '},
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    assert json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    ) == {"k.good": "好的"}
    report = _report(out)
    assert report["info"] == []
    assert report["warnings"] == [
        {
            "code": "draft_file_invalid",
            "modid": "example_mod",
            "language": "zh_cn",
            "path": "translated/example_mod/zh_cn.json",
            "error_code": "invalid_json",
            "action": "fallback_to_translation_results",
        }
    ]
    assert report["errors"] == []
    assert report["draft_result_mismatches"] == []
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert archive.namelist() == [
            "pack.mcmeta",
            "assets/example_mod/lang/zh_cn.json",
        ]
        assert json.loads(archive.read("assets/example_mod/lang/zh_cn.json")) == {
            "k.good": "好的"
        }


def test_missing_draft_file_is_info_only(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(tmp_path, results)
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    report = _report(out)
    assert report["info"] == [
        {
            "code": "draft_file_missing",
            "modid": "example_mod",
            "language": "zh_cn",
            "path": "translated/example_mod/zh_cn.json",
            "error_code": "draft_file_missing",
            "action": "fallback_to_translation_results",
        }
    ]
    assert report["warnings"] == []
    assert report["errors"] == []
    assert not any(
        item.get("code") == "draft_file_missing"
        for item in [*report["warnings"], *report["errors"]]
    )
    assert _failures(out) == []
    assert json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    ) == {"k.good": "好的"}


def test_corrupt_draft_and_invalid_result_no_bad_or_empty_output(tmp_path):
    results = [
        _entry("k.good", source_text="Good", translated_text="好的"),
        _entry(
            "k.bad",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good": "好的", "k.bad": '},
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    output = json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    )
    assert output == {"k.good": "好的"}
    failures = _failures(out)
    assert [(item["language_key"], item["error_code"]) for item in failures] == [
        ("k.bad", "placeholder_mismatch")
    ]
    assert _reviews(out) == [{"modid": "example_mod", "language_key": "k.bad", "source_file": "assets/example_mod/lang/en_us.json", "target_file": "assets/example_mod/lang/zh_cn.json", "error_code": "placeholder_mismatch", "source_text": "Hi %s", "attempted_translation": "你好", "message": "missing placeholder"}]
    report = _report(out)
    assert any(item["code"] == "draft_file_invalid" for item in report["warnings"])
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert archive.namelist() == [
            "pack.mcmeta",
            "assets/example_mod/lang/zh_cn.json",
        ]
        raw = archive.read("assets/example_mod/lang/zh_cn.json")
        assert b"k.bad" not in raw
        assert json.loads(raw) == {"k.good": "好的"}


def test_draft_and_result_both_invalid_becomes_single_failure(tmp_path):
    results = [
        _entry("k.good", source_text="Good", translated_text="好的"),
        _entry(
            "k.placeholder",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        ),
        _entry(
            "k.empty",
            source_text="Empty",
            translated_text="",
            status="failed",
            validation=_failed_validation("empty_translation", "empty translation"),
            error_code="empty_translation",
        ),
        _entry(
            "k.untranslated",
            source_text="Same",
            translated_text="Same",
            validation={
                "passed": True,
                "errors": [],
                "warnings": [{"code": "untranslated_text", "message": "identical"}],
            },
        ),
    ]
    draft = {
        "k.good": "好的",
        "k.placeholder": "缺占位",
        "k.empty": "",
        "k.untranslated": "Same",
    }
    trans = _write_translation(
        tmp_path,
        results,
        {
            ("example_mod", "zh_cn", "json"): json.dumps(
                draft, ensure_ascii=False, indent=2
            )
            + "\n"
        },
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    assert json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    ) == {"k.good": "好的"}
    failures = _failures(out)
    assert len(failures) == 3
    for item in failures:
        assert item["error_code"] == "draft_and_result_invalid"
        assert item["canonical_error_code"] == "draft_and_result_invalid"
        assert item["selected_source"] == "both_invalid"
        assert item["message"] == "草稿和结果中的译文均未通过校验"
        assert item["result_error_code"]
        assert item["draft_error_code"]
        assert "selected_value" not in item
    by_key = {item["language_key"]: item for item in failures}
    assert by_key["k.placeholder"]["result_error_code"] == "placeholder_mismatch"
    assert by_key["k.placeholder"]["draft_error_code"] == "placeholder_mismatch"
    assert by_key["k.empty"]["result_error_code"] == "empty_translation"
    assert by_key["k.empty"]["draft_error_code"] == "empty_translation"
    assert by_key["k.untranslated"]["result_error_code"] == "untranslated"
    assert by_key["k.untranslated"]["draft_error_code"] == "untranslated"
    assert _reviews(out) == []
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        raw = archive.read("assets/example_mod/lang/zh_cn.json")
        assert json.loads(raw) == {"k.good": "好的"}
        for bad in ("k.placeholder", "k.empty", "k.untranslated"):
            assert bad.encode() not in raw


def test_valid_draft_can_replace_invalid_result_value(tmp_path):
    results = [
        _entry(
            "k.fix",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
        )
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.fix":"修好了 %s"}\n'},
    )
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    out = tmp_path / "out"
    assert json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    ) == {"k.fix": "修好了 %s"}
    report = _report(out)
    mismatch = report["draft_result_mismatches"][0]
    assert mismatch["selected_source"] == "draft"
    assert mismatch["selected_value"] == "修好了 %s"
    assert mismatch["rejected_source"] == "translation_results"
    assert mismatch["rejected_value"] == "你好"
    assert mismatch["rejected_reason"] == "placeholder_mismatch"
    assert _failures(out) == []
    assert _reviews(out) == []


def test_wrong_target_language_draft_is_not_used(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="结果译文")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "en_us", "json"): '{"k.good":"English draft"}\n'},
        target_language="zh_cn",
    )
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    out = tmp_path / "out"
    output = json.loads(
        (
            out / "resource_pack" / "assets" / "example_mod" / "lang" / "zh_cn.json"
        ).read_text(encoding="utf-8")
    )
    assert output == {"k.good": "结果译文"}
    report = _report(out)
    assert report["info"] == [
        {
            "code": "draft_file_missing",
            "modid": "example_mod",
            "language": "zh_cn",
            "path": "translated/example_mod/zh_cn.json",
            "error_code": "draft_file_missing",
            "action": "fallback_to_translation_results",
        }
    ]
    assert report["warnings"] == []
    assert report["draft_result_mismatches"] == []


# ---------------------------------------------------------------------------
# Stage-4 patch: existing target files are validated as a whole
# ---------------------------------------------------------------------------


def _existing_target(out: Path, modid: str, fmt: str = "json") -> Path:
    path = out / "resource_pack" / "assets" / modid / "lang" / f"zh_cn.{fmt}"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_valid_existing_target_file_is_included_in_zip_unchanged(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good":"好的"}\n'},
    )
    out = tmp_path / "out"
    target = _existing_target(out, "example_mod")
    old = '{"old": "旧的有效译文"}\n'
    target.write_text(old, encoding="utf-8")
    before = (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target))
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    assert target.read_text(encoding="utf-8") == old
    assert (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target)) == before
    report = _report(out)
    assert report["summary"]["files_skipped"] == 1
    assert report["summary"]["files_written"] == 0
    assert report["summary"]["mods_packed"] == 1
    assert not any(item["code"] == "existing_file_invalid" for item in report["warnings"])
    assert any(item["code"] == "existing_target_skipped" for item in report["warnings"])
    assert _failures(out) == []
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert json.loads(archive.read("assets/example_mod/lang/zh_cn.json")) == {
            "old": "旧的有效译文"
        }


def test_corrupt_existing_json_excluded_untouched_and_reported(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good":"好的"}\n'},
    )
    out = tmp_path / "out"
    target = _existing_target(out, "example_mod")
    old = '{"k.good": }\n'
    target.write_text(old, encoding="utf-8")
    before = (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target))
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 1
    )
    assert target.read_text(encoding="utf-8") == old
    assert (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target)) == before
    assert not (out / "mc-lang-pack.zip").exists()
    assert not (out / "resource_pack" / "pack.mcmeta").exists()
    report = _report(out)
    assert report["summary"]["mods_packed"] == 0
    assert report["summary"]["mods_failed"] == 1
    assert report["summary"]["files_excluded"] == 1
    assert report["summary"]["excluded_keys"] == 1
    warning = next(item for item in report["warnings"] if item["code"] == "existing_file_invalid")
    assert warning["modid"] == "example_mod"
    assert warning["language"] == "zh_cn"
    assert warning["path"] == "assets/example_mod/lang/zh_cn.json"
    assert warning["error_code"] == "invalid_json"
    assert warning["invalid_keys"] == ["k.good"]
    assert warning["action"] == "excluded_from_zip"
    failures = _failures(out)
    assert [(item["language_key"], item["error_code"]) for item in failures] == [
        ("k.good", "invalid_json")
    ]
    assert _reviews(out) == []
    assert report["mods"][0]["status"] == "no_successful_entries"


def test_corrupt_existing_lang_excluded_untouched(tmp_path):
    results = [
        _entry(
            "k.good",
            source_text="Good",
            translated_text="好的",
            fmt="lang",
        )
    ]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "lang"): "k.good=好的\n"},
    )
    out = tmp_path / "out"
    target = _existing_target(out, "example_mod", "lang")
    old = "k.good=好\nbad line without equals\n"
    target.write_text(old, encoding="utf-8")
    before = (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target))
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
            ]
        )
        == 1
    )
    assert target.read_text(encoding="utf-8") == old
    assert (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target)) == before
    assert not (out / "mc-lang-pack.zip").exists()
    report = _report(out)
    warning = next(item for item in report["warnings"] if item["code"] == "existing_file_invalid")
    assert warning["error_code"] == "invalid_lang"
    assert warning["invalid_keys"] == ["k.good"]
    assert warning["action"] == "excluded_from_zip"
    assert report["summary"]["files_excluded"] == 1
    assert [(item["language_key"], item["error_code"]) for item in _failures(out)] == [
        ("k.good", "invalid_lang")
    ]


def test_existing_json_with_bad_values_is_excluded_as_a_whole(tmp_path):
    results = [
        _entry("k.placeholder", source_text="Hi %s", translated_text="结果 %s"),
        _entry("k.empty", source_text="Empty", translated_text="结果空"),
        _entry("k.untranslated", source_text="Same", translated_text="结果原文"),
        _entry("k.color", source_text="Red §c", translated_text="结果 §c"),
        _entry("k.good", source_text="Good", translated_text="好"),
    ]
    draft = {
        "k.placeholder": "结果 %s",
        "k.empty": "结果空",
        "k.untranslated": "结果原文",
        "k.color": "结果 §c",
        "k.good": "好",
    }
    trans = _write_translation(
        tmp_path,
        results,
        {
            ("example_mod", "zh_cn", "json"): json.dumps(
                draft, ensure_ascii=False, indent=2
            )
            + "\n"
        },
    )
    out = tmp_path / "out"
    target = _existing_target(out, "example_mod")
    old = json.dumps(
        {
            "k.placeholder": "缺占位",
            "k.empty": "",
            "k.untranslated": "Same",
            "k.color": "结果色",
            "k.good": "旧的好",
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    target.write_text(old, encoding="utf-8")
    before = (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target))
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 1
    )
    assert target.read_text(encoding="utf-8") == old
    assert (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target)) == before
    assert not (out / "mc-lang-pack.zip").exists()
    report = _report(out)
    warning = next(item for item in report["warnings"] if item["code"] == "existing_file_invalid")
    assert warning["error_code"] == "placeholder_mismatch"
    assert warning["invalid_keys"] == [
        "k.placeholder",
        "k.empty",
        "k.untranslated",
        "k.color",
    ]
    assert warning["key_errors"] == {
        "k.placeholder": "placeholder_mismatch",
        "k.empty": "empty_translation",
        "k.untranslated": "untranslated",
        "k.color": "color_code_mismatch",
    }
    assert warning["action"] == "excluded_from_zip"
    assert report["summary"]["files_excluded"] == 1
    assert report["summary"]["excluded_keys"] == 4
    failures = _failures(out)
    assert {item["language_key"]: item["error_code"] for item in failures} == {
        "k.placeholder": "placeholder_mismatch",
        "k.empty": "empty_translation",
        "k.untranslated": "untranslated",
        "k.color": "color_code_mismatch",
    }
    assert all(item["language_key"] != "k.good" for item in failures)
    # The syntactically valid good key in the existing file is not partially
    # salvaged: the entire file is excluded.
    assert report["mods"][0]["status"] == "no_successful_entries"
    assert report["mods"][0]["json_files"] == []
    assert _reviews(out) == []


def test_existing_lang_with_bad_values_is_excluded_as_a_whole(tmp_path):
    results = [
        _entry("k.a", source_text="Alpha", translated_text="甲", fmt="lang"),
        _entry("k.b", source_text="Beta", translated_text="乙", fmt="lang"),
        _entry("k.c", source_text="Gamma", translated_text="丙", fmt="lang"),
        _entry("k.d", source_text="Red §c", translated_text="红 §c", fmt="lang"),
    ]
    draft = "k.a=甲\nk.b=乙\nk.c=丙\nk.d=红 §c\n"
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "lang"): draft},
    )
    out = tmp_path / "out"
    target = _existing_target(out, "example_mod", "lang")
    old = "# existing comment\nk.a=甲\nk.b=Beta\nk.c=\nk.d=红\n"
    target.write_text(old, encoding="utf-8")
    before = (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target))
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 1
    assert target.read_text(encoding="utf-8") == old
    assert (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target)) == before
    assert not (out / "mc-lang-pack.zip").exists()
    report = _report(out)
    warning = next(item for item in report["warnings"] if item["code"] == "existing_file_invalid")
    assert warning["error_code"] == "untranslated"
    assert warning["invalid_keys"] == ["k.b", "k.c", "k.d"]
    assert warning["action"] == "excluded_from_zip"
    assert {item["language_key"]: item["error_code"] for item in _failures(out)} == {
        "k.b": "untranslated",
        "k.c": "empty_translation",
        "k.d": "color_code_mismatch",
    }
    assert report["summary"]["files_excluded"] == 1
    assert report["summary"]["excluded_keys"] == 3


def test_existing_duplicate_key_conflict_excluded(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good":"好"}\n'},
    )
    out = tmp_path / "out"
    target = _existing_target(out, "example_mod")
    old = '{"k.good": "好", "k.good": "坏"}\n'
    target.write_text(old, encoding="utf-8")
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 1
    assert target.read_text(encoding="utf-8") == old
    assert not (out / "mc-lang-pack.zip").exists()
    report = _report(out)
    warning = next(item for item in report["warnings"] if item["code"] == "existing_file_invalid")
    assert warning["error_code"] == "duplicate_key_conflict"
    assert warning["invalid_keys"] == ["k.good"]
    assert [(item["language_key"], item["error_code"]) for item in _failures(out)] == [
        ("k.good", "duplicate_key_conflict")
    ]


def test_overwrite_output_backs_up_corrupt_existing_and_rebuilds(tmp_path):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good":"好的"}\n'},
    )
    out = tmp_path / "out"
    target = _existing_target(out, "example_mod")
    old = '{"k.good": }\n'
    target.write_bytes(old.encode("utf-8"))
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--overwrite-output",
            ]
        )
        == 0
    )
    report = _report(out)
    warning = next(item for item in report["warnings"] if item["code"] == "existing_file_invalid")
    assert warning["action"] == "overwritten_after_backup"
    assert warning["error_code"] == "invalid_json"
    assert report["summary"]["files_backed_up"] == 1
    assert report["summary"]["files_excluded"] == 0
    assert report["backup_dir"] is not None
    backup = (
        Path(report["backup_dir"])
        / "resource_pack"
        / "assets"
        / "example_mod"
        / "lang"
        / "zh_cn.json"
    )
    assert backup.read_text(encoding="utf-8") == old
    assert json.loads(target.read_text(encoding="utf-8")) == {"k.good": "好的"}
    assert _failures(out) == []
    assert _reviews(out) == []
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert archive.namelist() == [
            "pack.mcmeta",
            "assets/example_mod/lang/zh_cn.json",
        ]
        assert json.loads(archive.read("assets/example_mod/lang/zh_cn.json")) == {
            "k.good": "好的"
        }


def test_partial_existing_corrupt_and_good_mods_exit_0(tmp_path):
    results = [
        _entry("k.m", source_text="M", translated_text="好", modid="bad_mod"),
        _entry("k.n", source_text="N", translated_text="棒", modid="good_mod"),
    ]
    drafts = {
        ("bad_mod", "zh_cn", "json"): '{"k.m":"好"}\n',
        ("good_mod", "zh_cn", "json"): '{"k.n":"棒"}\n',
    }
    trans = _write_translation(tmp_path, results, drafts)
    out = tmp_path / "out"
    bad_target = _existing_target(out, "bad_mod")
    old = "{bad\n"
    bad_target.write_text(old, encoding="utf-8")
    before = (bad_target.read_bytes(), bad_target.stat().st_size, bad_target.stat().st_mtime_ns, _sha256(bad_target))
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 0
    assert bad_target.read_text(encoding="utf-8") == old
    assert (bad_target.read_bytes(), bad_target.stat().st_size, bad_target.stat().st_mtime_ns, _sha256(bad_target)) == before
    report = _report(out)
    statuses = {mod["modid"]: mod["status"] for mod in report["mods"]}
    assert statuses == {"bad_mod": "no_successful_entries", "good_mod": "packed"}
    assert report["summary"]["mods_packed"] == 1
    assert report["summary"]["mods_failed"] == 1
    assert report["summary"]["files_excluded"] == 1
    assert any(
        item["code"] == "existing_file_invalid" and item["modid"] == "bad_mod"
        for item in report["warnings"]
    )
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        assert archive.namelist() == [
            "pack.mcmeta",
            "assets/good_mod/lang/zh_cn.json",
        ]
    assert {item["modid"] for item in _failures(out)} == {"bad_mod"}


def test_all_existing_corrupt_mods_exit_1(tmp_path):
    results = [
        _entry("k.m", source_text="M", translated_text="好", modid="mod_a"),
        _entry("k.n", source_text="N", translated_text="棒", modid="mod_b"),
    ]
    drafts = {
        ("mod_a", "zh_cn", "json"): '{"k.m":"好"}\n',
        ("mod_b", "zh_cn", "json"): '{"k.n":"棒"}\n',
    }
    trans = _write_translation(tmp_path, results, drafts)
    out = tmp_path / "out"
    targets = [_existing_target(out, "mod_a"), _existing_target(out, "mod_b")]
    for target in targets:
        target.write_text("{broken\n", encoding="utf-8")
    before = [(target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target)) for target in targets]
    assert run_cli(["pack", str(trans), "--output", "out", "--pack-format", "15"]) == 1
    assert not (out / "mc-lang-pack.zip").exists()
    assert [
        (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target))
        for target in targets
    ] == before
    report = _report(out)
    assert report["summary"]["mods_packed"] == 0
    assert report["summary"]["mods_failed"] == 2
    assert report["summary"]["files_excluded"] == 2
    assert sum(1 for item in report["warnings"] if item["code"] == "existing_file_invalid") == 2
    assert all(mod["status"] == "no_successful_entries" for mod in report["mods"])


def test_existing_corrupt_dry_run_reports_exclude_and_overwrite_without_writes(tmp_path, capsys):
    results = [_entry("k.good", source_text="Good", translated_text="好的")]
    trans = _write_translation(
        tmp_path,
        results,
        {("example_mod", "zh_cn", "json"): '{"k.good":"好的"}\n'},
    )
    out = tmp_path / "out"
    target = _existing_target(out, "example_mod")
    old = '{"k.good": }\n'
    target.write_text(old, encoding="utf-8")
    before = (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target))
    capsys.readouterr()
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--dry-run",
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "EXCLUDE (existing invalid file; left unchanged)" in captured.out
    assert "NO PACK FILES" in captured.out
    assert not (out / "pack_report.json").exists()
    assert not (out / "backups").exists()
    assert target.read_text(encoding="utf-8") == old
    assert (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target)) == before
    capsys.readouterr()
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--overwrite-output",
                "--dry-run",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "INVALID EXISTING (backup then overwrite)" in captured.out
    assert "OVERWRITE (backup first)" in captured.out
    assert "BACKUP:" in captured.out
    assert not (out / "pack_report.json").exists()
    assert not (out / "backups").exists()
    assert target.read_text(encoding="utf-8") == old
    assert (target.read_bytes(), target.stat().st_size, target.stat().st_mtime_ns, _sha256(target)) == before


def test_patch_offline_end_to_end_conflicts_drafts_and_existing_files(tmp_path):
    results = [
        # conflict_mod: valid draft diff, invalid draft values, both-invalid key.
        _entry("k.diff", source_text="Diff", translated_text="结果不同", modid="conflict_mod"),
        _entry("k.empty", source_text="Empty", translated_text="结果空", modid="conflict_mod"),
        _entry("k.placeholder", source_text="Hi %s", translated_text="结果 %s", modid="conflict_mod"),
        _entry("k.untranslated", source_text="Same", translated_text="结果原文", modid="conflict_mod"),
        _entry(
            "k.both",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
            modid="conflict_mod",
        ),
        _entry("k.good", source_text="Good", translated_text="好的", modid="conflict_mod"),
        # corrupt_draft_mod: corrupt draft file, valid result.
        _entry("k.good", source_text="Good", translated_text="草稿损坏回退", modid="corrupt_draft_mod"),
        # missing_draft_mod: no draft file; one valid result and one reviewable failure.
        _entry("k.good", source_text="Good", translated_text="缺稿回退", modid="missing_draft_mod"),
        _entry(
            "k.review",
            source_text="Hi %s",
            translated_text="你好",
            status="failed",
            validation=_failed_validation("placeholder_missing", "missing placeholder"),
            error_code="validation_failed",
            modid="missing_draft_mod",
        ),
        # Existing corrupt JSON target (valid result/draft).
        _entry("k.good", source_text="Good", translated_text="已有坏 JSON 重建", modid="existing_json_mod"),
        # Existing syntax-valid file with placeholder-broken key.
        _entry("k.bad", source_text="Hi %s", translated_text="结果 %s", modid="existing_badkey_mod"),
        # Existing corrupt .lang target.
        _entry("k.good", source_text="Good", translated_text="已有坏 Lang 重建", fmt="lang", modid="existing_lang_mod"),
        # Existing valid target (must be included unchanged on the first run).
        _entry("k.good", source_text="Good", translated_text="新译文", modid="existing_valid_mod"),
    ]
    drafts = {
        ("conflict_mod", "zh_cn", "json"): json.dumps(
            {
                "k.diff": "草稿不同",
                "k.empty": "",
                "k.placeholder": "结果缺",
                "k.untranslated": "Same",
                "k.both": "你好",
                "k.good": "好的",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        ("corrupt_draft_mod", "zh_cn", "json"): '{"k.good": ',
        ("existing_json_mod", "zh_cn", "json"): '{"k.good":"已有坏 JSON 重建"}\n',
        ("existing_badkey_mod", "zh_cn", "json"): '{"k.bad":"结果 %s"}\n',
        ("existing_lang_mod", "zh_cn", "lang"): "k.good=已有坏 Lang 重建\n",
        ("existing_valid_mod", "zh_cn", "json"): '{"k.good":"新译文"}\n',
    }
    trans = _write_translation(tmp_path, results, drafts)
    out = tmp_path / "out"
    old_files = {
        "existing_json_mod": ("json", '{"k.good": }\n'),
        "existing_badkey_mod": ("json", '{"k.bad":"缺占位"}\n'),
        "existing_lang_mod": ("lang", "bad line without equals\n"),
        "existing_valid_mod": ("json", '{"old":"旧的有效译文"}\n'),
    }
    originals: dict[str, tuple[bytes, int, int, str]] = {}
    for modid, (fmt, content) in old_files.items():
        target = _existing_target(out, modid, fmt)
        target.write_bytes(content.encode("utf-8"))
        originals[modid] = (
            target.read_bytes(),
            target.stat().st_size,
            target.stat().st_mtime_ns,
            _sha256(target),
        )

    # First run: exclude invalid existing files, use fallbacks, keep valid old file.
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
            ]
        )
        == 0
    )
    report = _report(out)
    assert report["summary"]["mods_packed"] == 4
    assert report["summary"]["files_excluded"] == 3
    statuses = {mod["modid"]: mod["status"] for mod in report["mods"]}
    assert statuses == {
        "conflict_mod": "packed",
        "corrupt_draft_mod": "packed",
        "missing_draft_mod": "packed",
        "existing_json_mod": "no_successful_entries",
        "existing_badkey_mod": "no_successful_entries",
        "existing_lang_mod": "no_successful_entries",
        "existing_valid_mod": "packed",
    }
    info = report["info"]
    assert info == [
        {
            "code": "draft_file_missing",
            "modid": "missing_draft_mod",
            "language": "zh_cn",
            "path": "translated/missing_draft_mod/zh_cn.json",
            "error_code": "draft_file_missing",
            "action": "fallback_to_translation_results",
        }
    ]
    warning_codes = [item["code"] for item in report["warnings"]]
    assert "draft_file_invalid" in warning_codes
    assert "draft_file_missing" not in warning_codes
    assert report["errors"] == [] or all(
        item.get("code") != "draft_file_missing" for item in report["errors"]
    )
    assert sum(1 for code in warning_codes if code == "existing_file_invalid") == 3
    assert sum(1 for code in warning_codes if code == "draft_result_mismatch") == 4
    assert sum(1 for code in warning_codes if code == "draft_file_invalid") == 1
    for modid in ("existing_json_mod", "existing_badkey_mod", "existing_lang_mod"):
        target = out / "resource_pack" / "assets" / modid / "lang" / (
            "zh_cn.lang" if old_files[modid][0] == "lang" else "zh_cn.json"
        )
        assert (
            target.read_bytes(),
            target.stat().st_size,
            target.stat().st_mtime_ns,
            _sha256(target),
        ) == originals[modid]
    assert (
        out
        / "resource_pack"
        / "assets"
        / "existing_valid_mod"
        / "lang"
        / "zh_cn.json"
    ).read_text(encoding="utf-8") == old_files["existing_valid_mod"][1]
    assert not (out / "backups").exists()

    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        names = archive.namelist()
        assert names == [
            "pack.mcmeta",
            "assets/conflict_mod/lang/zh_cn.json",
            "assets/corrupt_draft_mod/lang/zh_cn.json",
            "assets/existing_valid_mod/lang/zh_cn.json",
            "assets/missing_draft_mod/lang/zh_cn.json",
        ]
        assert all("\\" not in name for name in names)
        conflict = json.loads(archive.read("assets/conflict_mod/lang/zh_cn.json"))
        assert conflict == {
            "k.diff": "草稿不同",
            "k.empty": "结果空",
            "k.placeholder": "结果 %s",
            "k.untranslated": "结果原文",
            "k.good": "好的",
        }
        assert "k.both" not in conflict
        assert json.loads(archive.read("assets/corrupt_draft_mod/lang/zh_cn.json")) == {
            "k.good": "草稿损坏回退"
        }
        assert json.loads(archive.read("assets/missing_draft_mod/lang/zh_cn.json")) == {
            "k.good": "缺稿回退"
        }
        assert archive.read("assets/existing_valid_mod/lang/zh_cn.json").decode("utf-8") == old_files["existing_valid_mod"][1]
        for name in names:
            data = archive.read(name)
            assert b"k.both" not in data
            assert b"\xe7\xbc\xba\xe5\x8d\xa0\xe4\xbd\x8d" not in data  # 缺占位
            assert b"bad line without equals" not in data
    failures = _failures(out)
    by_key = {(item["language_key"], item["error_code"]) for item in failures}
    assert ("k.both", "draft_and_result_invalid") in by_key
    assert ("k.bad", "placeholder_mismatch") in by_key
    for item in failures:
        assert "canonical_error_code" in item
    assert [(item["language_key"], item["error_code"]) for item in _reviews(out)] == [
        ("k.review", "placeholder_mismatch")
    ]
    validate_zip_archive(
        out / "mc-lang-pack.zip",
        expected_files=set(names),
        target_language="zh_cn",
        pack_format=15,
    )

    # Second run: overwrite invalid existing files (and valid existing target);
    # every old file is backed up, and every mod is rebuilt from current inputs.
    assert (
        run_cli(
            [
                "pack",
                str(trans),
                "--output",
                "out",
                "--pack-format",
                "15",
                "--include-failed",
                "--overwrite-output",
                "--overwrite-zip",
            ]
        )
        == 0
    )
    report2 = _report(out)
    assert report2["summary"]["mods_packed"] == 7
    assert report2["summary"]["files_excluded"] == 0
    # 7 existing language files (4 original + 3 generated on the first run)
    # plus pack.mcmeta and the old ZIP are backed up before overwrite.
    assert report2["summary"]["files_backed_up"] == 9
    assert report2["backup_dir"] is not None
    invalid_issues = [
        item for item in report2["warnings"] if item["code"] == "existing_file_invalid"
    ]
    assert len(invalid_issues) == 3
    assert all(item["action"] == "overwritten_after_backup" for item in invalid_issues)
    for modid, (fmt, content) in old_files.items():
        backup = (
            Path(report2["backup_dir"])
            / "resource_pack"
            / "assets"
            / modid
            / "lang"
            / f"zh_cn.{fmt}"
        )
        assert backup.read_text(encoding="utf-8") == content
    assert (Path(report2["backup_dir"]) / "mc-lang-pack.zip").is_file()
    assert (Path(report2["backup_dir"]) / "resource_pack" / "pack.mcmeta").is_file()
    assert json.loads(
        (out / "resource_pack" / "assets" / "existing_json_mod" / "lang" / "zh_cn.json").read_text(encoding="utf-8")
    ) == {"k.good": "已有坏 JSON 重建"}
    assert json.loads(
        (out / "resource_pack" / "assets" / "existing_badkey_mod" / "lang" / "zh_cn.json").read_text(encoding="utf-8")
    ) == {"k.bad": "结果 %s"}
    assert (
        out / "resource_pack" / "assets" / "existing_lang_mod" / "lang" / "zh_cn.lang"
    ).read_text(encoding="utf-8") == "k.good=已有坏 Lang 重建\n"
    with zipfile.ZipFile(out / "mc-lang-pack.zip") as archive:
        names2 = archive.namelist()
        assert len(names2) == 8
        assert names2[0] == "pack.mcmeta"
        assert all(name == "pack.mcmeta" or name.startswith("assets/") for name in names2)
        assert "assets/existing_json_mod/lang/zh_cn.json" in names2
        assert "assets/existing_badkey_mod/lang/zh_cn.json" in names2
        assert "assets/existing_lang_mod/lang/zh_cn.lang" in names2
        assert archive.testzip() is None
    validate_zip_archive(
        out / "mc-lang-pack.zip",
        expected_files=set(names2),
        target_language="zh_cn",
        pack_format=15,
    )
    assert not any(
        item["code"] == "existing_file_invalid"
        and item["action"] == "excluded_from_zip"
        for item in report2["warnings"]
    )
    assert any(item["code"] == "draft_file_invalid" for item in report2["warnings"])
    assert report2["info"] == info
    # The original corrupt JSON/Lang files remain only in backups; the new
    # files and ZIP are valid.
    assert (Path(report2["backup_dir"]) / "mc-lang-pack.zip").read_bytes() != (out / "mc-lang-pack.zip").read_bytes()

