"""Stage-1 automated tests.

The numbered sections map back to the 51 required test scenarios in the task
brief.  Every archive is built dynamically in ``tmp_path`` by the
``jar_factory`` fixture from conftest.py; no binary JAR is stored in the repo.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import charset_normalizer
import pytest

from main import run_cli
from src import jar_scanner as jar_scanner_module
from src.jar_scanner import discover_jars, scan_paths
from src.language_selector import select_primary_file
from src.report import render_summary, write_reports


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAIN = PROJECT_ROOT / "main.py"


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def _files_by_path(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["path"]: item for item in report["language_files"]}


def _only_file(report: dict[str, Any]) -> dict[str, Any]:
    assert len(report["language_files"]) == 1
    return report["language_files"][0]


def _write_broken_jar(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"this is definitely not a zip archive")
    return path


class _FakeBest:
    def __init__(self, encoding: str, percent_coherence: float) -> None:
        self.encoding = encoding
        self.percent_coherence = percent_coherence


class _FakeMatches:
    def __init__(self, best: _FakeBest | None) -> None:
        self._best = best

    def best(self) -> _FakeBest | None:
        return self._best


def _patch_detector(
    monkeypatch: pytest.MonkeyPatch,
    *,
    encoding: str,
    percent_coherence: float,
) -> None:
    monkeypatch.setattr(
        charset_normalizer,
        "from_bytes",
        lambda data: _FakeMatches(_FakeBest(encoding, percent_coherence)),
    )


# ---------------------------------------------------------------------------
# Path detection, basic parsing and report schema
# ---------------------------------------------------------------------------


def test_standard_json_and_fixed_report_schema(jar_factory, tmp_path):
    """Req 1: standard assets/<modid>/lang/*.json and the fixed schema."""

    jar = jar_factory(
        "examplemod.jar",
        {
            "assets/examplemod/lang/en_us.json": _json(
                {"a": "A", "b": "B", "c": "C", "d": "D", "e": ""}
            )
        },
    )
    report = scan_paths([jar])

    assert set(report) == {
        "jars",
        "language_files",
        "modid_language_coverage",
        "recommended_source_language",
        "duplicate_modids",
        "failed_jars",
        "low_confidence_encodings",
        "summary",
    }
    assert report["jars"] == [
        {
            "path": jar.as_posix(),
            "modid": "examplemod",
            "modid_source": "path",
            "status": "ok",
            "error": None,
        }
    ]

    record = _only_file(report)
    assert set(record) == {
        "jar",
        "path",
        "modid",
        "path_type",
        "language",
        "format",
        "encoding",
        "encoding_confidence",
        "key_count",
        "non_empty_count",
        "empty_count",
        "duplicate_keys",
        "invalid_values",
        "parse_errors",
        "status",
    }
    assert record == {
        "jar": jar.as_posix(),
        "path": "assets/examplemod/lang/en_us.json",
        "modid": "examplemod",
        "path_type": "standard",
        "language": "en_us",
        "format": "json",
        "encoding": "utf-8",
        "encoding_confidence": 1.0,
        "key_count": 5,
        "non_empty_count": 4,
        "empty_count": 1,
        "duplicate_keys": [],
        "invalid_values": [],
        "parse_errors": [],
        "status": "ok",
    }
    assert report["modid_language_coverage"] == {
        "examplemod": [
            {
                "language": "en_us",
                "coverage": 0.8,
                "non_empty_count": 4,
                "file_count": 1,
                "total_file_count": 1,
                "is_recommended": True,
            }
        ]
    }
    assert report["recommended_source_language"] == {
        "examplemod": {
            "language": "en_us",
            "coverage": 0.8,
            "non_empty_count": 4,
            "reason": "highest coverage",
        }
    }
    assert report["duplicate_modids"] == []
    assert report["failed_jars"] == []
    assert report["low_confidence_encodings"] == []
    assert report["summary"] == {
        "jar_count": 1,
        "language_file_count": 1,
        "failed_jar_count": 0,
        "needs_review_count": 0,
    }


def test_standard_legacy_lang_uses_equals_only(jar_factory):
    """Req 2: legacy .lang parsing with comments, empty values and '=' in values."""

    jar = jar_factory(
        "legacy.jar",
        {
            "assets/legacy/lang/en_us.lang": (
                "# comment containing = is still a comment\n"
                "hello=Hello World\n"
                "empty=\n"
                "spaces=   \n"
                "math=a=b=c\n"
                "no equals here\n"
                "foo: bar\n"
            )
        },
    )
    record = _only_file(scan_paths([jar]))
    assert record["path"] == "assets/legacy/lang/en_us.lang"
    assert record["format"] == "lang"
    assert record["language"] == "en_us"
    assert record["encoding"] == "utf-8"
    assert record["encoding_confidence"] == 1.0
    assert record["key_count"] == 4
    assert record["non_empty_count"] == 2
    assert record["empty_count"] == 2
    assert record["duplicate_keys"] == []
    assert record["parse_errors"] == []
    assert record["status"] == "ok"


def test_data_lang_json_is_data_path(jar_factory):
    """Req 3: data/<modid>/lang/*.json is recognised as data_path."""

    jar = jar_factory(
        "data-mod.jar",
        {"data/datamod/lang/en_us.json": _json({"greeting": "Hello"})},
    )
    report = scan_paths([jar])
    assert report["jars"][0]["modid"] == "datamod"
    assert report["jars"][0]["modid_source"] == "path"
    record = _only_file(report)
    assert record["path_type"] == "data_path"
    assert record["modid"] == "datamod"
    assert record["status"] == "ok"
    assert report["recommended_source_language"]["datamod"]["language"] == "en_us"


def test_custom_assets_i18n_is_custom(jar_factory):
    """Req 4: assets/<modid>/i18n file is custom, not standard/data_path."""

    jar = jar_factory(
        "custom-i18n.jar",
        {"assets/custommod/i18n/en_us.json": _json({"greeting": "Hello"})},
    )
    record = _only_file(scan_paths([jar]))
    assert record["path_type"] == "custom"
    assert record["modid"] == "custommod"
    assert record["language"] == "en_us"
    assert record["status"] == "ok"


def test_custom_other_asset_subdirectories_are_scanned(jar_factory):
    """Path_type boundary: arbitrary assets namespace subdirectories are custom."""

    jar = jar_factory(
        "custom-other.jar",
        {
            "assets/othermod/misc/deep/locale/de_de.json": _json({"a": "A"}),
            "assets/othermod/translations/fr_fr.lang": "a=Un\n",
            "assets/othermod/en_us.json": _json({"ignored": "directly under modid"}),
        },
    )
    report = scan_paths([jar])
    files = _files_by_path(report)
    assert set(files) == {
        "assets/othermod/misc/deep/locale/de_de.json",
        "assets/othermod/translations/fr_fr.lang",
    }
    assert files["assets/othermod/misc/deep/locale/de_de.json"]["path_type"] == "custom"
    assert files["assets/othermod/translations/fr_fr.lang"]["path_type"] == "custom"
    assert files["assets/othermod/translations/fr_fr.lang"]["format"] == "lang"


def test_no_en_us_recommends_most_complete_other_language(jar_factory):
    """Req 5: recommendation is coverage-based, never a hard-coded en_us choice."""

    jar = jar_factory(
        "german-mod.jar",
        {
            "assets/germanmod/lang/de_de.json": _json({"a": "A", "b": "B"}),
            "assets/germanmod/lang/fr_fr.json": _json({"a": "A"}),
        },
    )
    report = scan_paths([jar])
    candidates = report["modid_language_coverage"]["germanmod"]
    assert [item["language"] for item in candidates] == ["de_de", "fr_fr"]
    assert candidates[0]["coverage"] == 1.0
    assert candidates[0]["non_empty_count"] == 2
    assert candidates[0]["is_recommended"] is True
    assert candidates[1]["coverage"] == 0.5
    assert candidates[1]["non_empty_count"] == 1
    assert candidates[1]["is_recommended"] is False
    assert report["recommended_source_language"]["germanmod"] == {
        "language": "de_de",
        "coverage": 1.0,
        "non_empty_count": 2,
        "reason": "highest coverage",
    }
    assert "en_us" not in {item["language"] for item in candidates}


@pytest.mark.parametrize("folder", ["i18n", "locale", "locales", "translations"])
def test_top_level_language_directories_are_inferred_and_use_main_modid(
    jar_factory, folder
):
    """Req 22/35: top-level language dirs belong to the JAR's main modid."""

    jar = jar_factory(
        f"top-{folder}.jar",
        {
            "META-INF/mods.toml": 'modLoader="javafml"\n[[mods]]\nmodId="topmod"\n',
            f"{folder}/en_us.json": _json({"hello": "Hello"}),
            f"{folder}/nested/de_de.json": _json({"hello": "Hallo"}),
        },
    )
    report = scan_paths([jar])
    assert report["jars"][0]["modid"] == "topmod"
    assert report["jars"][0]["modid_source"] == "mods.toml"
    records = _files_by_path(report)
    assert set(records) == {f"{folder}/en_us.json", f"{folder}/nested/de_de.json"}
    for record in records.values():
        assert record["path_type"] == "inferred_path"
        assert record["modid"] == "topmod"
    assert set(report["recommended_source_language"]) == {"topmod"}


def test_uppercase_filename_is_normalised_to_lowercase_language(jar_factory):
    """Req 21: EN_US.JSON is recognised as en_us; its JAR path stays intact."""

    jar = jar_factory(
        "uppercase.jar",
        {"assets/UpperMod/lang/EN_US.JSON": _json({"a": "A"})},
    )
    report = scan_paths([jar])
    record = _only_file(report)
    assert record["path"] == "assets/UpperMod/lang/EN_US.JSON"
    assert record["language"] == "en_us"
    assert record["modid"] == "UpperMod"
    assert record["path_type"] == "standard"
    assert record["format"] == "json"
    assert report["jars"][0]["modid"] == "UpperMod"


def test_data_non_lang_subdirectories_are_not_scanned(jar_factory):
    """Req 45: data/<modid>/i18n and other non-lang dirs are out of bounds."""

    jar = jar_factory(
        "data-boundary.jar",
        {
            "data/boundary/i18n/en_us.json": _json({"a": "A"}),
            "data/boundary/locale/en_us.json": _json({"a": "A"}),
            "data/boundary/locales/en_us.json": _json({"a": "A"}),
            "data/boundary/translations/en_us.json": _json({"a": "A"}),
            "data/boundary/config/en_us.json": _json({"a": "A"}),
            "assets/boundary/lang/de_de.json": _json({"a": "A"}),
        },
    )
    report = scan_paths([jar])
    paths = [item["path"] for item in report["language_files"]]
    assert paths == ["assets/boundary/lang/de_de.json"]
    assert report["jars"][0]["modid"] == "boundary"
    assert report["jars"][0]["modid_source"] == "path"
    assert report["modid_language_coverage"].keys() == {"boundary"}
    assert {item["path_type"] for item in report["language_files"]} == {"standard"}


def test_properties_unsupported_and_included_in_total_file_count(jar_factory):
    """Req 20: .properties is recorded as unsupported and not used for coverage."""

    jar = jar_factory(
        "props.jar",
        {
            "assets/propsmod/lang/en_us.properties": "a=Hello\n",
            "assets/propsmod/lang/de_de.json": _json({"a": "Hallo"}),
        },
    )
    report = scan_paths([jar])
    files = _files_by_path(report)
    props = files["assets/propsmod/lang/en_us.properties"]
    assert props["format"] == "properties"
    assert props["status"] == "unsupported"
    assert props["encoding"] is None
    assert props["encoding_confidence"] is None
    assert props["key_count"] == 0
    assert props["non_empty_count"] == 0
    assert props["empty_count"] == 0
    assert props["duplicate_keys"] == []
    assert props["invalid_values"] == []
    assert props["parse_errors"] == []
    assert props["language"] == "en_us"
    assert props["path_type"] == "standard"

    coverage = {
        item["language"]: item
        for item in report["modid_language_coverage"]["propsmod"]
    }
    assert coverage["en_us"]["coverage"] == 0.0
    assert coverage["en_us"]["file_count"] == 0
    assert coverage["en_us"]["total_file_count"] == 1
    assert coverage["en_us"]["is_recommended"] is False
    assert coverage["de_de"]["coverage"] == 1.0
    assert coverage["de_de"]["file_count"] == 1
    assert coverage["de_de"]["total_file_count"] == 1
    assert report["recommended_source_language"]["propsmod"]["language"] == "de_de"
    assert report["low_confidence_encodings"] == []


# ---------------------------------------------------------------------------
# JSON parser and encodings
# ---------------------------------------------------------------------------


def test_corrupt_json_does_not_abort_jar_scan(jar_factory):
    """Req 8: one malformed JSON file fails locally; other files still parse."""

    jar = jar_factory(
        "mixed-json.jar",
        {
            "assets/mixed/lang/en_us.json": b'{\n  "a": "ok",\n  "b": [1, 2,\n}\n',
            "assets/mixed/lang/de_de.json": _json({"a": "ok", "b": "gut"}),
        },
    )
    report = scan_paths([jar])
    assert report["jars"][0]["status"] == "ok"
    files = _files_by_path(report)
    broken = files["assets/mixed/lang/en_us.json"]
    assert broken["status"] == "failed"
    assert broken["encoding"] == "utf-8"
    assert broken["encoding_confidence"] == 1.0
    assert broken["key_count"] == 0
    assert broken["non_empty_count"] == 0
    assert broken["empty_count"] == 0
    assert broken["duplicate_keys"] == []
    assert broken["invalid_values"] == []
    assert len(broken["parse_errors"]) == 1
    assert broken["parse_errors"][0]["type"] == "json_decode_error"
    assert broken["parse_errors"][0]["message"]
    assert broken["parse_errors"][0]["line"] >= 1
    assert broken["parse_errors"][0]["column"] >= 1
    assert files["assets/mixed/lang/de_de.json"]["status"] == "ok"
    assert report["recommended_source_language"]["mixed"]["language"] == "de_de"


def test_json_syntax_error_keeps_utf8_and_confidence_one(jar_factory):
    """Req 40: decoded-but-malformed JSON records utf-8 with confidence 1.0."""

    malformed = '{\n  "a": "ok",\n  "b": \n}\n'
    with pytest.raises(json.JSONDecodeError) as caught:
        json.loads(malformed)
    expected = caught.value

    jar = jar_factory(
        "syntax.jar", {"assets/syntax/lang/en_us.json": malformed.encode("utf-8")}
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "failed"
    assert record["encoding"] == "utf-8"
    assert record["encoding_confidence"] == 1.0
    assert record["parse_errors"] == [
        {
            "type": "json_decode_error",
            "message": expected.msg,
            "line": expected.lineno,
            "column": expected.colno,
        }
    ]
    assert record["key_count"] == 0
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 0
    assert record["duplicate_keys"] == []
    assert record["invalid_values"] == []


def test_gbk_json_is_failed_without_charset_normalizer(
    jar_factory, monkeypatch
):
    """Req 26: non-UTF-8 JSON fails immediately; detector must not be called."""

    called: list[bytes] = []

    def forbidden(data: bytes):
        called.append(data)
        raise AssertionError("charset-normalizer must not be called for JSON")

    monkeypatch.setattr(charset_normalizer, "from_bytes", forbidden)
    raw = '{"title":"欢迎来到我的模组"}\n'.encode("gbk")
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")

    jar = jar_factory("gbk-json.jar", {"assets/gbkjson/lang/en_us.json": raw})
    report = scan_paths([jar])
    record = _only_file(report)
    assert called == []
    assert record["status"] == "failed"
    assert record["encoding"] is None
    assert record["encoding_confidence"] is None
    assert record["key_count"] == 0
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 0
    assert record["duplicate_keys"] == []
    assert record["invalid_values"] == []
    assert record["parse_errors"] == [
        {"type": "encoding_error", "message": "not valid utf-8"}
    ]
    assert report["low_confidence_encodings"] == []


def test_utf8_bom_json_is_decoded_with_utf8_sig(jar_factory):
    """Req 27: UTF-8 BOM JSON strips the BOM and reports utf-8-sig."""

    data = codecs.BOM_UTF8 + _json({"hello": "世界", "empty": ""})
    jar = jar_factory("bom-json.jar", {"assets/bomjson/lang/en_us.json": data})
    record = _only_file(scan_paths([jar]))
    assert record["encoding"] == "utf-8-sig"
    assert record["encoding_confidence"] == 1.0
    assert record["status"] == "ok"
    assert record["key_count"] == 2
    assert record["non_empty_count"] == 1
    assert record["empty_count"] == 1
    assert record["parse_errors"] == []


def test_json_duplicate_keys_last_value_wins_and_are_reported(jar_factory):
    """Req 9: duplicate keys keep the last value; duplicates are recorded."""

    raw = '{"keep":"x","dup":"first","dup":"","other":"y"}'
    jar = jar_factory(
        "duplicate-json.jar", {"assets/duplicate/lang/en_us.json": raw}
    )
    report = scan_paths([jar])
    record = _only_file(report)
    assert record["status"] == "ok_with_warnings"
    assert record["key_count"] == 3
    assert record["non_empty_count"] == 2
    assert record["empty_count"] == 1
    assert record["duplicate_keys"] == ["dup"]
    assert record["invalid_values"] == []
    assert record["parse_errors"] == []
    # Coverage also follows the final value: dup ends empty, so 2 of 3 keys
    # are non-empty.  A first-value-wins bug would instead give 3/3.
    coverage = report["modid_language_coverage"]["duplicate"][0]
    assert coverage["non_empty_count"] == 2
    assert coverage["coverage"] == pytest.approx(2 / 3)
    assert coverage["file_count"] == 1
    assert coverage["total_file_count"] == 1


def test_json_nested_duplicate_key_paths_are_reported_once(jar_factory):
    """Nested duplicate paths use dot/bracket notation and are de-duplicated."""

    raw = (
        '{"obj":{"x":"1","x":"2","y":"1","y":"2"},'
        '"arr":[{"z":"1","z":"2"}]}'
    )
    jar = jar_factory(
        "nested-duplicates.jar", {"assets/nesteddup/lang/en_us.json": raw}
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "non_standard_nested"
    assert record["duplicate_keys"] == ["obj.x", "obj.y", "arr[0].z"]
    assert record["key_count"] == 2
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 0


def test_json_empty_whitespace_null_values(jar_factory):
    """Req 10: empty strings, pure-whitespace strings and null are empty."""

    payload = {"a": "", "b": "  \t", "c": None, "d": "real", "e": " trimmed "}
    jar = jar_factory(
        "empty-values.jar",
        {"assets/emptyvals/lang/en_us.json": _json(payload)},
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "ok"
    assert record["key_count"] == 5
    assert record["non_empty_count"] == 2
    assert record["empty_count"] == 3
    assert record["invalid_values"] == []
    assert record["parse_errors"] == []


def test_invalid_scalar_values_do_not_join_counts_or_coverage(jar_factory):
    """Req 25: numbers/bools are invalid_value; that file is excluded from coverage."""

    en_us = {
        "only_en": "hello",
        "number": 42,
        "flag": True,
        "decimal": 1.5,
        "empty": "",
        "whitespace": "  ",
        "nil": None,
    }
    jar = jar_factory(
        "invalid-values.jar",
        {
            "assets/invalidmod/lang/en_us.json": _json(en_us),
            "assets/invalidmod/lang/de_de.json": _json({"ok": "ja", "de": "x"}),
        },
    )
    report = scan_paths([jar])
    files = _files_by_path(report)
    en = files["assets/invalidmod/lang/en_us.json"]
    assert en["status"] == "invalid_value"
    assert en["key_count"] == 4
    assert en["non_empty_count"] == 1
    assert en["empty_count"] == 3
    assert en["invalid_values"] == [
        {"key": "number", "actual_type": "int"},
        {"key": "flag", "actual_type": "bool"},
        {"key": "decimal", "actual_type": "float"},
    ]
    assert en["parse_errors"] == [
        {"type": "invalid_value", "key": "number", "actual_type": "int"},
        {"type": "invalid_value", "key": "flag", "actual_type": "bool"},
        {"type": "invalid_value", "key": "decimal", "actual_type": "float"},
    ]
    assert en["duplicate_keys"] == []

    candidates = {
        item["language"]: item
        for item in report["modid_language_coverage"]["invalidmod"]
    }
    assert candidates["en_us"]["coverage"] == 0.0
    assert candidates["en_us"]["non_empty_count"] == 0
    assert candidates["en_us"]["file_count"] == 0
    assert candidates["en_us"]["total_file_count"] == 1
    assert candidates["en_us"]["is_recommended"] is False
    assert candidates["de_de"]["coverage"] == 1.0
    assert candidates["de_de"]["file_count"] == 1
    assert candidates["de_de"]["total_file_count"] == 1
    assert report["recommended_source_language"]["invalidmod"]["language"] == "de_de"


def test_nested_json_not_flattened_counts_and_coverage_exclusion(jar_factory):
    """Req 19/46: nested objects/arrays trigger non_standard_nested and exclude file."""

    en_us = {
        "plain": "ok",
        "empty": " ",
        "nil": None,
        "obj": {"inner": "x"},
        "arr": ["y"],
        "num": 7,
    }
    jar = jar_factory(
        "nested.jar",
        {
            "assets/nestedmod/lang/en_us.json": _json(en_us),
            "assets/nestedmod/lang/de_de.json": _json(
                {"plain": "ja", "de_only": "x"}
            ),
        },
    )
    report = scan_paths([jar])
    en = _files_by_path(report)["assets/nestedmod/lang/en_us.json"]
    assert en["status"] == "non_standard_nested"
    # plain/empty/nil + obj/arr count; the scalar number does not count.
    assert en["key_count"] == 5
    assert en["non_empty_count"] == 1
    assert en["empty_count"] == 2
    assert en["invalid_values"] == [
        {"key": "obj", "actual_type": "dict"},
        {"key": "arr", "actual_type": "list"},
        {"key": "num", "actual_type": "int"},
    ]
    assert en["parse_errors"] == [
        {"type": "invalid_value", "key": "obj", "actual_type": "dict"},
        {"type": "invalid_value", "key": "arr", "actual_type": "list"},
        {"type": "invalid_value", "key": "num", "actual_type": "int"},
        {
            "type": "nested_structure",
            "top_level_keys": ["plain", "empty", "nil", "obj", "arr", "num"],
        },
    ]
    assert en["duplicate_keys"] == []

    candidates = {
        item["language"]: item
        for item in report["modid_language_coverage"]["nestedmod"]
    }
    assert candidates["en_us"]["coverage"] == 0.0
    assert candidates["en_us"]["non_empty_count"] == 0
    assert candidates["en_us"]["file_count"] == 0
    assert candidates["en_us"]["total_file_count"] == 1
    assert candidates["de_de"]["coverage"] == 1.0
    assert candidates["de_de"]["non_empty_count"] == 2
    assert report["recommended_source_language"]["nestedmod"]["language"] == "de_de"


# ---------------------------------------------------------------------------
# .lang parser, encodings and #PARSE_ESCAPES
# ---------------------------------------------------------------------------


def test_lang_duplicate_keys_last_value_wins(jar_factory):
    """Req 28: .lang duplicate keys keep the last value and are reported."""

    jar = jar_factory(
        "duplicate-lang.jar",
        {
            "assets/duplicatelang/lang/en_us.lang": (
                "a=first\nb=two\na=\nc=three\n"
            )
        },
    )
    report = scan_paths([jar])
    record = _only_file(report)
    assert record["status"] == "ok_with_warnings"
    assert record["key_count"] == 3
    assert record["non_empty_count"] == 2
    assert record["empty_count"] == 1
    assert record["duplicate_keys"] == ["a"]
    assert record["parse_errors"] == []
    assert record["invalid_values"] == []
    coverage = report["modid_language_coverage"]["duplicatelang"][0]
    assert coverage["non_empty_count"] == 2
    assert coverage["coverage"] == pytest.approx(2 / 3)


def test_lang_empty_values_and_empty_keys_are_reported_with_raw_content(jar_factory):
    """Req 29: key= is empty; =value lines report errors with original whitespace."""

    jar = jar_factory(
        "bad-lines.jar",
        {
            "assets/badlines/lang/en_us.lang": (
                "good=ok\n"
                "empty=\n"
                "spaces=   \n"
                "=missing\n"
                "  =also missing\n"
                "valid=has=equals\n"
            )
        },
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "ok_with_warnings"
    assert record["key_count"] == 4
    assert record["non_empty_count"] == 2
    assert record["empty_count"] == 2
    assert record["duplicate_keys"] == []
    assert record["parse_errors"] == [
        {"type": "lang_parse_error", "line": 4, "content": "=missing"},
        {"type": "lang_parse_error", "line": 5, "content": "  =also missing"},
    ]


def test_lang_lines_without_equals_are_silently_ignored(jar_factory):
    """Req 44: URLs and 'foo: bar' without '=' create no lang_parse_error."""

    jar = jar_factory(
        "no-equals.jar",
        {
            "assets/noequals/lang/en_us.lang": (
                "# comment = ignored\n"
                "\n"
                "https://example.com\n"
                "foo: bar\n"
                "! unsupported comment\n"
                "url=https://example.com/a?x=1&y=2\n"
                "math=a=b=c\n"
            )
        },
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "ok"
    assert record["parse_errors"] == []
    assert record["key_count"] == 2
    assert record["non_empty_count"] == 2
    assert record["empty_count"] == 0


def test_lang_utf8_bom_encoding(jar_factory):
    """Req 6/39: UTF-8 BOM .lang reports utf-8-sig with confidence 1.0."""

    raw = codecs.BOM_UTF8 + "title=Hello\nbody=World\n".encode("utf-8")
    jar = jar_factory("bom-lang.jar", {"assets/bomlang/lang/en_us.lang": raw})
    record = _only_file(scan_paths([jar]))
    assert record["encoding"] == "utf-8-sig"
    assert record["encoding_confidence"] == 1.0
    assert record["status"] == "ok"
    assert record["key_count"] == 2
    assert record["non_empty_count"] == 2
    assert record["empty_count"] == 0
    assert record["parse_errors"] == []


def test_lang_gbk_is_detected_with_charset_normalizer(jar_factory):
    """Req 7: GBK .lang is decoded through charset-normalizer, not forced UTF-8."""

    text = (
        "title=欢迎来到我的模组\n"
        "message=这是一个使用 GBK 编码的旧版语言文件，请小心保存。\n"
    )
    data = text.encode("gbk")
    with pytest.raises(UnicodeDecodeError):
        data.decode("utf-8")
    best = charset_normalizer.from_bytes(data).best()
    assert best is not None
    expected_encoding = codecs.lookup(best.encoding).name.lower()

    jar = jar_factory("gbk-lang.jar", {"assets/gbklang/lang/en_us.lang": data})
    report = scan_paths([jar])
    record = _only_file(report)
    assert record["status"] == "ok"
    assert record["encoding"] == expected_encoding
    assert record["encoding"] == "gb18030"
    assert record["encoding_confidence"] == pytest.approx(best.percent_coherence / 100.0)
    assert record["key_count"] == 2
    assert record["non_empty_count"] == 2
    assert record["empty_count"] == 0
    assert record["parse_errors"] == []

    # The real detector's GBK coherence is low; listing it must not change status.
    if record["encoding_confidence"] < 0.5:
        assert report["low_confidence_encodings"] == [
            {
                "jar": record["jar"],
                "path": record["path"],
                "encoding": record["encoding"],
                "encoding_confidence": record["encoding_confidence"],
            }
        ]
        assert report["summary"]["needs_review_count"] == 0
    else:
        assert report["low_confidence_encodings"] == []


def test_low_confidence_detection_is_listed_but_not_needs_review(
    jar_factory, monkeypatch
):
    """Req 30/49: confidence 0.42 is kept as ok and echoed exactly in low list."""

    _patch_detector(monkeypatch, encoding="GBK", percent_coherence=42.0)
    data = "title=欢迎来到我的模组\nmessage=物品已经满了。\n".encode("gbk")
    jar = jar_factory("low-confidence.jar", {"assets/lowconf/lang/en_us.lang": data})
    report = scan_paths([jar])
    record = _only_file(report)
    assert record["status"] == "ok"
    assert record["encoding"] == "gbk"
    assert record["encoding_confidence"] == 0.42
    assert record["encoding_confidence"] == pytest.approx(0.42)
    assert record["key_count"] == 2
    assert record["non_empty_count"] == 2
    assert report["summary"]["needs_review_count"] == 0
    assert report["low_confidence_encodings"] == [
        {
            "jar": jar.as_posix(),
            "path": "assets/lowconf/lang/en_us.lang",
            "encoding": "gbk",
            "encoding_confidence": 0.42,
        }
    ]
    # Exact equality, not merely approximate or independently rounded.
    assert (
        report["low_confidence_encodings"][0]["encoding_confidence"]
        == report["language_files"][0]["encoding_confidence"]
    )


def test_detector_returning_none_marks_needs_review_with_zero_counts(
    jar_factory, monkeypatch
):
    """Req 31: no encoding determination -> needs_review, null fields, all counts 0."""

    monkeypatch.setattr(
        charset_normalizer, "from_bytes", lambda data: _FakeMatches(None)
    )
    data = b"\xff\xfe\xfd\xfc=value\nkey=\x80\x81"
    jar = jar_factory(
        "undetermined.jar", {"assets/undetermined/lang/en_us.lang": data}
    )
    report = scan_paths([jar])
    record = _only_file(report)
    assert record["status"] == "needs_review"
    assert record["encoding"] is None
    assert record["encoding_confidence"] is None
    assert record["key_count"] == 0
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 0
    assert record["duplicate_keys"] == []
    assert record["invalid_values"] == []
    assert record["parse_errors"] == [
        {"type": "encoding_error", "message": "encoding not determined"}
    ]
    assert report["low_confidence_encodings"] == []
    assert report["summary"]["needs_review_count"] == 1
    assert report["modid_language_coverage"]["undetermined"][0]["file_count"] == 0
    assert (
        report["modid_language_coverage"]["undetermined"][0]["total_file_count"]
        == 1
    )
    assert report["recommended_source_language"]["undetermined"]["reason"] == (
        "no_valid_language"
    )


def test_parse_escapes_marks_needs_review_and_ignores_colon_lines(jar_factory):
    """Req 47: #PARSE_ESCAPES wins; only first directive is reported; no colon errors."""

    content = (
        "# 说明 #PARSE_ESCAPES 的用法\n"
        "#PARSE_ESCAPES\n"
        "key:value\n"
        "foo: bar\n"
        "normal=value\n"
        "#PARSE_ESCAPES\n"
        "other:again\n"
    )
    jar = jar_factory(
        "parse-escapes.jar", {"assets/escapes/lang/en_us.lang": content}
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "needs_review"
    assert record["encoding"] == "utf-8"
    assert record["encoding_confidence"] == 1.0
    assert record["key_count"] == 0
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 0
    assert record["duplicate_keys"] == []
    assert record["invalid_values"] == []
    assert record["parse_errors"] == [
        {"type": "lang_parse_error", "line": 2, "content": "#PARSE_ESCAPES"}
    ]


def test_parse_escapes_keyword_inside_comment_does_not_trigger(jar_factory):
    """Req 50: only a line equal to the directive after lstrip triggers."""

    content = (
        "# 说明 #PARSE_ESCAPES 的用法\n"
        "# 关于 #PARSE_ESCAPES 的说明\n"
        "#PARSE_ESCAPES 后面有说明\n"
        "key:value\n"
        "normal=value\n"
    )
    jar = jar_factory(
        "escapes-comment.jar", {"assets/escapecom/lang/en_us.lang": content}
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "ok"
    assert record["key_count"] == 1
    assert record["parse_errors"] == []
    assert record["non_empty_count"] == 1


def test_indented_parse_escapes_triggers_and_preserves_whitespace(jar_factory):
    """Req 50: indented directive triggers; content keeps its leading spaces."""

    content = "first=one\n\n  #PARSE_ESCAPES\nkey:value\nsecond=two\n"
    jar = jar_factory(
        "escapes-indent.jar", {"assets/escapeindent/lang/en_us.lang": content}
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "needs_review"
    assert record["key_count"] == 0
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 0
    assert record["parse_errors"] == [
        {"type": "lang_parse_error", "line": 3, "content": "  #PARSE_ESCAPES"}
    ]


def test_parse_escapes_with_crlf_has_no_carriage_return_in_content(jar_factory):
    """Req 51: CRLF directive is detected and content contains no \\r."""

    raw = b"#PARSE_ESCAPES\r\nkey=value\r\n"
    jar = jar_factory(
        "escapes-crlf.jar", {"assets/escapecrlf/lang/en_us.lang": raw}
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "needs_review"
    assert record["encoding"] == "utf-8"
    assert record["encoding_confidence"] == 1.0
    assert record["key_count"] == 0
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 0
    assert record["parse_errors"] == [
        {"type": "lang_parse_error", "line": 1, "content": "#PARSE_ESCAPES"}
    ]
    assert "\r" not in record["parse_errors"][0]["content"]


# ---------------------------------------------------------------------------
# modid recognition
# ---------------------------------------------------------------------------


def test_mods_toml_reads_first_modid(jar_factory):
    """Req 12: regex reads the first modId from multiple [[mods]] sections."""

    toml = (
        'modLoader="javafml"\n'
        "loaderVersion=\"[1,)\"\n"
        "[[mods]]\n"
        'modId="firstmod"\n'
        'version="1.0"\n'
        "[[mods]]\n"
        'modId="secondmod"\n'
    )
    jar = jar_factory(
        "toml.jar",
        {
            "META-INF/mods.toml": toml,
            "i18n/en_us.json": _json({"hello": "Hello"}),
        },
    )
    report = scan_paths([jar])
    assert report["jars"][0]["modid"] == "firstmod"
    assert report["jars"][0]["modid_source"] == "mods.toml"
    assert _only_file(report)["modid"] == "firstmod"


def test_fabric_mod_json_reads_id_field_not_modid(jar_factory):
    """Req 13: fabric metadata uses the 'id' field, not 'modid'."""

    jar = jar_factory(
        "fabric.jar",
        {
            "fabric.mod.json": _json(
                {"schemaVersion": 1, "id": "fabricmod", "modid": "wrong-field"}
            ),
            "i18n/en_us.json": _json({"hello": "Hello"}),
        },
    )
    report = scan_paths([jar])
    assert report["jars"][0]["modid"] == "fabricmod"
    assert report["jars"][0]["modid_source"] == "fabric.mod.json"
    assert _only_file(report)["modid"] == "fabricmod"


def test_mods_toml_takes_priority_over_fabric_mod_json(jar_factory):
    """Req 14: when both metadata files exist, mods.toml wins."""

    jar = jar_factory(
        "both-meta.jar",
        {
            "META-INF/mods.toml": 'modId="tomlmod"\n',
            "fabric.mod.json": _json({"id": "fabricmod"}),
            "assets/tomlmod/lang/en_us.json": _json({"a": "A"}),
        },
    )
    report = scan_paths([jar])
    assert report["jars"][0]["modid"] == "tomlmod"
    assert report["jars"][0]["modid_source"] == "mods.toml"
    assert _only_file(report)["modid"] == "tomlmod"


@pytest.mark.parametrize(
    ("jar_path", "path_type"),
    [
        ("assets/pathmod/lang/en_us.json", "standard"),
        ("data/pathmod/lang/en_us.json", "data_path"),
    ],
)
def test_modid_is_extracted_from_asset_or_data_path(jar_factory, jar_path, path_type):
    """Req 15: metadata-free JAR falls back to its unique assets/data path modid."""

    jar = jar_factory(
        "not-the-modid.jar",
        {jar_path: _json({"a": "A"})},
    )
    report = scan_paths([jar])
    assert report["jars"][0]["modid"] == "pathmod"
    assert report["jars"][0]["modid_source"] == "path"
    record = _only_file(report)
    assert record["modid"] == "pathmod"
    assert record["path_type"] == path_type


def test_modid_falls_back_to_jar_filename_without_metadata_or_path_modid(
    jar_factory,
):
    """Req 16: top-level-only and empty JARs use the filename without .jar."""

    inferred_jar = jar_factory(
        "fallback-mod-1.2.3.jar",
        {"i18n/en_us.json": _json({"hello": "Hello"})},
    )
    report = scan_paths([inferred_jar])
    assert report["jars"][0]["modid"] == "fallback-mod-1.2.3"
    assert report["jars"][0]["modid_source"] == "jar_filename"
    assert _only_file(report)["modid"] == "fallback-mod-1.2.3"
    assert _only_file(report)["path_type"] == "inferred_path"

    empty_jar = jar_factory("no-language.jar", {"readme.txt": "nothing here"})
    empty_report = scan_paths([empty_jar])
    assert empty_report["jars"][0]["modid"] == "no-language"
    assert empty_report["jars"][0]["modid_source"] == "jar_filename"
    assert empty_report["jars"][0]["status"] == "ok"
    assert empty_report["language_files"] == []
    assert empty_report["modid_language_coverage"] == {}
    assert empty_report["recommended_source_language"] == {}


def test_multiple_path_modids_fall_back_to_jar_filename(jar_factory):
    """Req 48: assets/foo + assets/bar without metadata -> filename fallback."""

    jar = jar_factory(
        "ambiguous-mod.jar",
        {
            "assets/foo/lang/en_us.json": _json({"a": "A"}),
            "assets/bar/lang/en_us.json": _json({"b": "B"}),
        },
    )
    report = scan_paths([jar])
    assert report["jars"][0]["modid"] == "ambiguous-mod"
    assert report["jars"][0]["modid_source"] == "jar_filename"
    records = _files_by_path(report)
    assert records["assets/foo/lang/en_us.json"]["modid"] == "foo"
    assert records["assets/bar/lang/en_us.json"]["modid"] == "bar"
    assert set(report["modid_language_coverage"]) == {"foo", "bar"}
    assert set(report["recommended_source_language"]) == {"foo", "bar"}


def test_mods_toml_without_modid_falls_back_to_fabric_then_path(jar_factory):
    """Priority chain: unreadable/incomplete metadata does not poison fallbacks."""

    jar = jar_factory(
        "fallback-meta.jar",
        {
            "META-INF/mods.toml": 'modLoader="javafml"\n# no modId here\n',
            "fabric.mod.json": "{not valid json",
            "assets/fallbackmeta/lang/en_us.json": _json({"a": "A"}),
        },
    )
    report = scan_paths([jar])
    assert report["jars"][0]["modid"] == "fallbackmeta"
    assert report["jars"][0]["modid_source"] == "path"
    assert report["jars"][0]["status"] == "ok"


# ---------------------------------------------------------------------------
# Primary file selection, coverage merging and source-language ranking
# ---------------------------------------------------------------------------


def test_primary_file_prefers_standard_json_over_lang_and_custom_json(jar_factory):
    """Req 24: primary file ordering is standard, JSON, then path ascending."""

    jar = jar_factory(
        "primary.jar",
        {
            "assets/primarymod/lang/en_us.json": _json({"a": "A"}),
            "assets/primarymod/lang/en_us.lang": "a=A\n",
            "assets/primarymod/i18n/en_us.json": _json({"a": "A"}),
        },
    )
    report = scan_paths([jar])
    group = [
        item
        for item in report["language_files"]
        if item["modid"] == "primarymod" and item["language"] == "en_us"
    ]
    assert len(group) == 3
    primary = select_primary_file(group)
    assert primary is not None
    assert primary["path"] == "assets/primarymod/lang/en_us.json"
    assert primary["path_type"] == "standard"
    assert primary["format"] == "json"

    # Primary selection does not restrict merging: all three files participate.
    coverage = report["modid_language_coverage"]["primarymod"][0]
    assert coverage["file_count"] == 3
    assert coverage["total_file_count"] == 3
    assert coverage["coverage"] == 1.0
    summary = render_summary(report)
    assert (
        f"- primarymod / en_us: {jar.as_posix()} :: "
        "assets/primarymod/lang/en_us.json"
    ) in summary
    assert "assets/primarymod/lang/en_us.lang" not in summary


def test_primary_file_path_tier_precedes_format(jar_factory):
    """A standard .lang outranks a custom JSON file (tier before format)."""

    jar = jar_factory(
        "primary-tier.jar",
        {
            "assets/primarytier/lang/en_us.lang": "a=A\n",
            "assets/primarytier/i18n/en_us.json": _json({"a": "A"}),
        },
    )
    report = scan_paths([jar])
    primary = select_primary_file(report["language_files"])
    assert primary is not None
    assert primary["path"] == "assets/primarytier/lang/en_us.lang"
    assert primary["path_type"] == "standard"
    assert coverage_summary(report)["en_us"]["file_count"] == 2


def coverage_summary(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Small local helper: candidates indexed by language for one-mod reports."""

    assert len(report["modid_language_coverage"]) == 1
    candidates = next(iter(report["modid_language_coverage"].values()))
    return {item["language"]: item for item in candidates}


def test_same_language_json_and_lang_merge_keys_with_later_path_override(jar_factory):
    """Req 34: merged coverage counts unique keys; later path wins on duplicates."""

    jar = jar_factory(
        "merge.jar",
        {
            "assets/mergemod/lang/en_us.json": _json(
                {"a": "from-json", "b": "from-json"}
            ),
            "assets/mergemod/lang/en_us.lang": "b=\nc=from-lang\n",
        },
    )
    report = scan_paths([jar])
    files = _files_by_path(report)
    assert files["assets/mergemod/lang/en_us.json"]["key_count"] == 2
    assert files["assets/mergemod/lang/en_us.lang"]["key_count"] == 2
    assert files["assets/mergemod/lang/en_us.lang"]["empty_count"] == 1

    coverage = report["modid_language_coverage"]["mergemod"][0]
    # Union is {a,b,c}; the later .lang file overrides b with an empty value,
    # leaving a and c non-empty -> 2/3.  The JSON file is still the primary.
    assert coverage["coverage"] == pytest.approx(2 / 3)
    assert coverage["non_empty_count"] == 2
    assert coverage["file_count"] == 2
    assert coverage["total_file_count"] == 2
    primary = select_primary_file(report["language_files"])
    assert primary is not None and primary["path"].endswith("en_us.json")
    assert report["recommended_source_language"]["mergemod"]["non_empty_count"] == 2
    assert report["recommended_source_language"]["mergemod"]["coverage"] == pytest.approx(
        2 / 3
    )


def test_merge_direction_is_path_order_not_priority_tier(jar_factory):
    """Merge rule: assets path sorts before data path, so data overrides it."""

    jar = jar_factory(
        "merge-direction.jar",
        {
            "assets/mergedir/lang/en_us.json": _json({"a": "A", "b": "B"}),
            "data/mergedir/lang/en_us.json": _json({"b": "", "c": "C"}),
        },
    )
    report = scan_paths([jar])
    files = _files_by_path(report)
    assert files["assets/mergedir/lang/en_us.json"]["path_type"] == "standard"
    assert files["data/mergedir/lang/en_us.json"]["path_type"] == "data_path"

    coverage = report["modid_language_coverage"]["mergedir"][0]
    # Path ascending is assets/... then data/..., so the lower-tier data file
    # overrides b to empty.  Primary selection still prefers the standard file.
    assert coverage["coverage"] == pytest.approx(2 / 3)
    assert coverage["non_empty_count"] == 2
    assert coverage["file_count"] == 2
    primary = select_primary_file(report["language_files"])
    assert primary is not None
    assert primary["path"] == "assets/mergedir/lang/en_us.json"


def test_duplicate_modids_are_detected_and_grouped_for_coverage(jar_factory):
    """Req 11: same modid in two JARs is reported and neither JAR is modified."""

    first = jar_factory(
        "sharedmod-1.0.jar",
        {
            "META-INF/mods.toml": 'modId="sharedmod"\n',
            "assets/sharedmod/lang/en_us.json": _json(
                {"shared": "one", "both": "one"}
            ),
        },
    )
    second = jar_factory(
        "sharedmod-2.0.jar",
        {
            "META-INF/mods.toml": 'modId="sharedmod"\n',
            "assets/sharedmod/lang/en_us.json": _json(
                {"both": "two", "two": "two"}
            ),
        },
    )
    report = scan_paths([first.parent])
    assert [jar["modid"] for jar in report["jars"]] == ["sharedmod", "sharedmod"]
    assert report["duplicate_modids"] == [
        {
            "modid": "sharedmod",
            "jar_paths": sorted([first.as_posix(), second.as_posix()]),
            "status": "duplicate_modid",
        }
    ]
    assert report["summary"]["jar_count"] == 2
    assert report["summary"]["failed_jar_count"] == 0
    assert first.exists() and second.exists()

    # Coverage is per modid: files from both copies of sharedmod are merged.
    candidate = report["modid_language_coverage"]["sharedmod"][0]
    assert candidate["language"] == "en_us"
    assert candidate["file_count"] == 2
    assert candidate["total_file_count"] == 2
    assert candidate["non_empty_count"] == 3
    assert candidate["coverage"] == 1.0
    assert report["recommended_source_language"]["sharedmod"]["language"] == "en_us"


def test_recommendation_tie_break_path_priority(jar_factory):
    """Tie on coverage -> standard asset path beats data_path."""

    jar = jar_factory(
        "tie-path.jar",
        {
            "data/tiepath/lang/en_us.json": _json({"a": "A"}),
            "assets/tiepath/lang/de_de.json": _json({"a": "A"}),
        },
    )
    report = scan_paths([jar])
    candidates = report["modid_language_coverage"]["tiepath"]
    assert [item["language"] for item in candidates] == ["de_de", "en_us"]
    assert candidates[0]["coverage"] == candidates[1]["coverage"] == 1.0
    assert candidates[0]["non_empty_count"] == candidates[1]["non_empty_count"] == 1
    assert candidates[0]["is_recommended"] is True
    assert report["recommended_source_language"]["tiepath"] == {
        "language": "de_de",
        "coverage": 1.0,
        "non_empty_count": 1,
        "reason": "tie-break: path_priority",
    }


def test_recommendation_tie_break_encoding_confidence(jar_factory, monkeypatch):
    """Tie on coverage/path -> higher minimum confidence wins; low file is listed."""

    def fake_detector(data: bytes):
        coherence = 90.0 if b"mode HIGH" in data else 40.0
        return _FakeMatches(_FakeBest("GBK", coherence))

    monkeypatch.setattr(charset_normalizer, "from_bytes", fake_detector)
    high = ("# mode HIGH\ntitle=欢迎\nbody=内容\n").encode("gbk")
    low = ("# mode LOW\ntitle=欢迎\nbody=内容\n").encode("gbk")
    jar = jar_factory(
        "tie-confidence.jar",
        {
            "assets/tieconf/lang/en_us.lang": high,
            "assets/tieconf/lang/de_de.lang": low,
        },
    )
    report = scan_paths([jar])
    candidates = report["modid_language_coverage"]["tieconf"]
    assert [item["language"] for item in candidates] == ["en_us", "de_de"]
    by_language = {item["language"]: item for item in candidates}
    assert by_language["en_us"]["coverage"] == by_language["de_de"]["coverage"] == 1.0
    assert by_language["en_us"]["file_count"] == 1
    record_by_language = {
        item["language"]: item for item in report["language_files"]
    }
    assert record_by_language["en_us"]["encoding_confidence"] == 0.9
    assert record_by_language["de_de"]["encoding_confidence"] == 0.4
    assert report["recommended_source_language"]["tieconf"] == {
        "language": "en_us",
        "coverage": 1.0,
        "non_empty_count": 2,
        "reason": "tie-break: encoding_confidence",
    }
    assert report["low_confidence_encodings"] == [
        {
            "jar": jar.as_posix(),
            "path": "assets/tieconf/lang/de_de.lang",
            "encoding": "gbk",
            "encoding_confidence": 0.4,
        }
    ]


def test_recommendation_tie_break_parse_errors(jar_factory):
    """Tie -> fewer parse errors wins, even when the winning path sorts later."""

    jar = jar_factory(
        "tie-errors.jar",
        {
            "assets/tieerrors/lang/en_us.lang": "a=eins\n=broken\n",
            "assets/tieerrors/lang/de_de.lang": "a=eins\n",
        },
    )
    report = scan_paths([jar])
    candidates = report["modid_language_coverage"]["tieerrors"]
    assert [item["language"] for item in candidates] == ["de_de", "en_us"]
    files = {item["language"]: item for item in report["language_files"]}
    assert files["en_us"]["status"] == "ok_with_warnings"
    assert len(files["en_us"]["parse_errors"]) == 1
    assert files["de_de"]["parse_errors"] == []
    assert candidates[0]["coverage"] == candidates[1]["coverage"] == 1.0
    assert report["recommended_source_language"]["tieerrors"] == {
        "language": "de_de",
        "coverage": 1.0,
        "non_empty_count": 1,
        "reason": "tie-break: parse_errors",
    }


def test_recommendation_tie_break_file_path_and_no_en_us_default(jar_factory):
    """Full tie -> lexicographically smaller primary file path; en_us is not special."""

    jar = jar_factory(
        "tie-path-text.jar",
        {
            "assets/tiepathname/lang/en_us.json": _json({"a": "A"}),
            "assets/tiepathname/lang/de_de.json": _json({"a": "A"}),
        },
    )
    report = scan_paths([jar])
    candidates = report["modid_language_coverage"]["tiepathname"]
    assert [item["language"] for item in candidates] == ["de_de", "en_us"]
    assert candidates[0]["is_recommended"] is True
    assert candidates[1]["is_recommended"] is False
    assert report["recommended_source_language"]["tiepathname"] == {
        "language": "de_de",
        "coverage": 1.0,
        "non_empty_count": 1,
        "reason": "tie-break: file_path",
    }


def test_all_language_files_invalid_yield_no_valid_language_structure(jar_factory):
    """Req 23/33: all candidates have no valid keys -> retained modid + null winner."""

    jar = jar_factory(
        "no-valid-language.jar",
        {
            "assets/novalid/lang/en_us.json": "{broken",
            "assets/novalid/lang/de_de.json": _json({"nested": {"x": "y"}}),
            "assets/novalid/lang/fr_fr.properties": "a=Bonjour\n",
        },
    )
    report = scan_paths([jar])
    assert report["summary"]["language_file_count"] == 3
    assert report["summary"]["needs_review_count"] == 0
    assert report["recommended_source_language"] == {
        "novalid": {
            "language": None,
            "coverage": 0.0,
            "non_empty_count": 0,
            "reason": "no_valid_language",
        }
    }
    assert set(report["recommended_source_language"]["novalid"]) == {
        "language",
        "coverage",
        "non_empty_count",
        "reason",
    }
    candidates = report["modid_language_coverage"]["novalid"]
    assert {item["language"] for item in candidates} == {"en_us", "de_de", "fr_fr"}
    for candidate in candidates:
        assert candidate["coverage"] == 0.0
        assert candidate["non_empty_count"] == 0
        assert candidate["file_count"] == 0
        assert candidate["total_file_count"] == 1
        assert candidate["is_recommended"] is False


def test_status_priority_keeps_duplicate_and_invalid_records(jar_factory):
    """Req 10: status is a single value, but all underlying issues stay recorded."""

    raw = '{"a":"first","a":2}'
    jar = jar_factory(
        "priority.jar", {"assets/prioritymod/lang/en_us.json": raw}
    )
    report = scan_paths([jar])
    record = _only_file(report)
    assert record["status"] == "invalid_value"
    assert record["duplicate_keys"] == ["a"]
    assert record["invalid_values"] == [{"key": "a", "actual_type": "int"}]
    assert record["parse_errors"] == [
        {"type": "invalid_value", "key": "a", "actual_type": "int"}
    ]
    # The invalid final value does not count; no keys are usable for coverage.
    assert record["key_count"] == 0
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 0
    assert report["recommended_source_language"]["prioritymod"]["reason"] == (
        "no_valid_language"
    )


def test_summary_needs_review_count_only_counts_strict_needs_review(jar_factory):
    """summary.needs_review_count excludes ok_with_warnings, invalid_value, unsupported."""

    jar = jar_factory(
        "review-count.jar",
        {
            "assets/reviewcount/lang/en_us.lang": "#PARSE_ESCAPES\nkey:value\n",
            "assets/reviewcount/lang/de_de.json": (
                '{"a":"first","a":"last"}'
            ),
            "assets/reviewcount/lang/fr_fr.json": _json({"number": 5}),
            "assets/reviewcount/lang/ja_jp.properties": "a=値\n",
            "assets/reviewcount/lang/ko_kr.json": _json({"a": "값"}),
        },
    )
    report = scan_paths([jar])
    statuses = {
        item["language"]: item["status"] for item in report["language_files"]
    }
    assert statuses == {
        "en_us": "needs_review",
        "de_de": "ok_with_warnings",
        "fr_fr": "invalid_value",
        "ja_jp": "unsupported",
        "ko_kr": "ok",
    }
    assert report["summary"]["needs_review_count"] == 1
    summary = render_summary(report)
    assert "- Files needing review: 1" in summary


# ---------------------------------------------------------------------------
# Failed JARs, CLI exit codes, depth, summaries and output safety
# ---------------------------------------------------------------------------


def test_corrupt_jar_records_null_modid_and_minimal_failed_projection(tmp_path):
    """Req 37: corrupt JAR has null metadata and appears in both projections."""

    broken = _write_broken_jar(tmp_path / "mods" / "broken.jar")
    report = scan_paths([broken])
    path = broken.as_posix()
    assert report["jars"] == [
        {
            "path": path,
            "modid": None,
            "modid_source": None,
            "status": "failed",
            "error": "invalid zip file",
        }
    ]
    assert report["failed_jars"] == [
        {"path": path, "error": "invalid zip file"}
    ]
    assert set(report["failed_jars"][0]) == {"path", "error"}
    assert report["language_files"] == []
    assert report["modid_language_coverage"] == {}
    assert report["recommended_source_language"] == {}
    assert report["duplicate_modids"] == []
    assert report["low_confidence_encodings"] == []
    assert report["summary"] == {
        "jar_count": 1,
        "language_file_count": 0,
        "failed_jar_count": 1,
        "needs_review_count": 0,
    }


def test_summary_markdown_contains_overview_low_confidence_and_errors(
    jar_factory, monkeypatch, tmp_path
):
    """Req 32: the Markdown summary mirrors counts, recommendation, low confidence and errors."""

    _patch_detector(monkeypatch, encoding="GBK", percent_coherence=42.0)
    data = "a=物品\nb=物品\nc=物品\nd=物品\n".encode("gbk")
    jar = jar_factory(
        "examplemod.jar",
        {
            "assets/examplemod/lang/en_us.lang": data,
            "assets/examplemod/lang/de_de.json": _json({"a": "A", "b": "B"}),
        },
    )
    mods_dir = jar.parent
    broken = _write_broken_jar(mods_dir / "broken.jar")
    output = tmp_path / "report-out"

    assert (
        run_cli(["scan", str(mods_dir), "--output", str(output)]) == 0
    )
    report = json.loads((output / "scan_report.json").read_text(encoding="utf-8"))
    markdown = (output / "scan_summary.md").read_text(encoding="utf-8")

    assert report["summary"] == {
        "jar_count": 2,
        "language_file_count": 2,
        "failed_jar_count": 1,
        "needs_review_count": 0,
    }
    expected_fragments = [
        "# Scan Summary",
        "## Overview",
        "- JARs scanned: 2",
        "- Successful JARs: 1",
        "- Failed JARs: 1",
        "- Language files: 2",
        "- Duplicate modids: 0",
        "- Files needing review: 0",
        "## Low Confidence Encodings",
        f"- {jar.as_posix()} :: assets/examplemod/lang/en_us.lang",
        "  - encoding: gbk",
        "  - confidence: 0.42",
        "## Per Mod",
        "### examplemod",
        "- Recommended source language: en_us",
        "- Coverage: 100%",
        "- Non-empty keys: 4",
        "- Language files: 2",
        "- Candidates:",
        "  - en_us: 100%",
        "  - de_de: 50%",
        "## Errors",
        f"- {broken.as_posix()}: invalid zip file",
    ]
    for fragment in expected_fragments:
        assert fragment in markdown, fragment
    assert "未找到 JAR" not in markdown
    assert report["low_confidence_encodings"][0]["encoding_confidence"] == 0.42
    low_record = next(
        record
        for record in report["language_files"]
        if record["path"] == "assets/examplemod/lang/en_us.lang"
    )
    assert (
        report["low_confidence_encodings"][0]["encoding_confidence"]
        == low_record["encoding_confidence"]
    )


def test_summary_without_low_confidence_or_errors_writes_none(jar_factory, tmp_path):
    """Template fallback: low-confidence and error sections both say 无."""

    jar = jar_factory(
        "clean.jar", {"assets/cleanmod/lang/en_us.json": _json({"a": "A"})}
    )
    output = tmp_path / "clean-out"
    assert run_cli(["scan", str(jar), "--output", str(output)]) == 0
    markdown = (output / "scan_summary.md").read_text(encoding="utf-8")
    low_block = markdown.split("## Low Confidence Encodings\n", 1)[1].split(
        "\n\n## Per Mod", 1
    )[0]
    error_block = markdown.split("## Errors\n", 1)[1].split(
        "\n\n## Primary Files", 1
    )[0]
    assert low_block.strip() == "无"
    assert error_block.strip() == "无"
    assert "未找到 JAR" not in markdown
    assert "## Scan Warnings" not in markdown


def test_max_depth_zero_checks_only_input_and_one_checks_direct_children(
    jar_factory, tmp_path
):
    """Req 36: --max-depth 0/1 semantics and direct JAR at depth 0."""

    top = jar_factory(
        "top.jar", {"assets/topmod/lang/en_us.json": _json({"a": "A"})}
    )
    mid = jar_factory(
        "one/mid.jar", {"assets/midmod/lang/en_us.json": _json({"a": "A"})}
    )
    deep = jar_factory(
        "one/two/deep.jar", {"assets/deepmod/lang/en_us.json": _json({"a": "A"})}
    )
    root = top.parent

    def names(paths: list[Path]) -> set[str]:
        return {path.name for path in paths}

    assert names(discover_jars([root], max_depth=0)[0]) == set()
    assert names(discover_jars([root], max_depth=1)[0]) == {"top.jar"}
    assert names(discover_jars([root], max_depth=2)[0]) == {"top.jar", "mid.jar"}
    assert names(discover_jars([root], max_depth=5)[0]) == {
        "top.jar",
        "mid.jar",
        "deep.jar",
    }
    assert discover_jars([top], max_depth=0)[0] == [top]
    assert discover_jars([mid], max_depth=0)[0] == [mid]
    assert deep.exists()

    out_zero = tmp_path / "out-zero"
    assert (
        run_cli(
            ["scan", str(root), "--output", str(out_zero), "--max-depth", "0"]
        )
        == 1
    )
    zero_report = json.loads(
        (out_zero / "scan_report.json").read_text(encoding="utf-8")
    )
    assert zero_report["summary"]["jar_count"] == 0
    assert "未找到 JAR" in (out_zero / "scan_summary.md").read_text(encoding="utf-8")

    out_one = tmp_path / "out-one"
    assert (
        run_cli(
            ["scan", str(root), "--output", str(out_one), "--max-depth", "1"]
        )
        == 0
    )
    one_report = json.loads(
        (out_one / "scan_report.json").read_text(encoding="utf-8")
    )
    assert [item["path"] for item in one_report["jars"]] == [top.as_posix()]

    out_direct = tmp_path / "out-direct"
    assert (
        run_cli(
            ["scan", str(top), "--output", str(out_direct), "--max-depth", "0"]
        )
        == 0
    )
    direct_report = json.loads(
        (out_direct / "scan_report.json").read_text(encoding="utf-8")
    )
    assert direct_report["summary"]["jar_count"] == 1


def test_multiple_input_paths_and_recursive_folder_are_deduplicated(jar_factory):
    """Req 17: recursive folder plus an explicit JAR and overlapping input are fine."""

    jar_a = jar_factory(
        "a.jar", {"assets/amod/lang/en_us.json": _json({"a": "A"})}
    )
    jar_b = jar_factory(
        "nested/b.jar", {"assets/bmod/lang/en_us.json": _json({"a": "A"})}
    )
    jar_c = jar_factory(
        "nested/deeper/c.jar", {"assets/cmod/lang/en_us.json": _json({"a": "A"})}
    )
    warnings: list[str] = []
    report = scan_paths([jar_a, jar_a.parent], warnings=warnings)
    assert warnings == []
    assert report["summary"]["jar_count"] == 3
    assert [item["path"] for item in report["jars"]] == sorted(
        [jar_a.as_posix(), jar_b.as_posix(), jar_c.as_posix()]
    )
    assert report["summary"]["failed_jar_count"] == 0
    assert report["duplicate_modids"] == []


def test_no_jars_still_writes_empty_report_and_markdown(tmp_path):
    """Req 43: empty/no-JAR scan writes empty reports and exits 1."""

    empty = tmp_path / "empty-folder"
    empty.mkdir()
    output = tmp_path / "empty-report-out"
    assert run_cli(["scan", str(empty), "--output", str(output)]) == 1
    json_path = output / "scan_report.json"
    summary_path = output / "scan_summary.md"
    assert json_path.is_file() and summary_path.is_file()
    assert json.loads(json_path.read_text(encoding="utf-8")) == {
        "jars": [],
        "language_files": [],
        "modid_language_coverage": {},
        "recommended_source_language": {},
        "duplicate_modids": [],
        "failed_jars": [],
        "low_confidence_encodings": [],
        "summary": {
            "jar_count": 0,
            "language_file_count": 0,
            "failed_jar_count": 0,
            "needs_review_count": 0,
        },
    }
    markdown = summary_path.read_text(encoding="utf-8")
    assert "未找到 JAR" in markdown
    assert markdown.index("## Overview") < markdown.index("未找到 JAR")
    assert markdown.index("未找到 JAR") < markdown.index(
        "## Low Confidence Encodings"
    )
    for line in [
        "- JARs scanned: 0",
        "- Successful JARs: 0",
        "- Failed JARs: 0",
        "- Language files: 0",
        "- Duplicate modids: 0",
        "- Files needing review: 0",
    ]:
        assert line in markdown


def test_cli_exit_code_all_success(jar_factory, tmp_path):
    """Req 41 (all success): at least one success and no failures -> 0."""

    jar_factory(
        "ok-a.jar", {"assets/oka/lang/en_us.json": _json({"a": "A"})}
    )
    jar_factory(
        "ok-b.jar", {"assets/okb/lang/de_de.json": _json({"a": "A"})}
    )
    output = tmp_path / "all-success"
    result = run_cli(["scan", str(tmp_path / "mods"), "--output", str(output)])
    assert result == 0
    report = json.loads(
        (output / "scan_report.json").read_text(encoding="utf-8")
    )
    assert report["summary"]["jar_count"] == 2
    assert report["summary"]["failed_jar_count"] == 0
    assert report["failed_jars"] == []


def test_cli_exit_code_partial_failure_is_zero(jar_factory, tmp_path):
    """Req 41 (partial failure): at least one successful JAR still returns 0."""

    good = jar_factory(
        "good.jar", {"assets/goodmod/lang/en_us.json": _json({"a": "A"})}
    )
    broken = _write_broken_jar(good.parent / "zz-broken.jar")
    output = tmp_path / "partial"
    result = run_cli(["scan", str(good.parent), "--output", str(output)])
    assert result == 0
    report = json.loads(
        (output / "scan_report.json").read_text(encoding="utf-8")
    )
    assert report["summary"]["jar_count"] == 2
    assert report["summary"]["failed_jar_count"] == 1
    assert report["failed_jars"] == [
        {"path": broken.as_posix(), "error": "invalid zip file"}
    ]
    assert any(jar["status"] == "failed" for jar in report["jars"])
    assert any(jar["status"] == "ok" for jar in report["jars"])
    markdown = (output / "scan_summary.md").read_text(encoding="utf-8")
    assert f"- {broken.as_posix()}: invalid zip file" in markdown


def test_cli_exit_code_all_failed_is_one(tmp_path):
    """Req 41 (all failed): no successful JAR -> 1, report still written."""

    mods = tmp_path / "all-broken"
    mods.mkdir()
    broken_one = _write_broken_jar(mods / "one.jar")
    broken_two = _write_broken_jar(mods / "two.jar")
    output = tmp_path / "all-failed"
    result = run_cli(["scan", str(mods), "--output", str(output)])
    assert result == 1
    report = json.loads(
        (output / "scan_report.json").read_text(encoding="utf-8")
    )
    assert report["summary"] == {
        "jar_count": 2,
        "language_file_count": 0,
        "failed_jar_count": 2,
        "needs_review_count": 0,
    }
    assert {item["path"] for item in report["failed_jars"]} == {
        broken_one.as_posix(),
        broken_two.as_posix(),
    }
    assert all(jar["modid"] is None for jar in report["jars"])
    assert all(jar["modid_source"] is None for jar in report["jars"])
    assert report["language_files"] == []
    assert "invalid zip file" in (output / "scan_summary.md").read_text(
        encoding="utf-8"
    )


def test_real_subprocess_cli_smoke(jar_factory, tmp_path):
    """Req 42: invoke main.py scan in a real subprocess and validate outputs."""

    jar = jar_factory(
        "subprocess.jar",
        {
            "assets/subprocessmod/lang/en_us.json": _json(
                {"hello": "Hello", "empty": ""}
            )
        },
    )
    output = tmp_path / "subprocess-out"
    completed = subprocess.run(
        [
            sys.executable,
            str(MAIN),
            "scan",
            str(jar),
            "--output",
            str(output),
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    report_path = output / "scan_report.json"
    summary_path = output / "scan_summary.md"
    assert report_path.is_file() and summary_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["summary"]["jar_count"] == 1
    assert report["recommended_source_language"]["subprocessmod"]["language"] == (
        "en_us"
    )
    assert report["language_files"][0]["key_count"] == 2
    assert "Scanned 1 JAR(s)" in completed.stdout
    assert "# Scan Summary" in summary_path.read_text(encoding="utf-8")


def _fingerprint(path: Path) -> tuple[str, int, int]:
    data = path.read_bytes()
    information = path.stat()
    return hashlib.sha256(data).hexdigest(), information.st_size, information.st_mtime_ns


def test_original_jars_hash_size_and_mtime_are_unchanged(jar_factory, tmp_path):
    """Req 18: scanning with the real CLI never changes original JARs or mods dir."""

    first = jar_factory(
        "safety-one.jar",
        {
            "META-INF/mods.toml": 'modId="safetymod"\n',
            "assets/safetymod/lang/en_us.json": _json({"a": "A", "b": "B"}),
            "assets/safetymod/lang/en_us.lang": "a=A\nc=C\n",
        },
    )
    second = jar_factory(
        "safety-two.jar",
        {"assets/secondmod/lang/de_de.json": _json({"a": "A"})},
    )
    mods_dir = first.parent
    before = {
        path.name: _fingerprint(path)
        for path in sorted(mods_dir.rglob("*.jar"))
    }
    assert set(before) == {"safety-one.jar", "safety-two.jar"}

    output = tmp_path / "safety-out"
    assert run_cli(["scan", str(mods_dir), "--output", str(output)]) == 0
    after = {
        path.name: _fingerprint(path)
        for path in sorted(mods_dir.rglob("*.jar"))
    }
    assert after == before
    assert set(after) == {"safety-one.jar", "safety-two.jar"}
    assert first.exists() and second.exists()
    for digest, size, modified_ns in before.values():
        assert len(digest) == 64
        assert size > 0
        assert modified_ns > 0
    # No extraction or report artifacts were created beside the originals.
    assert sorted(item.name for item in mods_dir.iterdir()) == [
        "safety-one.jar",
        "safety-two.jar",
    ]


def test_existing_output_directory_keeps_other_files(jar_factory, tmp_path):
    """Output requirement: overwrite only the two report files, delete nothing else."""

    jar = jar_factory(
        "preserve.jar", {"assets/preserve/lang/en_us.json": _json({"a": "A"})}
    )
    output = tmp_path / "existing-output"
    output.mkdir()
    keep = output / "keep-me.txt"
    keep.write_text("do not delete", encoding="utf-8")
    nested = output / "subdir"
    nested.mkdir()
    nested_keep = nested / "also-keep.bin"
    nested_keep.write_bytes(b"keep")
    (output / "scan_report.json").write_text("old report", encoding="utf-8")

    assert run_cli(["scan", str(jar), "--output", str(output)]) == 0
    assert keep.read_text(encoding="utf-8") == "do not delete"
    assert nested_keep.read_bytes() == b"keep"
    assert set(item.name for item in output.iterdir()) == {
        "keep-me.txt",
        "subdir",
        "scan_report.json",
        "scan_summary.md",
    }
    json.loads((output / "scan_report.json").read_text(encoding="utf-8"))
    assert (output / "scan_summary.md").read_text(encoding="utf-8").startswith(
        "# Scan Summary\n"
    )


def test_all_path_fields_in_report_use_posix_slashes(
    jar_factory, monkeypatch, tmp_path
):
    """Req 38: every path field (including low-confidence and failures) uses '/'."""

    _patch_detector(monkeypatch, encoding="GBK", percent_coherence=42.0)
    gbk = "a=物品\nb=物品\n".encode("gbk")
    first = jar_factory(
        "posix-one.jar",
        {
            "META-INF/mods.toml": 'modId="posixmod"\n',
            "assets/posixmod/lang/en_us.lang": gbk,
        },
    )
    second = jar_factory(
        "posix-two.jar",
        {
            "META-INF/mods.toml": 'modId="posixmod"\n',
            "assets/posixmod/lang/fr_fr.json": _json({"a": "A"}),
        },
    )
    broken = _write_broken_jar(first.parent / "posix-broken.jar")
    report = scan_paths([first.parent])
    assert report["duplicate_modids"]
    assert report["failed_jars"]
    assert report["low_confidence_encodings"]

    filesystem_paths: list[str] = []
    internal_paths: list[str] = []
    for jar in report["jars"]:
        filesystem_paths.append(jar["path"])
    for record in report["language_files"]:
        filesystem_paths.append(record["jar"])
        internal_paths.append(record["path"])
    for duplicate in report["duplicate_modids"]:
        filesystem_paths.extend(duplicate["jar_paths"])
    for failed in report["failed_jars"]:
        filesystem_paths.append(failed["path"])
    for low in report["low_confidence_encodings"]:
        filesystem_paths.append(low["jar"])
        internal_paths.append(low["path"])

    all_path_values = filesystem_paths + internal_paths
    assert all(isinstance(value, str) for value in all_path_values)
    assert all("\\" not in value for value in all_path_values)
    assert all(value.startswith(tmp_path.as_posix()) for value in filesystem_paths)
    assert all(not value.startswith("/") for value in internal_paths)
    assert first.as_posix() in filesystem_paths
    assert second.as_posix() in filesystem_paths
    assert broken.as_posix() in filesystem_paths
    assert len(report["low_confidence_encodings"]) == 1
    assert report["low_confidence_encodings"][0]["encoding_confidence"] == 0.42


def test_missing_input_path_is_warned_and_report_still_written(tmp_path):
    """Missing inputs are skipped and recorded as warnings, without a crash."""

    missing = tmp_path / "does-not-exist.jar"
    output = tmp_path / "warnings-out"
    assert run_cli(["scan", str(missing), "--output", str(output)]) == 1
    report = json.loads((output / "scan_report.json").read_text(encoding="utf-8"))
    assert report["summary"]["jar_count"] == 0
    assert report["jars"] == []
    markdown = (output / "scan_summary.md").read_text(encoding="utf-8")
    assert "未找到 JAR" in markdown
    assert "## Scan Warnings" in markdown
    assert "Skipped input path" in markdown
    assert missing.as_posix() in markdown


def test_unreadable_directory_is_skipped_and_recorded(jar_factory, monkeypatch):
    """Unreadable directories are skipped, recorded, and never abort the walk."""

    hidden = jar_factory(
        "blocked/secret/hidden.jar",
        {"assets/hiddenmod/lang/en_us.json": _json({"a": "A"})},
    )
    blocked_root = hidden.parent.parent
    original_scandir = os.scandir

    def guarded_scandir(path):
        if Path(path) == hidden.parent:
            raise PermissionError(13, "Access is denied", str(path))
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", guarded_scandir)
    warnings: list[str] = []
    report = scan_paths([blocked_root], warnings=warnings)
    assert report["summary"]["jar_count"] == 0
    assert any(
        "Skipped unreadable directory" in warning and hidden.parent.as_posix() in warning
        for warning in warnings
    )
    markdown = render_summary(report, warnings=warnings)
    assert "## Scan Warnings" in markdown
    assert hidden.parent.as_posix() in markdown


def test_symlink_or_junction_directory_is_not_followed(jar_factory, tmp_path):
    """A directory link to another mods folder is skipped and recorded."""

    outside_jar = jar_factory(
        "outside.jar", {"assets/outside/lang/en_us.json": _json({"a": "A"})}
    )
    scan_root = outside_jar.parent / "scan-root"
    scan_root.mkdir()
    link = scan_root / "linked-mods"
    try:
        if os.name == "nt":
            created = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside_jar.parent)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if created.returncode != 0:
                pytest.skip(f"cannot create junction: {created.stderr or created.stdout}")
        else:
            os.symlink(outside_jar.parent, link, target_is_directory=True)
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"cannot create directory link: {exc}")

    try:
        warnings: list[str] = []
        report = scan_paths([scan_root], warnings=warnings)
        assert report["summary"]["jar_count"] == 0
        assert report["jars"] == []
        assert any(
            "Skipped symbolic link or junction" in warning
            and link.as_posix() in warning
            for warning in warnings
        )
        markdown = render_summary(report, warnings=warnings)
        assert "## Scan Warnings" in markdown
        assert "Skipped symbolic link or junction" in markdown

        # An explicitly supplied linked root is also skipped and recorded.
        root_warnings: list[str] = []
        root_report = scan_paths([link], warnings=root_warnings)
        assert root_report["summary"]["jar_count"] == 0
        assert any(
            "Skipped symbolic link or junction" in warning
            and link.as_posix() in warning
            for warning in root_warnings
        )
    finally:
        # Remove only the link itself; the real mods directory and its JAR stay.
        try:
            os.rmdir(link)
        except OSError:
            try:
                os.unlink(link)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Regression tests added after independent specification review
# ---------------------------------------------------------------------------


def test_cli_refuses_output_inside_input_folder_or_jar_directory(
    jar_factory, tmp_path
):
    """Safety: refuse output inside a scanned folder or directly at JAR's parent."""

    jar = jar_factory(
        "safe-output.jar",
        {"assets/safeoutput/lang/en_us.json": _json({"a": "A"})},
    )
    mods = jar.parent
    before = sorted(item.name for item in mods.iterdir())

    for target in (mods, mods / "reports", mods / "nested" / "reports"):
        assert run_cli(["scan", str(mods), "--output", str(target)]) == 1
    assert run_cli(["scan", str(jar), "--output", str(mods)]) == 1

    # The refused commands created nothing in the original mods directory.
    assert sorted(item.name for item in mods.iterdir()) == before

    # A sibling directory is not inside the input and is allowed as usual.
    outside = tmp_path / "sibling-reports"
    assert run_cli(["scan", str(mods), "--output", str(outside)]) == 0
    assert (outside / "scan_report.json").is_file()
    assert sorted(item.name for item in mods.iterdir()) == before

    # A dedicated output subdirectory remains usable for a single-JAR scan
    # (common parent layout: <tmp>/mod.jar with --output <tmp>/out).
    dedicated = mods / "jar-reports"
    assert run_cli(["scan", str(jar), "--output", str(dedicated)]) == 0
    assert (dedicated / "scan_report.json").is_file()


@pytest.mark.parametrize(
    ("raw", "token"),
    [
        ('{"a": NaN, "b": "ok"}', "NaN"),
        ('{"a": Infinity, "b": "ok"}', "Infinity"),
        ('{"a": -Infinity, "b": "ok"}', "-Infinity"),
    ],
)
def test_json_rejects_nonstandard_nan_and_infinity_constants(
    jar_factory, raw, token
):
    """Strict JSON: Python-only NaN/Infinity constants are json_decode_error."""

    jar = jar_factory(
        "nonstandard-constant.jar",
        {"assets/strictjson/lang/en_us.json": raw},
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "failed"
    assert record["encoding"] == "utf-8"
    assert record["encoding_confidence"] == 1.0
    assert record["key_count"] == 0
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 0
    assert record["invalid_values"] == []
    assert record["duplicate_keys"] == []
    assert record["parse_errors"] == [
        {
            "type": "json_decode_error",
            "message": f"invalid JSON constant: {token}",
            "line": 1,
            "column": 1,
        }
    ]


def test_duplicate_keys_distinguish_dotted_key_from_nested_location(jar_factory):
    """Duplicate detection dedupes by location, not by ambiguous rendered string."""

    raw = '{"a.b":"1","a.b":"2","a":{"b":"3","b":"4"}}'
    jar = jar_factory(
        "dotted-duplicate.jar",
        {"assets/dotteddup/lang/en_us.json": raw},
    )
    record = _only_file(scan_paths([jar]))
    assert record["status"] == "non_standard_nested"
    # Top-level key "a.b" and nested a -> b are separate duplicate locations;
    # their fallback dot notation is identical, so both entries are kept.
    assert record["duplicate_keys"] == ["a.b", "a.b"]
    assert record["key_count"] == 2
    assert record["non_empty_count"] == 1
    assert record["empty_count"] == 0
    assert record["invalid_values"] == [{"key": "a", "actual_type": "dict"}]


def test_empty_valued_keys_keep_language_valid_at_zero_coverage(jar_factory):
    """Empty/null keys stay in the key union; only an empty union is no_valid_language."""

    jar = jar_factory(
        "empty-only.jar",
        {
            "assets/emptyonly/lang/en_us.json": _json(
                {"a": "", "b": "   ", "c": None}
            )
        },
    )
    report = scan_paths([jar])
    record = _only_file(report)
    assert record["status"] == "ok"
    assert record["key_count"] == 3
    assert record["non_empty_count"] == 0
    assert record["empty_count"] == 3
    candidate = report["modid_language_coverage"]["emptyonly"][0]
    assert candidate["coverage"] == 0.0
    assert candidate["non_empty_count"] == 0
    assert candidate["file_count"] == 1
    assert candidate["total_file_count"] == 1
    assert candidate["is_recommended"] is True
    assert report["recommended_source_language"]["emptyonly"] == {
        "language": "en_us",
        "coverage": 0.0,
        "non_empty_count": 0,
        "reason": "highest coverage",
    }


def test_file_count_and_total_file_count_with_mixed_valid_and_excluded(jar_factory):
    """file_count counts participants; total_file_count counts every discovered file."""

    jar = jar_factory(
        "mixed-counts.jar",
        {
            "assets/mixedcount/lang/en_us.json": _json({"a": "A", "b": "B"}),
            "assets/mixedcount/lang/en_us.properties": "a=A\n",
            "assets/mixedcount/i18n/en_us.json": _json(
                {"nested": {"x": "y"}}
            ),
            "assets/mixedcount/locale/en_us.lang": "#PARSE_ESCAPES\nkey:value\n",
        },
    )
    report = scan_paths([jar])
    assert report["summary"]["language_file_count"] == 4
    assert report["summary"]["needs_review_count"] == 1
    statuses = {
        (item["path"], item["status"]) for item in report["language_files"]
    }
    assert statuses == {
        ("assets/mixedcount/lang/en_us.json", "ok"),
        ("assets/mixedcount/lang/en_us.properties", "unsupported"),
        ("assets/mixedcount/i18n/en_us.json", "non_standard_nested"),
        ("assets/mixedcount/locale/en_us.lang", "needs_review"),
    }
    candidate = report["modid_language_coverage"]["mixedcount"][0]
    assert candidate["language"] == "en_us"
    assert candidate["coverage"] == 1.0
    assert candidate["non_empty_count"] == 2
    assert candidate["file_count"] == 1
    assert candidate["total_file_count"] == 4
    assert candidate["is_recommended"] is True
    assert report["recommended_source_language"]["mixedcount"]["non_empty_count"] == 2


def test_lowest_confidence_is_minimum_across_all_participating_files(
    jar_factory, monkeypatch
):
    """Tie-break confidence uses the minimum of all participating files, not only primary."""

    def fake_detector(data: bytes):
        if b"@A_HIGH@" in data:
            coherence = 90.0
        elif b"@A_LOW@" in data:
            coherence = 40.0
        else:
            coherence = 50.0
        return _FakeMatches(_FakeBest("GBK", coherence))

    monkeypatch.setattr(charset_normalizer, "from_bytes", fake_detector)
    jar = jar_factory(
        "confidence-aggregate.jar",
        {
            "assets/confagg/lang/en_us.lang": "# @A_HIGH@\nkey=物品\n".encode(
                "gbk"
            ),
            "assets/confagg/i18n/en_us.lang": "# @A_LOW@\nkey=物品\n".encode(
                "gbk"
            ),
            "assets/confagg/lang/de_de.lang": "# @B_MID@\nkey=物品\n".encode(
                "gbk"
            ),
        },
    )
    report = scan_paths([jar])
    files = _files_by_path(report)
    assert files["assets/confagg/lang/en_us.lang"]["encoding_confidence"] == 0.9
    assert files["assets/confagg/i18n/en_us.lang"]["encoding_confidence"] == 0.4
    assert files["assets/confagg/lang/de_de.lang"]["encoding_confidence"] == 0.5

    candidates = {
        item["language"]: item
        for item in report["modid_language_coverage"]["confagg"]
    }
    assert candidates["en_us"]["file_count"] == 2
    assert candidates["en_us"]["total_file_count"] == 2
    assert candidates["en_us"]["coverage"] == 1.0
    assert candidates["de_de"]["file_count"] == 1
    assert candidates["de_de"]["coverage"] == 1.0
    # min(en_us)=0.4 is worse than de_de=0.5.  Using max/primary-only/average
    # for en_us would incorrectly let en_us win (0.9, 0.9 or 0.65 > 0.5).
    assert report["recommended_source_language"]["confagg"] == {
        "language": "de_de",
        "coverage": 1.0,
        "non_empty_count": 1,
        "reason": "tie-break: encoding_confidence",
    }
    assert report["low_confidence_encodings"] == [
        {
            "jar": jar.as_posix(),
            "path": "assets/confagg/i18n/en_us.lang",
            "encoding": "gbk",
            "encoding_confidence": 0.4,
        }
    ]


def test_parse_error_count_sums_across_all_participating_files(jar_factory):
    """Tie-break parse_errors sums every participant, including non-primary files."""

    jar = jar_factory(
        "error-aggregate.jar",
        {
            "assets/erroragg/lang/de_de.lang": "key=Hallo\n",
            "assets/erroragg/i18n/de_de.lang": "key=Hallo\n=bad1\n=bad2\n",
            "assets/erroragg/lang/fr_fr.lang": "key=Bonjour\n=bad\n",
        },
    )
    report = scan_paths([jar])
    files = _files_by_path(report)
    assert len(files["assets/erroragg/lang/de_de.lang"]["parse_errors"]) == 0
    assert len(files["assets/erroragg/i18n/de_de.lang"]["parse_errors"]) == 2
    assert len(files["assets/erroragg/lang/fr_fr.lang"]["parse_errors"]) == 1
    candidates = {
        item["language"]: item
        for item in report["modid_language_coverage"]["erroragg"]
    }
    assert candidates["de_de"]["file_count"] == 2
    assert candidates["de_de"]["total_file_count"] == 2
    assert candidates["fr_fr"]["file_count"] == 1
    assert candidates["de_de"]["coverage"] == candidates["fr_fr"]["coverage"] == 1.0
    # Primary files: de_de has 0 errors and sorts first; fr_fr has 1.  Only a
    # sum over all participants (de_de=2, fr_fr=1) makes fr_fr win.
    assert report["recommended_source_language"]["erroragg"] == {
        "language": "fr_fr",
        "coverage": 1.0,
        "non_empty_count": 1,
        "reason": "tie-break: parse_errors",
    }


def test_primary_file_path_ascending_within_same_tier(jar_factory):
    """Same path tier + same format -> lexicographically smaller JAR-internal path."""

    jar = jar_factory(
        "primary-alpha.jar",
        {
            "assets/primaryalpha/i18n/z/en_us.json": _json({"k": "Z"}),
            "assets/primaryalpha/i18n/a/en_us.json": _json({"k": "A"}),
        },
    )
    report = scan_paths([jar])
    primary = select_primary_file(report["language_files"])
    assert primary is not None
    assert primary["path"] == "assets/primaryalpha/i18n/a/en_us.json"
    assert primary["path_type"] == "custom"


def test_primary_file_data_beats_custom_and_custom_beats_inferred(jar_factory):
    """Primary tiers: data_path > custom assets; custom assets > inferred_path."""

    jar = jar_factory(
        "primary-tiers.jar",
        {
            "assets/tierprio/i18n/en_us.json": _json({"k": "E"}),
            "data/tierprio/lang/en_us.json": _json({"k": "D"}),
            "assets/tierprio/i18n/de_de.json": _json({"k": "D"}),
            "i18n/de_de.json": _json({"k": "I"}),
        },
    )
    report = scan_paths([jar])
    records = report["language_files"]
    en = [item for item in records if item["language"] == "en_us"]
    de = [item for item in records if item["language"] == "de_de"]
    en_primary = select_primary_file(en)
    de_primary = select_primary_file(de)
    assert en_primary is not None
    assert de_primary is not None
    assert en_primary["path"] == "data/tierprio/lang/en_us.json"
    assert en_primary["path_type"] == "data_path"
    assert de_primary["path"] == "assets/tierprio/i18n/de_de.json"
    assert de_primary["path_type"] == "custom"


def test_mods_toml_missing_modid_falls_back_to_valid_fabric(jar_factory):
    """Metadata priority: fabric is used when mods.toml is readable but has no modId."""

    jar = jar_factory(
        "fabric-fallback.jar",
        {
            "META-INF/mods.toml": 'modLoader="javafml"\n[[mods]]\nversion="1"\n',
            "fabric.mod.json": _json({"schemaVersion": 1, "id": "fabricfallback"}),
            "assets/fabricfallback/lang/en_us.json": _json({"a": "A"}),
        },
    )
    report = scan_paths([jar])
    assert report["jars"][0]["modid"] == "fabricfallback"
    assert report["jars"][0]["modid_source"] == "fabric.mod.json"
    assert report["jars"][0]["status"] == "ok"
    assert _only_file(report)["status"] == "ok"


def test_unreadable_metadata_entries_fall_back_to_fabric_then_path(
    jar_factory, monkeypatch
):
    """A bad metadata entry is ignored so lower-priority modid sources still work."""

    jar = jar_factory(
        "metadata-read-errors.jar",
        {
            "META-INF/mods.toml": 'modId="tomlmod"\n',
            "fabric.mod.json": _json({"schemaVersion": 1, "id": "fabricmod"}),
            "assets/fabricmod/lang/en_us.json": _json({"a": "A"}),
        },
    )
    original_read = zipfile.ZipFile.read

    def read_with_failures(failing_names: set[str]):
        def fake_read(self, name, *args, **kwargs):
            filename = name.filename if isinstance(name, zipfile.ZipInfo) else str(name)
            if filename in failing_names:
                raise zipfile.BadZipFile("simulated bad entry CRC")
            return original_read(self, name, *args, **kwargs)

        return fake_read

    monkeypatch.setattr(
        zipfile.ZipFile,
        "read",
        read_with_failures({"META-INF/mods.toml"}),
    )
    from_fabric = scan_paths([jar])
    assert from_fabric["jars"][0]["status"] == "ok"
    assert from_fabric["jars"][0]["modid"] == "fabricmod"
    assert from_fabric["jars"][0]["modid_source"] == "fabric.mod.json"
    assert _only_file(from_fabric)["status"] == "ok"

    monkeypatch.setattr(
        zipfile.ZipFile,
        "read",
        read_with_failures({"META-INF/mods.toml", "fabric.mod.json"}),
    )
    from_path = scan_paths([jar])
    assert from_path["jars"][0]["status"] == "ok"
    assert from_path["jars"][0]["modid"] == "fabricmod"
    assert from_path["jars"][0]["modid_source"] == "path"
    assert _only_file(from_path)["status"] == "ok"


def test_mount_points_are_skipped_at_root_and_below(jar_factory, monkeypatch):
    """Mount-point children and an explicitly supplied mount-point root are skipped."""

    jar = jar_factory(
        "mount-parent/mounted/inside.jar",
        {"assets/mountmod/lang/en_us.json": _json({"a": "A"})},
    )
    mounted = jar.parent
    root = mounted.parent
    real_ismount = jar_scanner_module._is_mount_point

    monkeypatch.setattr(
        jar_scanner_module,
        "_is_mount_point",
        lambda path: Path(path) == mounted or real_ismount(path),
    )
    warnings: list[str] = []
    below = scan_paths([root], warnings=warnings)
    assert below["summary"]["jar_count"] == 0
    assert any(
        "Skipped mount point" in warning and mounted.as_posix() in warning
        for warning in warnings
    )
    assert "## Scan Warnings" in render_summary(below, warnings=warnings)

    monkeypatch.setattr(
        jar_scanner_module,
        "_is_mount_point",
        lambda path: Path(path) == root or real_ismount(path),
    )
    root_warnings: list[str] = []
    at_root = scan_paths([root], warnings=root_warnings)
    assert at_root["summary"]["jar_count"] == 0
    assert any(
        "Skipped mount point" in warning and root.as_posix() in warning
        for warning in root_warnings
    )
