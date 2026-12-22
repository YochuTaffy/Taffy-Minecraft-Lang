"""Stage-2 tests: Mock translation, cache, validation, CLI and reports."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, Mapping

import pytest

from main import run_cli
from src.cache import (
    CACHE_VERSION,
    TranslationCache,
    build_cache_key,
    make_cache_key,
)
from src.jar_scanner import scan_paths
from src.report import write_reports
from src.translation_report import (
    TranslationOptions,
    run_translation_command,
)
from src.translator import (
    MODEL_NAME,
    PROMPT_VERSION,
    MockTranslator,
    TranslationInputError,
    TranslationItem,
    TranslationResult,
)
from src.validator import (
    ERROR_CODES,
    WARNING_CODES,
    apply_duplicate_translation_warnings,
    extract_color_codes,
    extract_placeholders,
    validate_translation,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAIN = PROJECT_ROOT / "main.py"
LONG = "A sufficiently long source text for validation warnings."


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _make_scan(
    jar_factory,
    tmp_path: Path,
    jars: Mapping[str, Mapping[str, str | bytes]],
    *,
    scan_name: str = "scan",
) -> tuple[list[Path], Path, dict[str, Any]]:
    """Build JARs, scan them with stage 1, and write scan_report.json."""

    jar_paths: list[Path] = []
    for name, files in jars.items():
        jar_paths.append(jar_factory(name, files))
    report = scan_paths([jar_paths[0].parent])
    scan_dir = tmp_path / scan_name
    write_reports(report, scan_dir)
    return jar_paths, scan_dir / "scan_report.json", report


def _basic_scan(jar_factory, tmp_path: Path, values: Mapping[str, Any] | None = None):
    if values is None:
        values = {
            "greeting": "Hello there, welcome to the example mod!",
            "empty": "",
            "description": LONG,
        }
    return _make_scan(
        jar_factory,
        tmp_path,
        {
            "examplemod.jar": {
                "META-INF/mods.toml": 'modId="examplemod"\n',
                "assets/examplemod/lang/en_us.json": _json_text(values),
            }
        },
    )


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _results(out: Path) -> dict[str, Any]:
    return _read_json(out / "translation_results.json")


def _jobs(out: Path) -> dict[str, Any]:
    return _read_json(out / "translation_jobs.json")


def _draft(out: Path, modid: str = "examplemod", language: str = "zh_cn", ext: str = "json") -> Path:
    return out / "translated" / modid / f"{language}.{ext}"


def _assert_summary_consistent(payload: dict[str, Any]) -> None:
    results = payload["results"]
    summary = payload["summary"]
    assert summary["total_items"] == len(results)
    counts = {"translated": 0, "cached": 0, "skipped": 0, "failed": 0}
    errors = 0
    warnings = 0
    for result in results:
        assert result["status"] in counts
        counts[result["status"]] += 1
        validation = result["validation"]
        assert isinstance(validation["passed"], bool)
        errors += len(validation["errors"])
        warnings += len(validation["warnings"])
    for status, count in counts.items():
        assert summary[status] == count
    assert summary["validation_errors"] == errors
    assert summary["validation_warnings"] == warnings
    assert sum(counts.values()) == summary["total_items"]


def _fingerprint(path: Path) -> tuple[str, int, int]:
    information = path.stat()
    return (
        hashlib.sha256(path.read_bytes()).hexdigest(),
        information.st_size,
        information.st_mtime_ns,
    )


def _translation_item(**overrides: Any) -> TranslationItem:
    values: dict[str, Any] = {
        "modid": "examplemod",
        "source_language": "en_us",
        "target_language": "zh_cn",
        "jar": "C:/mods/examplemod.jar",
        "source_path": "assets/examplemod/lang/en_us.json",
        "target_path": "assets/examplemod/lang/zh_cn.json",
        "format": "json",
        "key": "demo",
        "source_text": LONG,
        "source_type": "string",
        "context": None,
    }
    values.update(overrides)
    return TranslationItem(**values)


# ---------------------------------------------------------------------------
# Mock translator and validation units
# ---------------------------------------------------------------------------


def test_mock_translator_is_deterministic_and_preserves_protected_text():
    """Req 1: deterministic target marker while preserving placeholders/codes/escapes."""

    translator = MockTranslator()
    protected = (
        "%s %d %f %s1 {0} {1} ${name} "
        "§aHello §rWorld\n"
        'Line 2\t"quoted" \\slash'
    )
    item = _translation_item(source_text=protected)
    first = translator.translate(item)
    second = translator.translate(item)
    assert isinstance(first, TranslationResult)
    assert first.translated_text == second.translated_text
    assert first.translated_text == "[ZH_CN] " + protected
    assert first.model_name == MODEL_NAME
    assert first.prompt_version == PROMPT_VERSION
    assert extract_placeholders(first.translated_text) == extract_placeholders(protected)
    assert extract_color_codes(first.translated_text) == ["§a", "§r"]
    assert "\n" in first.translated_text and "\t" in first.translated_text

    german = translator.translate(
        _translation_item(target_language="de_de", source_text="Example Block")
    )
    assert german.translated_text == "[DE_DE] Example Block"


@pytest.mark.parametrize(
    "bad_value",
    ["", "   ", "\t\n", None, 42, 1.5, True, False, [], ["x"], {}, {"x": "y"}],
)
def test_mock_translator_rejects_empty_non_string_and_whitespace_inputs(bad_value):
    """Req 8/6.5: empty/whitespace and non-string inputs raise TranslationInputError."""

    item = _translation_item(source_text=bad_value)
    with pytest.raises(TranslationInputError):
        MockTranslator().translate(item)


def test_mock_translator_rejects_non_string_source_type():
    item = _translation_item(source_text="Valid text", source_type="int")
    with pytest.raises(TranslationInputError):
        MockTranslator().translate(item)


def test_cache_key_contains_all_six_required_fields():
    """Req 29: every one of the six fields changes the deterministic SHA-256 key."""

    base = {
        "modid": "examplemod",
        "language_key": "block.example",
        "source_text": "Example Block",
        "target_language": "zh_cn",
        "model_name": "mock-translator-v1",
        "prompt_version": "stage2-mock-v1",
    }
    expected_payload = "\x1f".join(
        [
            base["modid"],
            base["language_key"],
            base["source_text"],
            base["target_language"],
            base["model_name"],
            base["prompt_version"],
        ]
    )
    expected = hashlib.sha256(expected_payload.encode("utf-8")).hexdigest()
    assert make_cache_key(**base) == expected
    assert build_cache_key(**base) == expected
    assert len(expected) == 64

    keys = {expected}
    for field in ("modid", "language_key", "source_text", "target_language", "model_name", "prompt_version"):
        changed = dict(base)
        changed[field] = changed[field] + "-changed"
        changed_key = make_cache_key(**changed)
        assert changed_key != expected
        keys.add(changed_key)
    assert len(keys) == 7


def test_direct_translation_cache_hit_and_miss_for_all_cache_fields(tmp_path):
    cache_path = tmp_path / "translation_cache.json"
    cache = TranslationCache(cache_path)
    assert cache.get_entry("mod", "key", "source", "zh_cn") is None
    key = cache.put("mod", "key", "source", "zh_cn", "[ZH_CN] source")
    assert cache.get_entry("mod", "key", "source", "zh_cn")["translated_text"] == "[ZH_CN] source"
    cache.save()
    loaded = TranslationCache(cache_path)
    assert loaded.get_entry("mod", "key", "source", "zh_cn")["created_at"]
    assert key in _read_json(cache_path)["entries"]
    for changed in (
        ("other", "key", "source", "zh_cn"),
        ("mod", "other", "source", "zh_cn"),
        ("mod", "key", "changed source", "zh_cn"),
        ("mod", "key", "source", "de_de"),
    ):
        assert loaded.get_entry(*changed) is None


def test_placeholder_validation_missing_count_mismatch_and_order():
    """Req 13: missing/count errors and non-strict order warning/strict error."""

    missing = validate_translation(
        "You have %s items", "[ZH_CN] You have items", format="lang"
    )
    assert missing["passed"] is False
    assert [e["code"] for e in missing["errors"]] == ["placeholder_missing"]
    assert "source contains %s" in missing["errors"][0]["message"]

    count = validate_translation(
        "%s and %s", "[ZH_CN] only one %s", format="lang"
    )
    assert count["passed"] is False
    assert [e["code"] for e in count["errors"]] == ["placeholder_count_mismatch"]

    order = validate_translation(
        "You have %s items and %d coins",
        "[ZH_CN] You have %d coins and %s items",
        format="lang",
    )
    assert order["passed"] is True
    assert order["errors"] == []
    assert [w["code"] for w in order["warnings"]] == ["placeholder_count_mismatch"]
    assert "order" in order["warnings"][0]["message"].lower()

    strict = validate_translation(
        "You have %s items and %d coins",
        "[ZH_CN] You have %d coins and %s items",
        format="lang",
        strict_placeholders=True,
    )
    assert strict["passed"] is False
    assert [e["code"] for e in strict["errors"]] == ["placeholder_count_mismatch"]


def test_placeholder_forms_supported_and_mock_preserves_them():
    source = "A %s B %d C %f D %s1 E {0} F {1} G ${name}"
    translated = "[ZH_CN] " + source
    assert extract_placeholders(source) == [
        "%s",
        "%d",
        "%f",
        "%s1",
        "{0}",
        "{1}",
        "${name}",
    ]
    result = validate_translation(source, translated, format="json")
    assert result["passed"] is True
    assert result["errors"] == []
    # Ensure the regex is not fooled by an escaped percent pair.
    assert extract_placeholders("100%% done, %s") == ["%s"]


def test_color_code_validation_and_mock_preservation():
    """Req 14: missing § code is an error; Mock preserves its position/count."""

    source = "§aHello §rWorld"
    preserved = validate_translation(source, "[ZH_CN] §aHello §rWorld", format="lang")
    assert preserved["passed"] is True
    assert preserved["errors"] == []

    missing = validate_translation(source, "[ZH_CN] Hello World", format="lang")
    assert missing["passed"] is False
    assert {error["code"] for error in missing["errors"]} == {"color_code_missing"}
    assert extract_color_codes("[ZH_CN] §aHello §rWorld") == ["§a", "§r"]

    mock = MockTranslator().translate(_translation_item(source_text=source))
    assert mock.translated_text == "[ZH_CN] §aHello §rWorld"


def test_escape_sequence_validation_and_json_roundtrip():
    """Req 15/9.5: escapes and line-break structure must survive validation."""

    newline_lost = validate_translation(
        "Line 1\nLine 2", "[ZH_CN] Line 1 Line 2", format="lang"
    )
    assert newline_lost["passed"] is False
    assert "escape_sequence_mismatch" in {e["code"] for e in newline_lost["errors"]}

    unexpected = validate_translation(
        "Single line", "[ZH_CN] Single\nline", format="lang"
    )
    assert "unexpected_line_break" in {e["code"] for e in unexpected["errors"]}

    dropped_slash = validate_translation(
        "Path \\ here", "[ZH_CN] Path / here", format="lang"
    )
    assert "escape_sequence_mismatch" in {e["code"] for e in dropped_slash["errors"]}

    restored = validate_translation(
        'Line 1\nLine 2\t"quoted" \\slash',
        '[ZH_CN] Line 1\nLine 2\t"quoted" \\slash',
        format="json",
    )
    assert restored["passed"] is True
    assert restored["errors"] == []
    assert "[ZH_CN] Line 1" in MockTranslator().translate(
        _translation_item(source_text="Line 1\nLine 2")
    ).translated_text


def test_empty_untranslated_length_and_invalid_json_string_validation():
    empty = validate_translation("Hello world", "   \n\t", format="json")
    assert empty["passed"] is False
    assert [e["code"] for e in empty["errors"]] == ["empty_translation"]
    assert empty["warnings"] == []

    untranslated = validate_translation("Hello world", "Hello world", format="lang")
    assert untranslated["passed"] is True
    assert "untranslated_text" in {w["code"] for w in untranslated["warnings"]}

    marked = validate_translation(
        "[ZH_CN] Hello", "[ZH_CN] Hello", format="lang", target_language="zh_cn"
    )
    assert "untranslated_text" not in {w["code"] for w in marked["warnings"]}

    too_long = validate_translation("Short", "x" * 200, format="lang")
    assert "translation_too_long" in {w["code"] for w in too_long["warnings"]}
    too_short = validate_translation("x" * 200, "tiny", format="lang")
    assert "translation_too_short" in {w["code"] for w in too_short["warnings"]}

    invalid = validate_translation("Hello world", "\ud800", format="json")
    assert "invalid_json_string" in {e["code"] for e in invalid["errors"]}

    # Every emitted code stays inside the documented code sets (the order
    # warning intentionally reuses the allowed placeholder_count_mismatch code).
    for result in (empty, untranslated, too_long, too_short, invalid):
        assert {e["code"] for e in result["errors"]} <= ERROR_CODES
        assert {w["code"] for w in result["warnings"]} <= (
            WARNING_CODES | {"placeholder_count_mismatch"}
        )


def test_duplicate_translation_warning_only_for_different_sources():
    results = [
        {
            "status": "translated",
            "source_text": "First source",
            "translated_text": "same output",
            "validation": {"passed": True, "errors": [], "warnings": []},
        },
        {
            "status": "cached",
            "source_text": "Second source",
            "translated_text": "same output",
            "validation": {"passed": True, "errors": [], "warnings": []},
        },
        {
            "status": "translated",
            "source_text": "Repeated source",
            "translated_text": "repeated output",
            "validation": {"passed": True, "errors": [], "warnings": []},
        },
        {
            "status": "translated",
            "source_text": "Repeated source",
            "translated_text": "repeated output",
            "validation": {"passed": True, "errors": [], "warnings": []},
        },
    ]
    apply_duplicate_translation_warnings(results)
    assert [w["code"] for w in results[0]["validation"]["warnings"]] == []
    assert [w["code"] for w in results[1]["validation"]["warnings"]] == ["duplicate_translation"]
    assert results[2]["validation"]["warnings"] == []
    assert results[3]["validation"]["warnings"] == []


# ---------------------------------------------------------------------------
# Core CLI pipeline, outputs and cache lifecycle
# ---------------------------------------------------------------------------


def test_first_translate_generates_fixed_reports_draft_and_cache(jar_factory, tmp_path):
    """Req 1/22/30: jobs, results, summary, draft and cache share one consistent view."""

    jars, report_path, _ = _basic_scan(jar_factory, tmp_path)
    jar = jars[0]
    output = tmp_path / "out"
    scan_report_before = report_path.read_bytes()
    scan_summary_before = (tmp_path / "scan" / "scan_summary.md").read_bytes()
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0

    jobs_payload = _jobs(output)
    assert set(jobs_payload) == {
        "version",
        "source_language",
        "target_language",
        "model_name",
        "prompt_version",
        "total_items",
        "translatable_items",
        "skipped_items",
        "jobs",
    }
    assert jobs_payload["version"] == 1
    assert jobs_payload["source_language"] == "en_us"
    assert jobs_payload["target_language"] == "zh_cn"
    assert jobs_payload["model_name"] == MODEL_NAME
    assert jobs_payload["prompt_version"] == PROMPT_VERSION
    assert jobs_payload["total_items"] == 3
    assert jobs_payload["translatable_items"] == 2
    assert jobs_payload["skipped_items"] == 1
    assert [job["key"] for job in jobs_payload["jobs"]] == ["greeting", "description"]
    assert all(len(job) == 11 for job in jobs_payload["jobs"])
    first_job = jobs_payload["jobs"][0]
    assert first_job == {
        "modid": "examplemod",
        "source_language": "en_us",
        "target_language": "zh_cn",
        "jar": jar.as_posix(),
        "source_path": "assets/examplemod/lang/en_us.json",
        "target_path": "assets/examplemod/lang/zh_cn.json",
        "format": "json",
        "key": "greeting",
        "source_text": "Hello there, welcome to the example mod!",
        "source_type": "string",
        "context": None,
    }

    results_payload = _results(output)
    assert set(results_payload) == {
        "version",
        "source_language",
        "target_language",
        "model_name",
        "prompt_version",
        "summary",
        "results",
    }
    assert results_payload["summary"] == {
        "total_items": 3,
        "translated": 2,
        "cached": 0,
        "skipped": 1,
        "failed": 0,
        "validation_errors": 0,
        "validation_warnings": 0,
    }
    _assert_summary_consistent(results_payload)
    by_key = {item["key"]: item for item in results_payload["results"]}
    assert by_key["greeting"]["translated_text"] == (
        "[ZH_CN] Hello there, welcome to the example mod!"
    )
    assert by_key["greeting"]["status"] == "translated"
    assert by_key["greeting"]["cache_hit"] is False
    assert by_key["greeting"]["validation"] == {
        "passed": True,
        "errors": [],
        "warnings": [],
    }
    assert by_key["empty"]["status"] == "skipped"
    assert by_key["empty"]["skip_reason"] == "empty_value"
    assert by_key["empty"]["source_text"] is None
    assert by_key["empty"]["translated_text"] is None
    assert by_key["empty"]["validation"]["passed"] is True

    draft = _draft(output)
    assert draft.is_file()
    draft_payload = _read_json(draft)
    assert list(draft_payload) == ["greeting", "empty", "description"]
    assert draft_payload["greeting"] == "[ZH_CN] Hello there, welcome to the example mod!"
    assert draft_payload["empty"] == ""
    assert draft_payload["description"] == "[ZH_CN] " + LONG
    raw_draft = draft.read_text(encoding="utf-8")
    assert raw_draft.startswith('{\n  "greeting": ')
    assert raw_draft.endswith("\n")

    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    for fragment in (
        "# Translation Summary",
        "## Overview",
        "- Source language: en_us",
        "- Target language: zh_cn",
        f"- Model: {MODEL_NAME}",
        f"- Prompt version: {PROMPT_VERSION}",
        "- Total items: 3",
        "- Translated: 2",
        "- Cached: 0",
        "- Skipped: 1",
        "- Failed: 0",
        "- Validation errors: 0",
        "- Validation warnings: 0",
        "### examplemod",
        "- Source: en_us",
        "- Target: zh_cn",
        "## Errors",
        "无",
        "## Skipped Items",
        "- examplemod / empty: empty_value",
        "## Generated Drafts",
        "- translated/examplemod/zh_cn.json",
    ):
        assert fragment in markdown, fragment

    cache_payload = _read_json(output / "translation_cache.json")
    assert set(cache_payload) == {"version", "model_name", "prompt_version", "entries"}
    assert cache_payload["version"] == CACHE_VERSION
    assert cache_payload["model_name"] == MODEL_NAME
    assert cache_payload["prompt_version"] == PROMPT_VERSION
    assert len(cache_payload["entries"]) == 2
    for cache_key, entry in cache_payload["entries"].items():
        assert set(entry) == {
            "modid",
            "language_key",
            "source_text",
            "target_language",
            "model_name",
            "prompt_version",
            "translated_text",
            "status",
            "created_at",
        }
        assert entry["status"] == "success"
        assert entry["modid"] == "examplemod"
        assert entry["target_language"] == "zh_cn"
        assert cache_key == make_cache_key(
            entry["modid"],
            entry["language_key"],
            entry["source_text"],
            entry["target_language"],
            entry["model_name"],
            entry["prompt_version"],
        )
        assert entry["created_at"].endswith("+08:00")

    # Forbidden/sensitive fields never enter the cache.
    cache_text = (output / "translation_cache.json").read_text(encoding="utf-8")
    for sensitive in ("api_key", "apiKey", "Authorization", "headers", "response"):
        assert sensitive not in cache_text
    # The stage-1 report and summary remain byte-for-byte untouched.
    assert report_path.read_bytes() == scan_report_before
    assert (tmp_path / "scan" / "scan_summary.md").read_bytes() == scan_summary_before


def test_second_run_uses_cache_without_calling_backend(
    jar_factory, tmp_path, monkeypatch
):
    """Req 2/7.2: cache hits avoid backend calls, keep created_at and still exit 0."""

    _, report_path, scan_report = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    first_cache = _read_json(output / "translation_cache.json")
    first_draft = _draft(output).read_bytes()
    first_scan_bytes = report_path.read_bytes()
    first_summary_bytes = (tmp_path / "scan" / "scan_summary.md").read_bytes()

    def forbidden(self, item):
        raise AssertionError(f"backend called for cache hit: {item.key}")

    monkeypatch.setattr(MockTranslator, "translate", forbidden)
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0

    payload = _results(output)
    assert payload["summary"] == {
        "total_items": 3,
        "translated": 0,
        "cached": 2,
        "skipped": 1,
        "failed": 0,
        "validation_errors": 0,
        "validation_warnings": 0,
    }
    _assert_summary_consistent(payload)
    statuses = {item["key"]: item for item in payload["results"]}
    assert statuses["greeting"]["status"] == "cached"
    assert statuses["greeting"]["cache_hit"] is True
    assert statuses["description"]["status"] == "cached"
    assert statuses["empty"]["status"] == "skipped"
    assert _read_json(output / "translation_cache.json") == first_cache
    assert _draft(output).read_bytes() == first_draft
    assert report_path.read_bytes() == first_scan_bytes
    assert (tmp_path / "scan" / "scan_summary.md").read_bytes() == first_summary_bytes


def test_source_text_change_invalidates_cache(jar_factory, tmp_path):
    """Req 3: the same key with a changed actual source text misses the cache."""

    jar = jar_factory(
        "examplemod.jar",
        {
            "META-INF/mods.toml": 'modId="examplemod"\n',
            "assets/examplemod/lang/en_us.json": _json_text(
                {
                    "greeting": "Original greeting text for the first run.",
                    "description": "Original description that stays long enough.",
                }
            ),
        },
    )
    report = scan_paths([jar])
    scan_dir = tmp_path / "scan"
    write_reports(report, scan_dir)
    report_path = scan_dir / "scan_report.json"
    cache_file = tmp_path / "cache" / "translation_cache.json"
    first_out = tmp_path / "out-first"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(first_out),
                "--cache-file",
                str(cache_file),
            ]
        )
        == 0
    )
    old_cache = _read_json(cache_file)
    assert len(old_cache["entries"]) == 2

    # Rebuild the fixture JAR with a changed source value.  The stage-1
    # report file is deliberately not rescanned; stage 2 must read the JAR.
    jar_factory(
        "examplemod.jar",
        {
            "META-INF/mods.toml": 'modId="examplemod"\n',
            "assets/examplemod/lang/en_us.json": _json_text(
                {
                    "greeting": "Updated greeting text with a new source value.",
                    "description": "Original description that stays long enough.",
                }
            ),
        },
    )
    second_out = tmp_path / "out-second"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(second_out),
                "--cache-file",
                str(cache_file),
            ]
        )
        == 0
    )
    payload = _results(second_out)
    # Only the changed key misses; the unchanged description is still a hit.
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["cached"] == 1
    by_key = {item["key"]: item for item in payload["results"]}
    assert by_key["greeting"]["source_text"] == "Updated greeting text with a new source value."
    assert by_key["greeting"]["cache_hit"] is False
    assert by_key["greeting"]["status"] == "translated"
    assert by_key["description"]["cache_hit"] is True
    assert by_key["description"]["status"] == "cached"
    new_cache = _read_json(cache_file)
    # Two old entries remain; only the changed greeting adds a new key.
    assert len(new_cache["entries"]) == 3
    for key in old_cache["entries"]:
        assert key in new_cache["entries"]
    assert set(new_cache["entries"]) - set(old_cache["entries"])
    assert make_cache_key(
        "examplemod",
        "greeting",
        "Updated greeting text with a new source value.",
        "zh_cn",
        MODEL_NAME,
        PROMPT_VERSION,
    ) in new_cache["entries"]


def test_target_language_change_invalidates_cache(jar_factory, tmp_path):
    """Req 4: changing target_language misses old cache entries and changes marker."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    assert _draft(output, language="zh_cn").is_file()
    old_cache = _read_json(output / "translation_cache.json")
    assert len(old_cache["entries"]) == 2

    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--target-language",
                "de_de",
            ]
        )
        == 0
    )
    payload = _results(output)
    assert payload["target_language"] == "de_de"
    assert payload["summary"]["translated"] == 2
    assert payload["summary"]["cached"] == 0
    by_key = {item["key"]: item for item in payload["results"]}
    assert by_key["greeting"]["translated_text"] == (
        "[DE_DE] Hello there, welcome to the example mod!"
    )
    assert by_key["greeting"]["cache_hit"] is False
    draft = _read_json(_draft(output, language="de_de"))
    assert draft["greeting"].startswith("[DE_DE] ")
    assert _draft(output, language="zh_cn").is_file()
    new_cache = _read_json(output / "translation_cache.json")
    assert len(new_cache["entries"]) == 4
    assert any(
        entry["target_language"] == "de_de"
        for entry in new_cache["entries"].values()
    )


def test_model_name_and_prompt_version_changes_invalidate_cache(jar_factory, tmp_path):
    """Req 5: changing model or prompt metadata invalidates cached entries."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    cache_before = _read_json(output / "translation_cache.json")
    assert cache_before["model_name"] == MODEL_NAME
    assert cache_before["prompt_version"] == PROMPT_VERSION

    # Exercise cache metadata invalidation with a target-free output.  An
    # existing target now takes precedence and would (correctly) not be
    # retranslated merely because the model name changed.
    shutil.rmtree(output / "translated")
    (output / "translation_results.json").unlink()
    changed_model = run_cli(
        [
            "translate",
            str(report_path),
            "--output",
            str(output),
            "--model-name",
            "mock-translator-v2",
        ]
    )
    assert changed_model == 0
    model_payload = _results(output)
    assert model_payload["model_name"] == "mock-translator-v2"
    assert model_payload["summary"]["translated"] == 2
    assert model_payload["summary"]["cached"] == 0
    assert all(item["cache_hit"] is False for item in model_payload["results"] if item["status"] != "skipped")
    cache_model = _read_json(output / "translation_cache.json")
    assert cache_model["model_name"] == "mock-translator-v2"
    assert cache_model["prompt_version"] == PROMPT_VERSION
    assert len(cache_model["entries"]) == 2
    assert set(cache_model["entries"]) != set(cache_before["entries"])

    shutil.rmtree(output / "translated")
    (output / "translation_results.json").unlink()
    changed_prompt = run_cli(
        [
            "translate",
            str(report_path),
            "--output",
            str(output),
            "--model-name",
            "mock-translator-v2",
            "--prompt-version",
            "stage2-mock-v2",
        ]
    )
    assert changed_prompt == 0
    prompt_payload = _results(output)
    assert prompt_payload["prompt_version"] == "stage2-mock-v2"
    assert prompt_payload["summary"]["translated"] == 2
    assert prompt_payload["summary"]["cached"] == 0
    cache_prompt = _read_json(output / "translation_cache.json")
    assert cache_prompt["prompt_version"] == "stage2-mock-v2"
    assert set(cache_prompt["entries"]) != set(cache_model["entries"])


def test_force_translate_ignores_cache(jar_factory, tmp_path, monkeypatch):
    """Req 6: --force-translate calls the backend and reports fresh translations."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    before = _read_json(output / "translation_cache.json")

    calls: list[str] = []
    original = MockTranslator.translate

    def spy(self, item):
        calls.append(item.key)
        return original(self, item)

    monkeypatch.setattr(MockTranslator, "translate", spy)
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--force-translate",
            ]
        )
        == 0
    )
    payload = _results(output)
    assert calls == ["greeting", "description"]
    assert payload["summary"]["translated"] == 2
    assert payload["summary"]["cached"] == 0
    assert all(item["cache_hit"] is False for item in payload["results"] if item["status"] == "translated")
    after = _read_json(output / "translation_cache.json")
    assert set(after["entries"]) == set(before["entries"])
    # Deterministic Mock output means the existing draft is already up-to-date.
    assert _read_json(_draft(output))["greeting"].startswith("[ZH_CN] ")
    assert not (output / "backups").exists()


def test_corrupt_cache_file_is_backed_up_and_replaced(jar_factory, tmp_path):
    """Req 7: corrupt cache is preserved as a timestamped backup and recreated."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    output.mkdir()
    corrupt_text = "{ this is not a valid translation cache"
    (output / "translation_cache.json").write_text(corrupt_text, encoding="utf-8")

    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    backups = sorted(output.glob("translation_cache.corrupt-*.json"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == corrupt_text
    cache_payload = _read_json(output / "translation_cache.json")
    assert cache_payload["version"] == 1
    assert len(cache_payload["entries"]) == 2
    assert _results(output)["summary"]["translated"] == 2
    _assert_summary_consistent(_results(output))


def test_corrupt_cache_entry_triggers_retranslation_and_backup(
    jar_factory, tmp_path, monkeypatch
):
    """Req 7.3/7.4: an entry with an invalid cached translation is regenerated."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    shutil.rmtree(output / "translated")  # target drafts absent for the rerun
    (output / "translation_results.json").unlink()

    cache_path = output / "translation_cache.json"
    cache_payload = _read_json(cache_path)
    victim_key = sorted(cache_payload["entries"])[0]
    cache_payload["entries"][victim_key]["translated_text"] = ""
    cache_path.write_text(
        json.dumps(cache_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    payload = _results(output)
    # One entry was still valid and cached; the corrupt/empty one was retranslated.
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["cached"] == 1
    assert payload["summary"]["failed"] == 0
    _assert_summary_consistent(payload)
    backups = list(output.glob("translation_cache.corrupt-*.json"))
    assert len(backups) == 1
    restored = _read_json(cache_path)
    assert len(restored["entries"]) == 2
    assert all(entry["translated_text"] for entry in restored["entries"].values())
    assert _draft(output).is_file()


def test_limit_accepts_only_first_n_translatable_items(jar_factory, tmp_path):
    """Req 20: --limit slices translatable jobs and leaves other values untranslated."""

    values = {
        "one": "First translatable value in the file.",
        "two": "Second translatable value in the file.",
        "three": "Third translatable value in the file.",
        "four": "Fourth translatable value in the file.",
        "five": "Fifth translatable value in the file.",
    }
    _, report_path, _ = _basic_scan(jar_factory, tmp_path, values)
    limited = tmp_path / "limited"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(limited),
                "--limit",
                "2",
            ]
        )
        == 0
    )
    jobs_payload = _jobs(limited)
    assert [job["key"] for job in jobs_payload["jobs"]] == ["one", "two"]
    assert jobs_payload["total_items"] == 2
    assert jobs_payload["translatable_items"] == 2
    assert jobs_payload["skipped_items"] == 0
    payload = _results(limited)
    assert payload["summary"]["translated"] == 2
    assert payload["summary"]["total_items"] == 2
    _assert_summary_consistent(payload)
    draft = _read_json(_draft(limited))
    assert draft["one"] == "[ZH_CN] " + values["one"]
    assert draft["two"] == "[ZH_CN] " + values["two"]
    assert draft["three"] == values["three"]
    assert draft["four"] == values["four"]
    assert draft["five"] == values["five"]

    zero = tmp_path / "zero-limit"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(zero),
                "--limit",
                "0",
            ]
        )
        == 1
    )
    zero_payload = _results(zero)
    assert zero_payload["summary"]["total_items"] == 0
    assert _jobs(zero)["jobs"] == []
    assert not _draft(zero).exists()


def test_json_draft_preserves_order_nulls_and_escaped_sequences(jar_factory, tmp_path):
    """Req 15/12.1: valid JSON output, original order, non-strings and escapes preserved."""

    original = {
        "first": 'Line 1\nLine 2\t"quoted" \\slash',
        "empty": "",
        "nil": None,
        "second": "Another long enough text for translation.",
        "unicode": "你好，世界 — Café",
    }
    _, report_path, _ = _basic_scan(jar_factory, tmp_path, original)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    draft_path = _draft(output)
    raw = draft_path.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    assert list(parsed) == list(original)
    assert parsed["first"] == "[ZH_CN] " + original["first"]
    assert parsed["second"] == "[ZH_CN] " + original["second"]
    assert parsed["unicode"] == "[ZH_CN] " + original["unicode"]
    assert parsed["empty"] == ""
    assert parsed["nil"] is None
    # Raw JSON contains JSON escape sequences, not literal value newlines,
    # and non-ASCII text is written with ensure_ascii=False.
    assert "\\n" in raw and "\\t" in raw and '\\"' in raw and "\\\\" in raw
    assert "你好，世界" in raw
    assert raw.startswith('{\n  "first": ')
    assert raw.endswith("\n")
    assert _results(output)["summary"]["failed"] == 0


# ---------------------------------------------------------------------------
# Selection, skip reasons, .lang, target protection and failures
# ---------------------------------------------------------------------------


def test_modid_and_language_filters(jar_factory, tmp_path):
    """Req 21: --modid and --language restrict both jobs and report entries."""

    jars, report_path, _ = _make_scan(
        jar_factory,
        tmp_path,
        {
            "modalpha.jar": {
                "META-INF/mods.toml": 'modId="modalpha"\n',
                "assets/modalpha/lang/en_us.json": _json_text(
                    {
                        "greeting": "Hello from the alpha module!",
                        "description": "A long alpha description for translation.",
                    }
                ),
                "assets/modalpha/lang/de_de.json": _json_text(
                    {"greeting": "Hallo vom Alpha-Modul!"}
                ),
            },
            "modbeta.jar": {
                "META-INF/mods.toml": 'modId="modbeta"\n',
                "assets/modbeta/lang/en_us.json": _json_text(
                    {"greeting": "Hello from the beta module!"}
                ),
                "assets/modbeta/lang/fr_fr.json": _json_text(
                    {"greeting": "Bonjour du module beta !"}
                ),
            },
        },
    )
    assert {item["modid"] for item in _read_json(report_path)["language_files"]} == {
        "modalpha",
        "modbeta",
    }

    alpha_de = tmp_path / "alpha-de"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(alpha_de),
                "--modid",
                "modalpha",
                "--language",
                "de_de",
            ]
        )
        == 0
    )
    alpha_jobs = _jobs(alpha_de)
    alpha_results = _results(alpha_de)
    assert alpha_jobs["source_language"] == "de_de"
    assert alpha_results["source_language"] == "de_de"
    assert {job["modid"] for job in alpha_jobs["jobs"]} == {"modalpha"}
    assert {job["source_language"] for job in alpha_jobs["jobs"]} == {"de_de"}
    assert [job["key"] for job in alpha_jobs["jobs"]] == ["greeting"]
    assert all(result["modid"] == "modalpha" for result in alpha_results["results"])
    assert any(
        result["translated_text"] == "[ZH_CN] Hallo vom Alpha-Modul!"
        for result in alpha_results["results"]
    )
    assert _draft(alpha_de, "modalpha", "zh_cn").is_file()
    assert not _draft(alpha_de, "modbeta", "zh_cn").exists()

    beta = tmp_path / "beta"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(beta),
                "--modid",
                "modbeta",
            ]
        )
        == 0
    )
    beta_payload = _results(beta)
    assert {item["modid"] for item in beta_payload["results"]} == {"modbeta"}
    assert all(
        item["source_language"] == "en_us"
        for item in beta_payload["results"]
        if item["status"] != "skipped"
    )
    assert _draft(beta, "modbeta", "zh_cn").is_file()
    assert not _draft(beta, "modalpha", "zh_cn").exists()

    # Explicit --source-language has the same selection effect when compatible.
    alpha_source = tmp_path / "alpha-source"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(alpha_source),
                "--modid",
                "modalpha",
                "--source-language",
                "de_de",
            ]
        )
        == 0
    )
    assert _results(alpha_source)["source_language"] == "de_de"
    assert _jobs(alpha_source)["jobs"][0]["source_text"] == "Hallo vom Alpha-Modul!"


def test_same_source_and_target_language_is_skipped(jar_factory, tmp_path):
    """Req 11: target == source skips the modid with reason same_language."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--target-language",
                "en_us",
            ]
        )
        == 1
    )
    jobs_payload = _jobs(output)
    payload = _results(output)
    assert jobs_payload["jobs"] == []
    assert jobs_payload["translatable_items"] == 0
    assert jobs_payload["skipped_items"] == 1
    assert jobs_payload["total_items"] == 1
    assert payload["summary"]["skipped"] == 1
    assert payload["summary"]["translated"] == 0
    assert payload["summary"]["cached"] == 0
    _assert_summary_consistent(payload)
    assert len(payload["results"]) == 1
    skip = payload["results"][0]
    assert skip["status"] == "skipped"
    assert skip["skip_reason"] == "same_language"
    assert skip["source_language"] == "en_us"
    assert skip["target_language"] == "en_us"
    assert skip["key"] is None
    assert skip["source_text"] is None
    assert skip["translated_text"] is None
    assert skip["cache_hit"] is False
    assert not _draft(output, language="en_us").exists()
    assert _read_json(output / "translation_cache.json")["entries"] == {}
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "same_language" in markdown
    assert "## Generated Drafts\n\n无" in markdown


def test_no_valid_source_emits_skipped_report_without_backend(
    jar_factory, tmp_path, monkeypatch
):
    """Req 12: a null recommendation -> skipped report / no_valid_source, no backend call."""

    _, report_path, scan_report = _make_scan(
        jar_factory,
        tmp_path,
        {
            "novalid.jar": {
                "META-INF/mods.toml": 'modId="novalid"\n',
                "assets/novalid/lang/en_us.json": "{broken json",
            }
        },
    )
    assert scan_report["recommended_source_language"]["novalid"]["language"] is None

    def forbidden(self, item):
        raise AssertionError("MockTranslator must not be called without a valid source")

    monkeypatch.setattr(MockTranslator, "translate", forbidden)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 1
    payload = _results(output)
    assert payload["source_language"] is None
    assert payload["summary"]["total_items"] == 1
    assert payload["summary"]["translated"] == 0
    assert payload["summary"]["cached"] == 0
    assert payload["summary"]["skipped"] == 1
    assert payload["summary"]["failed"] == 0
    _assert_summary_consistent(payload)
    skip = payload["results"][0]
    assert skip["modid"] == "novalid"
    assert skip["source_language"] is None
    assert skip["status"] == "skipped"
    assert skip["skip_reason"] == "no_valid_source"
    assert skip["cache_hit"] is False
    assert _jobs(output)["jobs"] == []
    assert _read_json(output / "translation_cache.json")["entries"] == {}
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "- Source language: 无" in markdown
    assert "no_valid_source" in markdown


def test_empty_only_source_is_no_valid_source_without_backend(
    jar_factory, tmp_path, monkeypatch
):
    """Req 12: a recommended language with zero non-empty values is not translatable."""

    _, report_path, scan_report = _basic_scan(
        jar_factory,
        tmp_path,
        {"empty": "", "blank": "  ", "nil": None},
    )
    assert scan_report["recommended_source_language"]["examplemod"]["language"] == "en_us"
    assert scan_report["recommended_source_language"]["examplemod"]["non_empty_count"] == 0

    def forbidden(self, item):
        raise AssertionError("MockTranslator must not be called for empty-only source")

    monkeypatch.setattr(MockTranslator, "translate", forbidden)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 1
    payload = _results(output)
    assert payload["summary"]["skipped"] == 1
    assert payload["summary"]["total_items"] == 1
    assert payload["results"][0]["skip_reason"] == "no_valid_source"
    assert payload["results"][0]["source_language"] == "en_us"
    assert not _draft(output).exists()


def test_translatable_file_skips_empty_null_but_preserves_them(
    jar_factory, tmp_path
):
    """Req 8/10/12.1: empty/null values are skipped and stay unchanged in the draft."""

    values = {
        "greeting": "Hello there, welcome to the example mod!",
        "empty": "",
        "blank": "   ",
        "nil": None,
    }
    _, report_path, _ = _basic_scan(jar_factory, tmp_path, values)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    jobs_payload = _jobs(output)
    payload = _results(output)
    assert [job["key"] for job in jobs_payload["jobs"]] == ["greeting"]
    assert payload["summary"]["total_items"] == 4
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["skipped"] == 3
    _assert_summary_consistent(payload)
    skipped = [item for item in payload["results"] if item["status"] == "skipped"]
    assert {item["key"] for item in skipped} == {"empty", "blank", "nil"}
    assert {item["skip_reason"] for item in skipped} == {"empty_value"}
    assert all(item["translated_text"] is None for item in skipped)
    draft = _read_json(_draft(output))
    assert draft == {
        "greeting": "[ZH_CN] Hello there, welcome to the example mod!",
        "empty": "",
        "blank": "   ",
        "nil": None,
    }


def test_numbers_booleans_arrays_and_objects_never_enter_translation(
    jar_factory, tmp_path, monkeypatch
):
    """Req 8/9: non-string values and nested files are reported skipped, never jobs."""

    _, report_path, _ = _make_scan(
        jar_factory,
        tmp_path,
        {
            "invalidvalues.jar": {
                "META-INF/mods.toml": 'modId="invalidvalues"\n',
                "assets/invalidvalues/lang/en_us.json": _json_text(
                    {
                        "text": "A valid string that must not be translated here.",
                        "number": 42,
                        "flag": True,
                    }
                ),
            },
            "nestedvalues.jar": {
                "META-INF/mods.toml": 'modId="nestedvalues"\n',
                "assets/nestedvalues/lang/en_us.json": _json_text(
                    {
                        "text": "A valid string inside nested file.",
                        "array": ["one", "two"],
                        "object": {"inner": "value"},
                    }
                ),
            },
        },
    )
    output = tmp_path / "out"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--include-status",
                "invalid_value,non_standard_nested",
            ]
        )
        == 1
    )
    jobs_payload = _jobs(output)
    payload = _results(output)
    assert jobs_payload["jobs"] == []
    assert payload["summary"]["translated"] == 0
    assert payload["summary"]["failed"] == 0
    assert payload["summary"]["skipped"] == 2
    reasons = {
        item["modid"]: item["skip_reason"]
        for item in payload["results"]
        if item["status"] == "skipped"
    }
    assert reasons == {
        "invalidvalues": "non_string_value",
        "nestedvalues": "nested_structure",
    }
    assert all(item["status"] == "skipped" for item in payload["results"])
    assert all(item["key"] is None for item in payload["results"])
    assert payload["summary"]["validation_errors"] == 0
    assert not (output / "translated").exists()
    _assert_summary_consistent(payload)


def test_include_status_reports_all_excluded_inputs_as_skipped(
    jar_factory, tmp_path
):
    """Req 10: failed/needs_review/unsupported/nested are skipped only in reports."""

    files: dict[str, str | bytes] = {
        "META-INF/mods.toml": 'modId="statusskip"\n',
        "assets/statusskip/lang/en_us.json": _json_text(
            {"greeting": "Hello from the status filtering test!"}
        ),
        "assets/statusskip/i18n/failed/en_us.json": "{broken json",
        "assets/statusskip/i18n/encoding/en_us.json": (
            '{"text": "欢迎使用这个模组"}'.encode("gbk")
        ),
        "assets/statusskip/i18n/review/en_us.lang": "#PARSE_ESCAPES\nkey:value\n",
        "assets/statusskip/i18n/props/en_us.properties": "a=Hello\n",
        "assets/statusskip/i18n/nested/en_us.json": _json_text(
            {"nested": {"x": "y"}}
        ),
    }
    _, report_path, scan_report = _make_scan(
        jar_factory, tmp_path, {"statusskip.jar": files}
    )
    statuses = {
        item["path"]: item["status"] for item in scan_report["language_files"]
    }
    assert statuses["assets/statusskip/i18n/failed/en_us.json"] == "failed"
    assert statuses["assets/statusskip/i18n/encoding/en_us.json"] == "failed"
    assert statuses["assets/statusskip/i18n/review/en_us.lang"] == "needs_review"
    assert statuses["assets/statusskip/i18n/props/en_us.properties"] == "unsupported"
    assert statuses["assets/statusskip/i18n/nested/en_us.json"] == "non_standard_nested"

    included = tmp_path / "included"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(included),
                "--include-status",
                "failed,needs_review,unsupported,non_standard_nested",
            ]
        )
        == 0
    )
    payload = _results(included)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["skipped"] == 5
    assert payload["summary"]["failed"] == 0
    _assert_summary_consistent(payload)
    jobs_payload = _jobs(included)
    assert [job["key"] for job in jobs_payload["jobs"]] == ["greeting"]
    assert jobs_payload["total_items"] == 6

    skipped = [item for item in payload["results"] if item["status"] == "skipped"]
    reasons = {
        Path(item["source_path"]).name + "|" + Path(item["source_path"]).parent.name: item["skip_reason"]
        for item in skipped
    }
    assert reasons["en_us.json|failed"] == "parse_error"
    assert reasons["en_us.json|encoding"] == "encoding_error"
    assert reasons["en_us.lang|review"] == "needs_review"
    assert reasons["en_us.properties|props"] == "unsupported_format"
    assert reasons["en_us.json|nested"] == "nested_structure"
    assert all(item["key"] is None for item in skipped)
    assert all(item["translated_text"] is None for item in skipped)
    assert all(item["validation"]["passed"] is True for item in skipped)
    assert _draft(included, "statusskip", "zh_cn").is_file()

    # Without --include-status the excluded files are not translated and are
    # not emitted as skipped diagnostic entries.
    default = tmp_path / "default"
    assert run_cli(["translate", str(report_path), "--output", str(default)]) == 0
    default_payload = _results(default)
    assert default_payload["summary"]["translated"] == 1
    assert default_payload["summary"]["skipped"] == 0
    assert default_payload["summary"]["total_items"] == 1
    assert [item["key"] for item in default_payload["results"]] == ["greeting"]


def test_parse_escapes_source_is_never_drafted(jar_factory, tmp_path):
    """Req 12.2: a #PARSE_ESCAPES source is only skipped with needs_review."""

    _, report_path, _ = _make_scan(
        jar_factory,
        tmp_path,
        {
            "escapesmod.jar": {
                "META-INF/mods.toml": 'modId="escapesmod"\n',
                "assets/escapesmod/lang/en_us.lang": "#PARSE_ESCAPES\nkey:value\nkey2:value2\n",
            }
        },
    )
    output = tmp_path / "out"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--include-status",
                "needs_review",
            ]
        )
        == 1
    )
    payload = _results(output)
    assert payload["results"][0]["status"] == "skipped"
    assert payload["results"][0]["skip_reason"] == "needs_review"
    assert payload["summary"]["skipped"] == 1
    assert payload["summary"]["translated"] == 0
    assert not (output / "translated").exists()


def test_lang_draft_preserves_comments_layout_keys_and_line_endings(jar_factory, tmp_path):
    """Req 16/12.2: .lang non-key lines, indentation, raw keys and CRLF stay intact."""

    raw = (
        b"# comment line\r\n"
        b"\r\n"
        b"https://example.com\r\n"
        b"foo: bar\r\n"
        b"greeting=Hello from the language file\r\n"
        b"empty=\r\n"
        b"  indented.key=Indented value that is long enough\r\n"
        b"=invalid line is preserved\r\n"
        b"last.key=Last value without newline"
    )
    _, report_path, _ = _make_scan(
        jar_factory,
        tmp_path,
        {
            "langmod.jar": {
                "META-INF/mods.toml": 'modId="langmod"\n',
                "assets/langmod/lang/en_us.lang": raw,
            }
        },
    )
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    jobs_payload = _jobs(output)
    payload = _results(output)
    assert [job["key"] for job in jobs_payload["jobs"]] == [
        "greeting",
        "  indented.key",
        "last.key",
    ]
    assert jobs_payload["jobs"][1]["source_text"] == "Indented value that is long enough"
    assert payload["summary"]["translated"] == 3
    assert payload["summary"]["skipped"] == 1
    _assert_summary_consistent(payload)
    skipped = [item for item in payload["results"] if item["status"] == "skipped"]
    assert [(item["key"], item["skip_reason"]) for item in skipped] == [
        ("empty", "empty_value")
    ]
    draft_path = _draft(output, "langmod", "zh_cn", "lang")
    draft_bytes = draft_path.read_bytes()
    expected = (
        b"# comment line\r\n"
        b"\r\n"
        b"https://example.com\r\n"
        b"foo: bar\r\n"
        b"greeting=[ZH_CN] Hello from the language file\r\n"
        b"empty=\r\n"
        b"  indented.key=[ZH_CN] Indented value that is long enough\r\n"
        b"=invalid line is preserved\r\n"
        b"last.key=[ZH_CN] Last value without newline"
    )
    assert draft_bytes == expected
    assert b"\n" not in draft_bytes.replace(b"\r\n", b"")
    assert not draft_bytes.startswith(b"\xef\xbb\xbf")
    assert not draft_bytes.endswith(b"\n")


def test_lang_duplicate_keys_only_translate_final_value(jar_factory, tmp_path):
    """Req 17: duplicates translate only the last value but old lines stay in place."""

    raw = (
        "# duplicate-key source\n"
        "greeting=First old greeting\n"
        "other=Other translatable value here\n"
        "greeting=Final greeting value\n"
        "empty=\n"
    )
    _, report_path, scan_report = _make_scan(
        jar_factory,
        tmp_path,
        {
            "duplang.jar": {
                "META-INF/mods.toml": 'modId="duplang"\n',
                "assets/duplang/lang/en_us.lang": raw,
            }
        },
    )
    scan_file = {
        item["language"]: item for item in scan_report["language_files"]
    }["en_us"]
    assert scan_file["duplicate_keys"] == ["greeting"]
    assert scan_file["status"] == "ok_with_warnings"

    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    jobs_payload = _jobs(output)
    payload = _results(output)
    assert [job["key"] for job in jobs_payload["jobs"]] == ["greeting", "other"]
    assert jobs_payload["jobs"][0]["source_text"] == "Final greeting value"
    assert any(
        job["source_text"] == "First old greeting" for job in jobs_payload["jobs"]
    ) is False
    assert payload["summary"]["translated"] == 2
    assert payload["summary"]["skipped"] == 1
    _assert_summary_consistent(payload)
    draft = _draft(output, "duplang", "zh_cn", "lang").read_text(encoding="utf-8")
    assert draft == (
        "# duplicate-key source\n"
        "greeting=First old greeting\n"
        "other=[ZH_CN] Other translatable value here\n"
        "greeting=[ZH_CN] Final greeting value\n"
        "empty=\n"
    )


def test_existing_target_is_merged_preserving_target_only_keys(jar_factory, tmp_path):
    """Existing target content is merged per key instead of rejecting the file."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    target = _draft(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    old_bytes = b'{"owner":"existing draft"}\n'
    target.write_bytes(old_bytes)

    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    draft = _read_json(target)
    assert draft == {
        "owner": "existing draft",
        "greeting": "[ZH_CN] Hello there, welcome to the example mod!",
        "empty": "",
        "description": "[ZH_CN] " + LONG,
    }
    payload = _results(output)
    assert payload["summary"]["total_items"] == 3
    assert payload["summary"]["translated"] == 2
    assert payload["summary"]["cached"] == 0
    assert payload["summary"]["skipped"] == 1
    assert payload["summary"]["failed"] == 0
    _assert_summary_consistent(payload)
    assert all(item["key"] != "owner" for item in payload["results"])
    assert payload["target_classification"]["extra_target_keys"] == 1
    assert [job["key"] for job in _jobs(output)["jobs"]] == [
        "greeting",
        "description",
    ]
    assert _jobs(output)["total_items"] == 3
    assert _jobs(output)["translatable_items"] == 2
    backups = list((output / "backups").rglob("zh_cn.json"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == old_bytes
    assert len(_read_json(output / "translation_cache.json")["entries"]) == 2


def test_overwrite_target_backs_up_old_file_before_replacing(jar_factory, tmp_path):
    """Req 19/12.3: --overwrite-target keeps the old draft under backups/<timestamp>/."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    target = _draft(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    old_text = '{"old": "keep this backup"}\n'
    target.write_text(old_text, encoding="utf-8")

    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--overwrite-target",
            ]
        )
        == 0
    )
    assert target.read_text(encoding="utf-8") != old_text
    new_payload = _read_json(target)
    assert new_payload["greeting"].startswith("[ZH_CN] ")
    backups = list((output / "backups").rglob("zh_cn.json"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == old_text
    assert backups[0].parent.parent.name == "translated"
    assert backups[0].parent.name == "examplemod"
    assert len(backups[0].relative_to(output / "backups").parts) >= 2
    payload = _results(output)
    assert payload["summary"]["translated"] == 2
    assert payload["summary"]["skipped"] == 1
    _assert_summary_consistent(payload)


def test_partial_validation_failure_exits_zero_and_continues(
    jar_factory, tmp_path
):
    """Req 23: one failed validation item plus one success -> exit 0, other key continues."""

    values = {
        "good": "A sufficiently long good translation source.",
        "bad": "You have %s items in your inventory.",
    }
    _, report_path, _ = _basic_scan(jar_factory, tmp_path, values)

    class PartialBackend:
        def translate(self, item: TranslationItem) -> TranslationResult:
            if item.key == "bad":
                return TranslationResult(
                    translated_text="[ZH_CN] You have items in your inventory.",
                    model_name=MODEL_NAME,
                    prompt_version=PROMPT_VERSION,
                )
            return MockTranslator().translate(item)

    output = tmp_path / "out"
    assert (
        run_translation_command(
            TranslationOptions(input_path=report_path, output_dir=output),
            backend=PartialBackend(),
        )
        == 0
    )
    payload = _results(output)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 1
    assert payload["summary"]["skipped"] == 0
    assert payload["summary"]["validation_errors"] == 1
    _assert_summary_consistent(payload)
    by_key = {item["key"]: item for item in payload["results"]}
    assert by_key["good"]["status"] == "translated"
    assert by_key["bad"]["status"] == "failed"
    assert by_key["bad"]["cache_hit"] is False
    assert by_key["bad"]["translated_text"] == (
        "[ZH_CN] You have items in your inventory."
    )
    assert [error["code"] for error in by_key["bad"]["validation"]["errors"]] == [
        "placeholder_missing"
    ]
    assert payload["summary"]["validation_errors"] == sum(
        len(item["validation"]["errors"]) for item in payload["results"]
    )
    draft = _read_json(_draft(output))
    assert draft["good"] == "[ZH_CN] " + values["good"]
    assert draft["bad"] == values["bad"]
    cache_payload = _read_json(output / "translation_cache.json")
    assert len(cache_payload["entries"]) == 1
    assert next(iter(cache_payload["entries"].values()))["language_key"] == "good"
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "bad" in markdown
    assert "placeholder_missing" not in markdown  # Errors show human-readable messages.
    assert "source contains %s" in markdown


def test_all_translation_failures_exit_one(jar_factory, tmp_path):
    """Req 24: validation failures for every job -> exit 1 with failed results."""

    values = {
        "one": "First translatable value in this file.",
        "two": "Second translatable value in this file.",
    }
    _, report_path, _ = _basic_scan(jar_factory, tmp_path, values)

    class EmptyBackend:
        def translate(self, item: TranslationItem) -> TranslationResult:
            return TranslationResult(
                translated_text="   ",
                model_name=MODEL_NAME,
                prompt_version=PROMPT_VERSION,
            )

    output = tmp_path / "out"
    assert (
        run_translation_command(
            TranslationOptions(input_path=report_path, output_dir=output),
            backend=EmptyBackend(),
        )
        == 1
    )
    payload = _results(output)
    assert payload["summary"]["translated"] == 0
    assert payload["summary"]["cached"] == 0
    assert payload["summary"]["failed"] == 2
    assert payload["summary"]["validation_errors"] == 2
    _assert_summary_consistent(payload)
    assert all(item["status"] == "failed" for item in payload["results"])
    assert all(item["translated_text"] == "   " for item in payload["results"])
    assert all(
        item["validation"]["errors"][0]["code"] == "empty_translation"
        for item in payload["results"]
    )
    assert not _draft(output).exists()
    assert _read_json(output / "translation_cache.json")["entries"] == {}
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "empty_translation" not in markdown
    assert "empty or contains only whitespace" in markdown


def test_no_translatable_items_exit_one_and_report_zero_counts(jar_factory, tmp_path):
    """Req 24/exit codes: matching no modid produces empty reports and exit 1."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--modid",
                "no-such-mod",
            ]
        )
        == 1
    )
    jobs_payload = _jobs(output)
    payload = _results(output)
    assert jobs_payload["jobs"] == []
    assert jobs_payload["total_items"] == 0
    assert jobs_payload["translatable_items"] == 0
    assert jobs_payload["skipped_items"] == 0
    assert payload["summary"] == {
        "total_items": 0,
        "translated": 0,
        "cached": 0,
        "skipped": 0,
        "failed": 0,
        "validation_errors": 0,
        "validation_warnings": 0,
    }
    assert payload["results"] == []
    assert payload["source_language"] is None
    assert _read_json(output / "translation_cache.json")["entries"] == {}
    assert not (output / "translated").exists()
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "## Per Mod\n\n无" in markdown
    assert "## Errors\n\n无" in markdown
    assert "## Skipped Items\n\n无" in markdown
    assert "## Generated Drafts\n\n无" in markdown


def test_all_path_fields_use_posix_slashes(jar_factory, tmp_path):
    """Req 22: job/result path fields all use '/' and jobs reference the absolute JAR."""

    jars, report_path, _ = _basic_scan(jar_factory, tmp_path)
    jar = jars[0]
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    jobs_payload = _jobs(output)
    results_payload = _results(output)
    path_values: list[str] = []
    for job in jobs_payload["jobs"]:
        assert set(job) == {
            "modid",
            "source_language",
            "target_language",
            "jar",
            "source_path",
            "target_path",
            "format",
            "key",
            "source_text",
            "source_type",
            "context",
        }
        path_values.extend([job["jar"], job["source_path"], job["target_path"]])
    for result in results_payload["results"]:
        path_values.extend(
            [result["jar"], result["source_path"], result["target_path"]]
        )
    assert all(isinstance(value, str) for value in path_values)
    assert all("\\" not in value for value in path_values)
    assert jar.as_posix() in path_values
    assert "assets/examplemod/lang/en_us.json" in path_values
    assert "assets/examplemod/lang/zh_cn.json" in path_values
    # POSIX path fields persisted as JSON strings, not Windows separators.
    raw_results = (output / "translation_results.json").read_text(encoding="utf-8")
    assert jar.as_posix() in raw_results


def test_real_subprocess_translate_smoke(jar_factory, tmp_path):
    """Req 25: `python main.py translate` works as a real subprocess."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "subprocess-out"
    completed = subprocess.run(
        [
            sys.executable,
            str(MAIN),
            "translate",
            str(report_path),
            "--output",
            str(output),
            "--target-language",
            "zh_cn",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    for name in (
        "translation_jobs.json",
        "translation_results.json",
        "translation_summary.md",
        "translation_cache.json",
    ):
        assert (output / name).is_file(), name
    assert _draft(output).is_file()
    assert _read_json(_draft(output))["greeting"] == (
        "[ZH_CN] Hello there, welcome to the example mod!"
    )
    payload = _results(output)
    assert payload["summary"]["translated"] == 2
    assert payload["summary"]["skipped"] == 1
    assert "Translation finished: 2 translated" in completed.stdout


def test_original_jar_hash_size_mtime_and_mods_directory_unchanged(
    jar_factory, tmp_path
):
    """Req 26/28: translation never changes the JAR or writes inside mods."""

    jars, report_path, _ = _basic_scan(jar_factory, tmp_path)
    jar = jars[0]
    mods_dir = jar.parent
    before = _fingerprint(jar)
    before_names = sorted(item.name for item in mods_dir.iterdir())
    report_before = report_path.read_bytes()
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    assert _fingerprint(jar) == before
    assert jar.exists()
    assert sorted(item.name for item in mods_dir.iterdir()) == before_names
    assert not (mods_dir / "translated").exists()
    assert not (mods_dir / "translation_results.json").exists()
    assert report_path.read_bytes() == report_before


def test_translate_refuses_output_directly_in_source_jar_directory(
    jar_factory, tmp_path
):
    """Req 28: an output directory equal to the source JAR parent is rejected."""

    jars, report_path, _ = _basic_scan(jar_factory, tmp_path)
    jar = jars[0]
    mods_dir = jar.parent
    before_names = sorted(item.name for item in mods_dir.iterdir())
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(mods_dir),
            ]
        )
        == 1
    )
    assert sorted(item.name for item in mods_dir.iterdir()) == before_names
    assert not (mods_dir / "translation_results.json").exists()
    assert not (mods_dir / "translated").exists()


def test_translate_keeps_unrelated_files_in_existing_output_directory(
    jar_factory, tmp_path
):
    """File safety: only stage-2 output files are written; unrelated files survive."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "existing-out"
    output.mkdir()
    keep = output / "user-notes.txt"
    keep.write_text("do not touch this", encoding="utf-8")
    nested = output / "other"
    nested.mkdir()
    nested_keep = nested / "data.bin"
    nested_keep.write_bytes(b"preserve")
    (output / "translation_results.json").write_text("old placeholder", encoding="utf-8")

    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    assert keep.read_text(encoding="utf-8") == "do not touch this"
    assert nested_keep.read_bytes() == b"preserve"
    assert _read_json(output / "translation_results.json")["summary"]["translated"] == 2
    assert _draft(output).is_file()


def test_translate_does_not_overwrite_stage1_report_or_summary(jar_factory, tmp_path):
    """Req 27: a same-directory default translate leaves stage-1 files untouched."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    scan_dir = report_path.parent
    report_before = report_path.read_bytes()
    summary_before = (scan_dir / "scan_summary.md").read_bytes()
    assert run_cli(["translate", str(report_path), "--output", str(scan_dir)]) == 0
    assert report_path.read_bytes() == report_before
    assert (scan_dir / "scan_summary.md").read_bytes() == summary_before
    for name in (
        "translation_jobs.json",
        "translation_results.json",
        "translation_summary.md",
        "translation_cache.json",
    ):
        assert (scan_dir / name).is_file(), name
    assert (scan_dir / "translated" / "examplemod" / "zh_cn.json").is_file()


def test_rescan_same_output_refreshes_stage1_report(jar_factory, tmp_path):
    """Req 27: only explicit --rescan with the same output dir overwrites scan_report."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    scan_dir = report_path.parent
    tampered = _read_json(report_path)
    tampered["recommended_source_language"]["examplemod"]["language"] = "de_de"
    tampered_bytes = (
        json.dumps(tampered, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    report_path.write_bytes(tampered_bytes)

    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(scan_dir),
                "--rescan",
                "--max-depth",
                "5",
            ]
        )
        == 0
    )
    refreshed = _read_json(report_path)
    assert report_path.read_bytes() != tampered_bytes
    assert refreshed["recommended_source_language"]["examplemod"]["language"] == "en_us"
    assert (scan_dir / "scan_summary.md").is_file()
    assert _results(scan_dir)["source_language"] == "en_us"
    assert _draft(scan_dir, "examplemod", "zh_cn").is_file()


def test_rescan_to_new_output_keeps_original_stage1_report(jar_factory, tmp_path):
    """Req 27: --rescan into another output dir writes new scan files without touching original."""

    jars, report_path, _ = _basic_scan(jar_factory, tmp_path)
    jar = jars[0]
    original_report = report_path.read_bytes()
    original_summary = (report_path.parent / "scan_summary.md").read_bytes()
    other = tmp_path / "other-out"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(other),
                "--rescan",
            ]
        )
        == 0
    )
    assert report_path.read_bytes() == original_report
    assert (report_path.parent / "scan_summary.md").read_bytes() == original_summary
    assert (other / "scan_report.json").is_file()
    assert (other / "scan_summary.md").is_file()
    assert _read_json(other / "scan_report.json")["jars"][0]["path"] == jar.as_posix()
    assert _draft(other).is_file()


def test_rescan_from_folder_target_writes_scan_and_translation_outputs(
    jar_factory, tmp_path
):
    """--rescan also accepts a folder target and honours --max-depth."""

    _, _, _ = _basic_scan(jar_factory, tmp_path)
    jar_dir = tmp_path / "mods"
    output = tmp_path / "rescan-folder-out"
    assert (
        run_cli(
            [
                "translate",
                str(jar_dir),
                "--rescan",
                "--max-depth",
                "2",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert (output / "scan_report.json").is_file()
    payload = _results(output)
    assert payload["summary"]["translated"] == 2
    assert _draft(output).is_file()


def test_rescan_honours_max_depth_for_folder_target(jar_factory, tmp_path):
    """--rescan passes --max-depth through to the stage-1 directory walk."""

    jar_factory(
        "top.jar",
        {"assets/topmod/lang/en_us.json": _json_text({"a": LONG})},
    )
    jar_factory(
        "nested/deep.jar",
        {"assets/deepmod/lang/en_us.json": _json_text({"b": LONG})},
    )
    output = tmp_path / "depth-out"
    assert (
        run_cli(
            [
                "translate",
                str(tmp_path / "mods"),
                "--rescan",
                "--max-depth",
                "1",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    scan_report = _read_json(output / "scan_report.json")
    assert scan_report["summary"]["jar_count"] == 1
    assert scan_report["jars"][0]["modid"] == "topmod"
    assert _results(output)["summary"]["translated"] == 1
    assert _draft(output, "topmod", "zh_cn").is_file()
    assert not _draft(output, "deepmod", "zh_cn").exists()


def test_missing_invalid_or_malformed_scan_report_exits_one(tmp_path, capsys):
    """Req 24-ish/13.1: missing or invalid report input exits 1 before writing outputs."""

    missing = tmp_path / "missing-scan.json"
    missing_out = tmp_path / "missing-out"
    assert (
        run_cli(["translate", str(missing), "--output", str(missing_out)]) == 1
    )
    assert not missing_out.exists()
    assert "scan report not found" in capsys.readouterr().err

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not valid json", encoding="utf-8")
    malformed_out = tmp_path / "malformed-out"
    assert (
        run_cli(["translate", str(malformed), "--output", str(malformed_out)]) == 1
    )
    assert not malformed_out.exists()
    assert "invalid scan report JSON" in capsys.readouterr().err

    missing_fields = tmp_path / "missing-fields.json"
    missing_fields.write_text("{}", encoding="utf-8")
    fields_out = tmp_path / "fields-out"
    assert (
        run_cli(["translate", str(missing_fields), "--output", str(fields_out)]) == 1
    )
    assert not fields_out.exists()
    assert "language_files" in capsys.readouterr().err


def test_json_duplicate_keys_only_translate_final_value(jar_factory, tmp_path):
    """Req 9/5.2: JSON duplicate keys translate only the last value and collapse in output."""

    raw_json = (
        '{"greeting":"First old greeting text",'
        '"other":"Other translatable value here",'
        '"greeting":"Final greeting value"}'
    )
    _, report_path, scan_report = _make_scan(
        jar_factory,
        tmp_path,
        {
            "dupjson.jar": {
                "META-INF/mods.toml": 'modId="dupjson"\n',
                "assets/dupjson/lang/en_us.json": raw_json,
            }
        },
    )
    scan_file = {
        item["language"]: item for item in scan_report["language_files"]
    }["en_us"]
    assert scan_file["duplicate_keys"] == ["greeting"]
    assert scan_file["status"] == "ok_with_warnings"
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    jobs_payload = _jobs(output)
    assert [job["key"] for job in jobs_payload["jobs"]] == ["greeting", "other"]
    assert jobs_payload["jobs"][0]["source_text"] == "Final greeting value"
    assert all(
        job["source_text"] != "First old greeting text"
        for job in jobs_payload["jobs"]
    )
    draft = _read_json(_draft(output, "dupjson", "zh_cn"))
    assert list(draft) == ["greeting", "other"]
    assert draft["greeting"] == "[ZH_CN] Final greeting value"
    assert draft["other"] == "[ZH_CN] Other translatable value here"
    assert "First old greeting text" not in json.dumps(draft)
    assert _results(output)["summary"]["translated"] == 2
    # The untouched stage-1 report still carries duplicate_keys.
    assert (
        _read_json(report_path)["language_files"][0]["duplicate_keys"]
        == ["greeting"]
    )


def test_strict_placeholders_option_promotes_order_change_to_error(jar_factory, tmp_path):
    """CLI-level strict placeholder option: reordered placeholders are only a warning by default."""

    source = "You have %s items and %d coins."
    translated = "[ZH_CN] You have %d coins and %s items."
    _, report_path, _ = _basic_scan(jar_factory, tmp_path, {"placeholder": source})

    class ReorderingBackend:
        def translate(self, item: TranslationItem) -> TranslationResult:
            return TranslationResult(
                translated_text=translated,
                model_name=MODEL_NAME,
                prompt_version=PROMPT_VERSION,
            )

    normal_out = tmp_path / "normal"
    assert (
        run_translation_command(
            TranslationOptions(input_path=report_path, output_dir=normal_out),
            backend=ReorderingBackend(),
        )
        == 0
    )
    normal = _results(normal_out)
    assert normal["summary"]["translated"] == 1
    assert normal["summary"]["validation_errors"] == 0
    assert normal["summary"]["validation_warnings"] == 1
    normal_result = normal["results"][0]
    assert normal_result["status"] == "translated"
    assert normal_result["validation"]["errors"] == []
    assert normal_result["validation"]["warnings"][0]["code"] == "placeholder_count_mismatch"
    assert "order" in normal_result["validation"]["warnings"][0]["message"].lower()
    assert _draft(normal_out).is_file()

    strict_out = tmp_path / "strict"
    assert (
        run_translation_command(
            TranslationOptions(
                input_path=report_path,
                output_dir=strict_out,
                strict_placeholders=True,
            ),
            backend=ReorderingBackend(),
        )
        == 1
    )
    strict = _results(strict_out)
    assert strict["summary"]["translated"] == 0
    assert strict["summary"]["failed"] == 1
    assert strict["summary"]["validation_errors"] == 1
    strict_result = strict["results"][0]
    assert strict_result["status"] == "failed"
    assert strict_result["validation"]["passed"] is False
    assert strict_result["validation"]["errors"][0]["code"] == "placeholder_count_mismatch"
    assert not _draft(strict_out).exists()


def test_backend_exception_is_isolated_per_item_and_partial_success_exits_zero(
    jar_factory, tmp_path
):
    """A backend exception becomes one failed item; other items still succeed."""

    values = {
        "good": "A sufficiently long good source text.",
        "bad": "This item makes the backend raise an exception.",
    }
    _, report_path, _ = _basic_scan(jar_factory, tmp_path, values)

    class FlakyBackend:
        def translate(self, item: TranslationItem) -> TranslationResult:
            if item.key == "bad":
                raise RuntimeError("simulated backend outage")
            return MockTranslator().translate(item)

    output = tmp_path / "out"
    assert (
        run_translation_command(
            TranslationOptions(input_path=report_path, output_dir=output),
            backend=FlakyBackend(),
        )
        == 0
    )
    payload = _results(output)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 1
    by_key = {item["key"]: item for item in payload["results"]}
    assert by_key["good"]["status"] == "translated"
    assert by_key["bad"]["status"] == "failed"
    assert by_key["bad"]["translated_text"] is None
    assert "simulated backend outage" in by_key["bad"]["error"]
    assert by_key["bad"]["validation"]["passed"] is False
    _assert_summary_consistent(payload)
    draft = _read_json(_draft(output))
    assert draft["good"] == "[ZH_CN] " + values["good"]
    assert draft["bad"] == values["bad"]
    assert len(_read_json(output / "translation_cache.json")["entries"]) == 1
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "simulated backend outage" in markdown


@pytest.mark.parametrize(
    "raw_json",
    [
        r'{"good":"A sufficiently long source value.", "bad":"\ud800"}',
        r'{"\ud800":"A sufficiently long source value.", "good":"Another sufficiently long value."}',
    ],
    ids=["surrogate-value", "surrogate-key"],
)
def test_json_lone_surrogate_source_is_skipped_safely(
    jar_factory, tmp_path, raw_json
):
    """JSON escaped lone surrogates must not crash report/cache writers."""

    _, report_path, scan_report = _make_scan(
        jar_factory,
        tmp_path,
        {
            "surrogatemod.jar": {
                "META-INF/mods.toml": 'modId="surrogatemod"\n',
                "assets/surrogatemod/lang/en_us.json": raw_json,
            }
        },
    )
    assert scan_report["language_files"][0]["status"] == "ok"
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 1
    # Every output report is valid UTF-8 JSON; nothing crashed.
    payload = _results(output)
    _jobs(output)
    assert payload["summary"]["skipped"] == 1
    assert payload["summary"]["translated"] == 0
    assert payload["summary"]["failed"] == 0
    _assert_summary_consistent(payload)
    result = payload["results"][0]
    assert result["status"] == "skipped"
    assert result["skip_reason"] == "encoding_error"
    assert result["key"] is None
    assert _jobs(output)["jobs"] == []
    assert _read_json(output / "translation_cache.json")["entries"] == {}
    assert not (output / "translated").exists()
    assert (output / "translation_summary.md").read_text(encoding="utf-8").startswith(
        "# Translation Summary"
    )


def test_backend_surrogate_result_is_failed_and_reports_stay_valid(
    jar_factory, tmp_path
):
    """A custom backend returning a lone surrogate becomes a safe failed item."""

    values = {
        "good": "A sufficiently long good source value.",
        "bad": "A sufficiently long source value that will get a bad translation.",
    }
    _, report_path, _ = _basic_scan(jar_factory, tmp_path, values)

    class SurrogateBackend:
        def translate(self, item: TranslationItem) -> TranslationResult:
            if item.key == "bad":
                return TranslationResult(
                    translated_text="[ZH_CN] broken \ud800 text",
                    model_name=MODEL_NAME,
                    prompt_version=PROMPT_VERSION,
                )
            return MockTranslator().translate(item)

    output = tmp_path / "out"
    assert (
        run_translation_command(
            TranslationOptions(input_path=report_path, output_dir=output),
            backend=SurrogateBackend(),
        )
        == 0
    )
    payload = _results(output)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 1
    assert payload["summary"]["validation_errors"] == 1
    _assert_summary_consistent(payload)
    by_key = {item["key"]: item for item in payload["results"]}
    bad = by_key["bad"]
    assert bad["status"] == "failed"
    assert bad["validation"]["passed"] is False
    assert [error["code"] for error in bad["validation"]["errors"]] == [
        "invalid_json_string"
    ]
    assert isinstance(bad["translated_text"], str)
    assert bad["translated_text"].encode("utf-8")
    assert "broken" in bad["translated_text"]
    draft = _read_json(_draft(output))
    assert draft["good"] == "[ZH_CN] " + values["good"]
    assert draft["bad"] == values["bad"]
    assert len(_read_json(output / "translation_cache.json")["entries"]) == 1


def test_cache_file_conflicts_with_protected_reports_are_rejected(
    jar_factory, tmp_path
):
    """A custom cache path may never replace stage-1 or stage-2 reports/summaries."""

    jars, report_path, _ = _basic_scan(jar_factory, tmp_path)
    mods_dir = jars[0].parent
    scan_dir = report_path.parent
    report_before = report_path.read_bytes()
    summary_before = (scan_dir / "scan_summary.md").read_bytes()
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(scan_dir),
                "--cache-file",
                str(scan_dir / "scan_summary.md"),
            ]
        )
        == 1
    )
    assert report_path.read_bytes() == report_before
    assert (scan_dir / "scan_summary.md").read_bytes() == summary_before
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(scan_dir),
                "--cache-file",
                str(scan_dir / "scan_report.json"),
            ]
        )
        == 1
    )
    assert report_path.read_bytes() == report_before

    for name in (
        "translation_jobs.json",
        "translation_results.json",
        "translation_summary.md",
    ):
        output = tmp_path / f"protected-{name}"
        assert (
            run_cli(
                [
                    "translate",
                    str(report_path),
                    "--output",
                    str(output),
                    "--cache-file",
                    str(output / name),
                ]
            )
            == 1
        )
        assert not output.exists()

    # A cache inside a --rescan input folder is also forbidden.
    folder_out = tmp_path / "folder-out"
    assert (
        run_cli(
            [
                "translate",
                str(mods_dir),
                "--rescan",
                "--output",
                str(folder_out),
                "--cache-file",
                str(mods_dir / "translation_cache.json"),
            ]
        )
        == 1
    )
    assert not (mods_dir / "translation_cache.json").exists()
    assert not folder_out.exists()

    # A cache file that would itself be a draft target is rejected too.
    draft_out = tmp_path / "draft-cache-out"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(draft_out),
                "--cache-file",
                str(draft_out / "translated" / "examplemod" / "zh_cn.json"),
            ]
        )
        == 1
    )
    assert not (draft_out / "translated" / "examplemod" / "zh_cn.json").exists()
    assert not (draft_out / "translation_results.json").exists()
    assert not draft_out.exists()

    # The same conflict during --rescan must not write scan reports first.
    rescan_out = tmp_path / "rescan-draft-cache-out"
    assert (
        run_cli(
            [
                "translate",
                str(mods_dir),
                "--rescan",
                "--output",
                str(rescan_out),
                "--cache-file",
                str(rescan_out / "translated" / "examplemod" / "zh_cn.json"),
            ]
        )
        == 1
    )
    assert not rescan_out.exists()


def test_force_translate_merges_into_existing_target_and_writes_cache(
    jar_factory, tmp_path
):
    """--force-translate retranslates source keys while preserving target-only keys."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    target = _draft(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    old_text = '{"owner": "existing different target"}\n'
    target.write_text(old_text, encoding="utf-8")

    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--force-translate",
            ]
        )
        == 0
    )
    draft = _read_json(target)
    assert draft["owner"] == "existing different target"
    assert draft["greeting"].startswith("[ZH_CN] ")
    assert draft["description"].startswith("[ZH_CN] ")
    assert draft["empty"] == ""
    payload = _results(output)
    assert payload["summary"]["translated"] == 2
    assert payload["summary"]["cached"] == 0
    assert payload["summary"]["total_items"] == 3
    assert payload["summary"]["skipped"] == 1
    assert [job["key"] for job in _jobs(output)["jobs"]] == [
        "greeting",
        "description",
    ]
    assert payload["target_classification"]["existing_target_keys"] == 1
    assert payload["target_classification"]["planned_items"] == 2
    old_backups = list((output / "backups").rglob("zh_cn.json"))
    assert len(old_backups) == 1
    assert old_backups[0].read_text(encoding="utf-8") == old_text
    cache_payload = _read_json(output / "translation_cache.json")
    assert len(cache_payload["entries"]) == 2
    assert all(
        entry["translated_text"].startswith("[ZH_CN] ")
        for entry in cache_payload["entries"].values()
    )
    assert set(cache_payload["entries"]) == {
        make_cache_key(
            "examplemod",
            "greeting",
            "Hello there, welcome to the example mod!",
            "zh_cn",
            MODEL_NAME,
            PROMPT_VERSION,
        ),
        make_cache_key(
            "examplemod",
            "description",
            LONG,
            "zh_cn",
            MODEL_NAME,
            PROMPT_VERSION,
        ),
    }


def test_empty_highest_priority_source_falls_back_to_next_eligible_file(
    jar_factory, tmp_path
):
    """A usable lower-priority same-language file is not hidden by an empty primary."""

    files = {
        "META-INF/mods.toml": 'modId="fallbackmod"\n',
        "assets/fallbackmod/lang/en_us.json": _json_text(
            {"empty": "", "nil": None, "blank": "   "}
        ),
        "assets/fallbackmod/i18n/en_us.json": _json_text(
            {"greeting": "A valid fallback greeting from the custom path."}
        ),
    }
    _, report_path, scan_report = _make_scan(
        jar_factory, tmp_path, {"fallbackmod.jar": files}
    )
    assert scan_report["recommended_source_language"]["fallbackmod"]["language"] == "en_us"
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    jobs_payload = _jobs(output)
    payload = _results(output)
    assert [job["key"] for job in jobs_payload["jobs"]] == ["greeting"]
    assert jobs_payload["jobs"][0]["source_path"] == "assets/fallbackmod/i18n/en_us.json"
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["skipped"] == 0
    _assert_summary_consistent(payload)
    assert _read_json(_draft(output, "fallbackmod", "zh_cn")) == {
        "greeting": "[ZH_CN] A valid fallback greeting from the custom path."
    }


def test_include_status_reports_excluded_files_from_other_languages(
    jar_factory, tmp_path
):
    """--include-status covers scoped files beyond the selected source language."""

    files = {
        "META-INF/mods.toml": 'modId="mixedstatus"\n',
        "assets/mixedstatus/lang/en_us.json": _json_text(
            {"greeting": "Hello from the primary English source!"}
        ),
        "assets/mixedstatus/lang/de_de.json": "{broken German json",
    }
    _, report_path, scan_report = _make_scan(
        jar_factory, tmp_path, {"mixedstatus.jar": files}
    )
    assert scan_report["recommended_source_language"]["mixedstatus"]["language"] == "en_us"
    default_out = tmp_path / "default"
    assert run_cli(["translate", str(report_path), "--output", str(default_out)]) == 0
    assert _results(default_out)["summary"]["total_items"] == 1
    assert _results(default_out)["summary"]["skipped"] == 0

    included = tmp_path / "included"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(included),
                "--include-status",
                "failed",
            ]
        )
        == 0
    )
    payload = _results(included)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["skipped"] == 1
    _assert_summary_consistent(payload)
    # Diagnostic skips from another language do not change the selected source.
    assert _jobs(included)["source_language"] == "en_us"
    assert payload["source_language"] == "en_us"
    skipped = [item for item in payload["results"] if item["status"] == "skipped"]
    assert len(skipped) == 1
    assert skipped[0]["source_language"] == "de_de"
    assert skipped[0]["source_path"] == "assets/mixedstatus/lang/de_de.json"
    assert skipped[0]["skip_reason"] == "parse_error"
    assert _draft(included, "mixedstatus", "zh_cn").is_file()
    markdown = (included / "translation_summary.md").read_text(encoding="utf-8")
    assert "- Source language: en_us" in markdown
    assert "- Source language: mixed" not in markdown
    assert "### mixedstatus\n- Source: en_us" in markdown


def test_cache_entry_with_extra_sensitive_field_is_treated_as_corrupt(
    jar_factory, tmp_path
):
    """Unknown cache entry fields (e.g. api_key) are rejected and never re-persisted."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    cache_path = output / "translation_cache.json"
    payload = _read_json(cache_path)
    for entry in payload["entries"].values():
        entry["api_key"] = "SECRET-TOKEN"
    cache_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    shutil.rmtree(output / "translated")
    (output / "translation_results.json").unlink()
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    result = _results(output)
    assert result["summary"]["translated"] == 2
    assert result["summary"]["cached"] == 0
    backups = list(output.glob("translation_cache.corrupt-*.json"))
    assert len(backups) == 1
    assert "SECRET-TOKEN" in backups[0].read_text(encoding="utf-8")
    rebuilt = _read_json(cache_path)
    assert len(rebuilt["entries"]) == 2
    for entry in rebuilt["entries"].values():
        assert len(entry) == 9
        assert "api_key" not in entry
    assert "SECRET-TOKEN" not in cache_path.read_text(encoding="utf-8")
    assert _draft(output).is_file()


def test_cache_rejects_invalid_created_at_on_load(tmp_path):
    """Invalid timestamps make an entry corrupt so it is not reused."""

    path = tmp_path / "translation_cache.json"
    cache = TranslationCache(path)
    cache.put("examplemod", "greeting", "Hello world", "zh_cn", "[ZH_CN] Hello world")
    cache.save()
    payload = _read_json(path)
    key = next(iter(payload["entries"]))
    payload["entries"][key]["created_at"] = "definitely not a timestamp"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    loaded = TranslationCache(path)
    assert loaded.corrupt is True
    assert loaded.entries == {}
    loaded.save()
    backups = list(tmp_path.glob("translation_cache.corrupt-*.json"))
    assert len(backups) == 1
    assert _read_json(path)["entries"] == {}

    # Timezone-naive timestamps are not valid either (ISO timezone required).
    naive_path = tmp_path / "naive_cache.json"
    naive = TranslationCache(naive_path)
    naive.put("examplemod", "greeting", "Hello world", "zh_cn", "[ZH_CN] Hello world")
    naive.save()
    naive_payload = _read_json(naive_path)
    naive_key = next(iter(naive_payload["entries"]))
    naive_payload["entries"][naive_key]["created_at"] = "2026-01-01T00:00:00"
    naive_path.write_text(
        json.dumps(naive_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    naive_loaded = TranslationCache(naive_path)
    assert naive_loaded.corrupt is True
    assert naive_loaded.entries == {}


def test_default_recommendations_with_multiple_languages_use_mixed_top_source(
    jar_factory, tmp_path
):
    """Top-level source_language is 'mixed' when mods have different defaults."""

    jars, report_path, scan_report = _make_scan(
        jar_factory,
        tmp_path,
        {
            "one.jar": {
                "META-INF/mods.toml": 'modId="one"\n',
                "assets/one/lang/en_us.json": _json_text(
                    {
                        "a": "A first English value for the one module.",
                        "b": "A second English value for the one module.",
                    }
                ),
                "assets/one/lang/de_de.json": _json_text(
                    {"a": "Ein ausreichend langer deutscher Wert."}
                ),
            },
            "two.jar": {
                "META-INF/mods.toml": 'modId="two"\n',
                "assets/two/lang/de_de.json": _json_text(
                    {
                        "a": "Ein erster deutscher Wert für das zweite Modul.",
                        "b": "Ein zweiter deutscher Wert für das zweite Modul.",
                    }
                ),
                "assets/two/lang/en_us.json": _json_text(
                    {"a": "A single English value for the two module."}
                ),
            },
        },
    )
    assert scan_report["recommended_source_language"]["one"]["language"] == "en_us"
    assert scan_report["recommended_source_language"]["two"]["language"] == "de_de"
    output = tmp_path / "out"
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    jobs_payload = _jobs(output)
    payload = _results(output)
    assert jobs_payload["source_language"] == "mixed"
    assert payload["source_language"] == "mixed"
    assert {
        (job["modid"], job["source_language"]) for job in jobs_payload["jobs"]
    } == {("one", "en_us"), ("two", "de_de")}
    assert payload["summary"]["translated"] == 4
    _assert_summary_consistent(payload)
    one_draft = _read_json(_draft(output, "one", "zh_cn"))
    assert one_draft["a"].startswith("[ZH_CN] A first English")
    assert one_draft["b"].startswith("[ZH_CN] A second English")
    two_draft = _read_json(_draft(output, "two", "zh_cn"))
    assert two_draft["a"].startswith("[ZH_CN] Ein erster deutscher")
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "- Source language: mixed" in markdown


def test_explicit_source_language_without_matching_files_yields_empty_reports(
    jar_factory, tmp_path
):
    """An explicit source language that matches no files excludes the modid."""

    _, report_path, _ = _basic_scan(jar_factory, tmp_path)
    output = tmp_path / "out"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--source-language",
                "de_de",
            ]
        )
        == 1
    )
    payload = _results(output)
    assert payload["source_language"] == "de_de"
    assert payload["summary"] == {
        "total_items": 0,
        "translated": 0,
        "cached": 0,
        "skipped": 0,
        "failed": 0,
        "validation_errors": 0,
        "validation_warnings": 0,
    }
    assert payload["results"] == []
    assert _jobs(output)["jobs"] == []
    assert not (output / "translated").exists()
    assert _read_json(output / "translation_cache.json")["entries"] == {}


def test_rescan_accepts_a_jar_path_as_target(jar_factory, tmp_path):
    """--rescan may be given a JAR directly and produces a fresh scan report."""

    jars, _, _ = _basic_scan(jar_factory, tmp_path)
    jar = jars[0]
    output = tmp_path / "jar-rescan-out"
    assert (
        run_cli(
            [
                "translate",
                str(jar),
                "--rescan",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert (output / "scan_report.json").is_file()
    assert _read_json(output / "scan_report.json")["jars"][0]["path"] == jar.as_posix()
    assert _results(output)["summary"]["translated"] == 2
    assert _draft(output).is_file()


def test_strict_placeholders_cli_flag_marks_reordered_translation_failed(
    jar_factory, tmp_path, monkeypatch
):
    """The real CLI accepts --strict-placeholders and upgrades order warnings."""

    source = "You have %s items and %d coins."
    reordered = "[ZH_CN] You have %d coins and %s items."
    _, report_path, _ = _basic_scan(jar_factory, tmp_path, {"placeholder": source})

    def reorder(self, item):
        return TranslationResult(
            translated_text=reordered,
            model_name=MODEL_NAME,
            prompt_version=PROMPT_VERSION,
        )

    monkeypatch.setattr(MockTranslator, "translate", reorder)
    output = tmp_path / "strict-cli"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--strict-placeholders",
            ]
        )
        == 1
    )
    payload = _results(output)
    assert payload["summary"]["failed"] == 1
    result = payload["results"][0]
    assert result["status"] == "failed"
    assert result["validation"]["errors"][0]["code"] == "placeholder_count_mismatch"
    assert not _draft(output).exists()
