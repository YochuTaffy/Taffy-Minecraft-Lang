"""Stage-2/3 target inheritance, classification, dry-run parity and merge tests."""

from __future__ import annotations

import codecs
import json
import zipfile
from pathlib import Path
from typing import Any, Mapping

import pytest

from main import run_cli
from src.cache import make_cache_key
from src.jar_scanner import scan_paths
from src.report import write_reports
from src.translation_report import (
    TARGET_BASELINE_FILENAME,
    TranslationOptions,
    run_translation_command,
)
from src.translator import MODEL_NAME, PROMPT_VERSION, TranslationResult


LONG = "A sufficiently long source text for validation warnings."


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _make_scan(
    jar_factory,
    tmp_path: Path,
    jars: Mapping[str, Mapping[str, str | bytes]],
    *,
    scan_name: str = "scan",
):
    paths = [jar_factory(name, files) for name, files in jars.items()]
    report = scan_paths([paths[0].parent])
    scan_dir = tmp_path / scan_name
    write_reports(report, scan_dir)
    return paths, scan_dir / "scan_report.json", report


def _single_scan(
    jar_factory,
    tmp_path: Path,
    values: Mapping[str, Any],
    *,
    modid: str = "examplemod",
):
    return _make_scan(
        jar_factory,
        tmp_path,
        {
            f"{modid}.jar": {
                "META-INF/mods.toml": f'modId="{modid}"\n',
                f"assets/{modid}/lang/en_us.json": _json_text(values),
            }
        },
    )


def _target(out: Path, modid: str = "examplemod", language: str = "zh_cn", ext: str = "json") -> Path:
    return out / "translated" / modid / f"{language}.{ext}"


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _results(out: Path) -> dict[str, Any]:
    return _read_json(out / "translation_results.json")


def _jobs(out: Path) -> dict[str, Any]:
    return _read_json(out / "translation_jobs.json")


def _write_target(out: Path, payload: Mapping[str, Any], **kwargs) -> Path:
    path = _target(out, **kwargs)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def _cache_entry(
    key: str,
    source_text: str,
    translated_text: str,
    *,
    modid: str = "examplemod",
    target_language: str = "zh_cn",
    model_name: str = MODEL_NAME,
    prompt_version: str = PROMPT_VERSION,
) -> tuple[str, dict[str, Any]]:
    cache_key = make_cache_key(
        modid,
        key,
        source_text,
        target_language,
        model_name,
        prompt_version,
    )
    return cache_key, {
        "modid": modid,
        "language_key": key,
        "source_text": source_text,
        "target_language": target_language,
        "model_name": model_name,
        "prompt_version": prompt_version,
        "translated_text": translated_text,
        "status": "success",
        "created_at": "2026-01-02T03:04:05+08:00",
    }


def _write_cache(
    out: Path,
    entries: list[tuple[str, dict[str, Any]]],
    *,
    model_name: str = MODEL_NAME,
    prompt_version: str = PROMPT_VERSION,
) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "model_name": model_name,
        "prompt_version": prompt_version,
        "entries": {key: entry for key, entry in entries},
    }
    path = out / "translation_cache.json"
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


class _RecordingBackend:
    """Deterministic offline backend that records exactly which jobs were asked."""

    def __init__(self, *, fail_keys=(), bad_keys=()):
        self.fail_keys = set(fail_keys)
        self.bad_keys = set(bad_keys)
        self.calls: list[dict[str, Any]] = []

    def translate(self, item):
        self.calls.append(item.to_dict())
        if item.key in self.fail_keys:
            raise RuntimeError("offline simulated backend failure")
        if item.key in self.bad_keys:
            return TranslationResult(
                translated_text="[ZH_CN] invalid response",
                model_name=MODEL_NAME,
                prompt_version=PROMPT_VERSION,
            )
        return TranslationResult(
            translated_text="[ZH_CN] " + item.source_text,
            model_name=MODEL_NAME,
            prompt_version=PROMPT_VERSION,
        )


def _dry_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if ": " in line and not line.startswith("Batch "):
            key, value = line.split(": ", 1)
            fields[key] = value
    return fields


def _dry_batch_identities(text: str) -> list[str]:
    identities: list[str] = []
    for line in text.splitlines():
        if line.startswith("Batch ") and " - " in line:
            identities.extend(part.strip() for part in line.split(" - ", 1)[1].split(","))
    return identities


def _planned_ids(text: str) -> list[int]:
    fields = _dry_fields(text)
    raw = fields["Planned job IDs"]
    if raw == "none":
        return []
    return [int(item.strip()) for item in raw.split(",")]


def _run_offline(
    report_path: Path,
    out: Path,
    backend,
    *,
    dry_run: bool = False,
    **overrides,
) -> int:
    options = TranslationOptions(
        input_path=report_path,
        output_dir=out,
        dry_run=dry_run,
        **overrides,
    )
    return run_translation_command(options, backend=backend)


# ---------------------------------------------------------------------------
# Classification and merge behavior
# ---------------------------------------------------------------------------


def test_existing_target_and_extra_keys_are_preserved_and_not_queued(
    jar_factory, tmp_path, capsys
):
    values = {
        "keep.one": "English source for first existing target.",
        "keep.two": "English source for second existing target.",
        "need.one": "English source that still needs a real translation.",
    }
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _write_target(
        out,
        {
            "keep.one": "已有中文一",
            "legacy.only": "额外保留的中文键",
            "keep.two": "已有中文二",
        },
    )
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    assert rc == 0
    fields = _dry_fields(dry)
    assert fields["Total source keys"] == "3"
    assert fields["Existing target keys"] == "3"  # 2 source keys + 1 extra
    assert fields["Existing English placeholder keys"] == "0"
    assert fields["Existing invalid target keys"] == "0"
    assert fields["Cached keys"] == "0"
    assert fields["Planned items"] == "1"
    assert fields["Planned keys"] == "1"
    assert fields["Additional preserved target-only keys"] == "1"
    assert fields["Final draft keys"] == "4"
    assert _dry_batch_identities(dry) == ["examplemod:need.one"]
    assert backend.calls == []
    assert _read_json(target)["keep.one"] == "已有中文一"

    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["need.one"]
    draft = _read_json(target)
    assert draft == {
        "keep.one": "已有中文一",
        "legacy.only": "额外保留的中文键",
        "keep.two": "已有中文二",
        "need.one": "[ZH_CN] English source that still needs a real translation.",
    }
    payload = _results(out)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["cached"] == 2
    assert payload["summary"]["failed"] == 0
    assert payload["target_classification"]["existing_target_keys"] == 3
    assert payload["target_classification"]["extra_target_keys"] == 1
    assert [job["key"] for job in _jobs(out)["jobs"]] == ["need.one"]
    assert payload["draft_statuses"][0]["status"] == "merged"
    backups = list((out / "backups").rglob("zh_cn.json"))
    assert len(backups) == 1


def test_english_placeholder_is_queued_and_failure_preserves_placeholder(
    jar_factory, tmp_path, capsys
):
    values = {"greeting": "Hello world from the example mod."}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _write_target(out, {"greeting": values["greeting"]})
    old_bytes = target.read_bytes()

    assert _run_offline(report_path, out, _RecordingBackend(), dry_run=True) == 0
    dry_fields = _dry_fields(capsys.readouterr().out)
    assert dry_fields["Existing English placeholder keys"] == "1"
    assert dry_fields["Planned items"] == "1"
    assert dry_fields["Existing target keys"] == "0"

    backend = _RecordingBackend(fail_keys={"greeting"})
    rc = _run_offline(report_path, out, backend)
    assert rc == 1
    assert [call["key"] for call in backend.calls] == ["greeting"]
    assert target.read_bytes() == old_bytes
    assert _read_json(target)["greeting"] == values["greeting"]
    payload = _results(out)
    result = next(item for item in payload["results"] if item["key"] == "greeting")
    assert result["status"] == "failed"
    assert result["classification"] == "existing_english_placeholder"
    assert payload["summary"]["failed"] == 1
    assert not (out / "backups").exists()


@pytest.mark.parametrize(
    ("source", "old_target"),
    [
        ("You have %s items.", "You have items."),
        ("§aGreen door§r", "Green door"),
        ("Line 1\nLine 2", "Line 1 Line 2"),
    ],
)
def test_invalid_existing_target_is_queued_and_success_overwrites_it(
    jar_factory, tmp_path, capsys, source, old_target
):
    values = {"bad.key": source, "good.key": "A valid source value to leave alone."}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _write_target(out, {"bad.key": old_target, "good.key": "有效中文"})
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    fields = _dry_fields(dry)
    assert rc == 0
    assert fields["Existing invalid target keys"] == "1"
    assert fields["Existing target keys"] == "1"
    assert fields["Planned items"] == "1"
    assert _dry_batch_identities(dry) == ["examplemod:bad.key"]

    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["bad.key"]
    draft = _read_json(target)
    assert draft["good.key"] == "有效中文"
    assert draft["bad.key"] == "[ZH_CN] " + source
    payload = _results(out)
    assert payload["target_classification"]["existing_invalid_target_keys"] == 1
    warnings = [item for item in payload["warnings"] if item["code"] == "existing_target_invalid"]
    assert len(warnings) == 1
    assert warnings[0]["key"] == "bad.key"
    assert warnings[0]["error_code"]
    assert payload["summary"]["translated"] == 1
    assert list((out / "backups").rglob("zh_cn.json"))


def test_invalid_existing_target_failure_keeps_old_value_and_warning(jar_factory, tmp_path):
    values = {"bad.key": "You have %s items."}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _write_target(out, {"bad.key": "You have items."})
    old_bytes = target.read_bytes()
    backend = _RecordingBackend(fail_keys={"bad.key"})
    rc = _run_offline(report_path, out, backend)
    assert rc == 1
    assert target.read_bytes() == old_bytes
    payload = _results(out)
    result = payload["results"][0]
    assert result["status"] == "failed"
    assert result["classification"] == "existing_target_invalid"
    assert payload["target_classification"]["existing_invalid_target_keys"] == 1
    assert any(
        item["code"] == "existing_target_invalid" for item in payload["warnings"]
    )
    assert payload["draft_statuses"] == [
        {"path": "translated/examplemod/zh_cn.json", "status": "unchanged"}
    ]
    assert not (out / "backups").exists()


def test_empty_whitespace_and_non_string_target_values_are_ignored(
    jar_factory, tmp_path, capsys
):
    values = {
        "blank": "Source for whitespace target.",
        "empty": "Source for empty target.",
        "number": "Source for numeric target.",
        "valid": "Source for a valid existing target.",
    }
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _write_target(
        out,
        {
            "blank": "   ",
            "empty": "",
            "number": 123,
            "valid": "有效中文",
            "ignored.extra": "",
            "ignored.number": 7,
        },
    )
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    fields = _dry_fields(dry)
    assert rc == 0
    assert fields["Total source keys"] == "4"
    assert fields["Existing target keys"] == "1"
    assert fields["Existing invalid target keys"] == "0"
    assert fields["Planned items"] == "3"
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["blank", "empty", "number"]
    draft = _read_json(target)
    assert draft["valid"] == "有效中文"
    assert draft["blank"].startswith("[ZH_CN] ")
    assert draft["empty"].startswith("[ZH_CN] ")
    assert draft["number"].startswith("[ZH_CN] ")
    # Empty/non-string target-only values are ignored, not treated as content.
    assert "ignored.extra" not in draft
    assert "ignored.number" not in draft


def test_cache_value_never_overwrites_valid_existing_target(jar_factory, tmp_path, capsys):
    values = {"keep": "Source text for the existing target.", "new": "Source text for a cached key."}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _write_target(out, {"keep": "手工已有译文"})
    _write_cache(
        out,
        [
            _cache_entry("keep", values["keep"], "缓存中不同的译文"),
            _cache_entry("new", values["new"], "缓存中的新译文"),
        ],
    )
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    fields = _dry_fields(dry)
    assert fields["Existing target keys"] == "1"
    assert fields["Cached keys"] == "1"
    assert fields["Planned items"] == "0"
    assert backend.calls == []

    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert backend.calls == []
    draft = _read_json(target)
    assert draft["keep"] == "手工已有译文"
    assert draft["new"] == "缓存中的新译文"
    payload = _results(out)
    assert payload["summary"]["translated"] == 0
    assert payload["summary"]["cached"] == 2
    assert [job["key"] for job in _jobs(out)["jobs"]] == []
    assert payload["target_classification"]["cached_keys"] == 1
    assert payload["target_classification"]["existing_target_keys"] == 1


def test_force_retranslates_existing_and_cached_and_keeps_unselected_keys(
    jar_factory, tmp_path
):
    values = {
        "one": "First force source value.",
        "two": "Second force source value.",
        "three": "Third force source value.",
        "four": "Fourth force source value.",
    }
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _write_target(
        out,
        {
            "one": "旧一",
            "two": "旧二",
            "three": "旧三",
            "four": "旧四",
            "legacy": "旧额外键",
        },
    )
    _write_cache(
        out,
        [
            _cache_entry("one", values["one"], "缓存旧一"),
            _cache_entry("three", values["three"], "缓存旧三"),
        ],
    )
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, force_translate=True, limit=2)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["one", "two"]
    draft = _read_json(target)
    assert draft["one"] == "[ZH_CN] " + values["one"]
    assert draft["two"] == "[ZH_CN] " + values["two"]
    assert draft["three"] == "旧三"
    assert draft["four"] == "旧四"
    assert draft["legacy"] == "旧额外键"
    payload = _results(out)
    assert payload["target_classification"]["planned_items"] == 2
    assert payload["target_classification"]["cached_keys"] == 0
    assert payload["target_classification"]["existing_target_keys"] == 5
    assert [job["key"] for job in _jobs(out)["jobs"]] == ["one", "two"]
    # The previous successful cache entries for unselected old targets survive.
    cache_entries = _read_json(out / "translation_cache.json")["entries"]
    assert len(cache_entries) == 3


def test_limit_counts_only_missing_work_not_existing_targets(jar_factory, tmp_path, capsys):
    values = {
        "a": "Source A for limit behavior.",
        "b": "Source B for limit behavior.",
        "c": "Source C for limit behavior.",
        "d": "Source D for limit behavior.",
        "e": "Source E for limit behavior.",
    }
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    _write_target(out, {"a": "旧甲", "b": "旧乙"})
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True, limit=2)
    dry = capsys.readouterr().out
    assert rc == 0
    assert _dry_batch_identities(dry) == ["examplemod:c", "examplemod:d"]
    fields = _dry_fields(dry)
    assert fields["Existing target keys"] == "2"
    assert fields["Planned items"] == "2"
    assert fields["Limit"] == "2"
    rc = _run_offline(report_path, out, backend, limit=2)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["c", "d"]
    draft = _read_json(_target(out))
    assert draft["a"] == "旧甲"
    assert draft["b"] == "旧乙"
    assert draft["c"].startswith("[ZH_CN] ")
    assert draft["d"].startswith("[ZH_CN] ")
    assert draft["e"] == values["e"]
    assert [job["key"] for job in _jobs(out)["jobs"]] == ["c", "d"]


def test_dry_run_and_formal_queue_share_exact_planned_jobs(jar_factory, tmp_path, capsys):
    values = {
        "k0": "Existing target zero source.",
        "k1": "Existing target one source.",
        "k2": "Placeholder two source text.",
        "k3": "You have %s items.",
        "k4": "Cached four source text.",
        "k5": "Missing five source text.",
    }
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    _write_target(
        out,
        {
            "k0": "旧零",
            "k1": "旧一",
            "k2": values["k2"],
            "k3": "You have items.",
        },
    )
    _write_cache(
        out,
        [
            _cache_entry("k0", values["k0"], "缓存零"),
            _cache_entry("k4", values["k4"], "缓存四"),
        ],
    )
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True, limit=2)
    dry = capsys.readouterr().out
    assert rc == 0
    assert backend.calls == []
    planned_ids = _planned_ids(dry)
    planned_identities = _dry_batch_identities(dry)
    fields = _dry_fields(dry)
    assert fields["Total source keys"] == "6"
    assert fields["Existing target keys"] == "2"
    assert fields["Existing English placeholder keys"] == "1"
    assert fields["Existing invalid target keys"] == "1"
    assert fields["Cached keys"] == "1"
    assert fields["Planned items"] == "2"
    assert planned_identities == ["examplemod:k2", "examplemod:k3"]

    rc = _run_offline(report_path, out, backend, limit=2)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["k2", "k3"]
    jobs_payload = _jobs(out)
    assert jobs_payload["planned_job_ids"] == planned_ids
    assert [
        job["key"] for job in jobs_payload["jobs"]
    ] == ["k2", "k3"]
    assert jobs_payload["jobs"][0]["source_text"] == values["k2"]
    assert jobs_payload["jobs"][1]["source_text"] == values["k3"]
    assert all(job["target_language"] == "zh_cn" for job in jobs_payload["jobs"])
    # The backend received exactly the same complete items as the persisted queue.
    assert backend.calls == jobs_payload["jobs"]
    draft = _read_json(_target(out))
    assert draft["k0"] == "旧零"
    assert draft["k1"] == "旧一"
    assert draft["k2"].startswith("[ZH_CN] ")
    assert draft["k3"].startswith("[ZH_CN] ")
    assert draft["k4"] == "缓存四"
    assert draft["k5"] == values["k5"]


# ---------------------------------------------------------------------------
# Cache matching
# ---------------------------------------------------------------------------


def test_cache_hit_requires_source_and_target_language_match(jar_factory, tmp_path, capsys):
    values = {
        "cached": "Source for the exact cached entry.",
        "wrong_source": "Current changed source text.",
        "wrong_language": "Source cached only for another language.",
    }
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    _write_cache(
        out,
        [
            _cache_entry("cached", values["cached"], "精确缓存译文"),
            _cache_entry("wrong_source", "An older different source text.", "旧源缓存"),
            _cache_entry(
                "wrong_language",
                values["wrong_language"],
                "其他语言缓存",
                target_language="de_de",
            ),
        ],
    )
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    assert rc == 0
    fields = _dry_fields(dry)
    assert fields["Cached keys"] == "1"
    assert fields["Planned items"] == "2"
    assert _dry_batch_identities(dry) == [
        "examplemod:wrong_source",
        "examplemod:wrong_language",
    ]
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == [
        "wrong_source",
        "wrong_language",
    ]
    draft = _read_json(_target(out))
    assert draft["cached"] == "精确缓存译文"
    assert draft["wrong_source"].startswith("[ZH_CN] ")
    assert draft["wrong_language"].startswith("[ZH_CN] ")


@pytest.mark.parametrize("header_field", ["model_name", "prompt_version"])
def test_cache_model_or_prompt_metadata_mismatch_is_stale(
    jar_factory, tmp_path, capsys, header_field
):
    values = {"key": "Source that needs cache metadata invalidation."}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    model = "other-model" if header_field == "model_name" else MODEL_NAME
    prompt = "other-prompt" if header_field == "prompt_version" else PROMPT_VERSION
    _write_cache(
        out,
        [_cache_entry("key", values["key"], "旧模型缓存", model_name=model, prompt_version=prompt)],
        model_name=model,
        prompt_version=prompt,
    )
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    assert rc == 0
    assert _dry_fields(dry)["Cached keys"] == "0"
    assert _dry_fields(dry)["Planned items"] == "1"
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert len(backend.calls) == 1
    cache_payload = _read_json(out / "translation_cache.json")
    assert cache_payload["model_name"] == MODEL_NAME
    assert cache_payload["prompt_version"] == PROMPT_VERSION
    assert len(cache_payload["entries"]) == 1


def test_invalid_cached_value_is_retranslated_and_cache_is_backed_up(
    jar_factory, tmp_path, capsys
):
    values = {
        "empty": "Source for an empty cached value.",
        "placeholder": "You have %s items.",
        "valid": "Source for a valid cached value.",
    }
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    _write_cache(
        out,
        [
            _cache_entry("empty", values["empty"], ""),
            _cache_entry("placeholder", values["placeholder"], "You have items."),
            _cache_entry("valid", values["valid"], "有效缓存"),
        ],
    )
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    assert rc == 0
    fields = _dry_fields(dry)
    assert fields["Cached keys"] == "1"
    assert fields["Planned items"] == "2"
    assert _dry_batch_identities(dry) == [
        "examplemod:empty",
        "examplemod:placeholder",
    ]
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["empty", "placeholder"]
    backups = list(out.glob("translation_cache.corrupt-*.json"))
    assert len(backups) == 1
    rebuilt = _read_json(out / "translation_cache.json")
    assert len(rebuilt["entries"]) == 3
    assert all(entry["translated_text"].strip() for entry in rebuilt["entries"].values())
    draft = _read_json(_target(out))
    assert draft["valid"] == "有效缓存"
    assert draft["empty"].startswith("[ZH_CN] ")
    assert draft["placeholder"].startswith("[ZH_CN] ")


# ---------------------------------------------------------------------------
# File-less fallback, invalid target files, real-data shape
# ---------------------------------------------------------------------------


def test_missing_target_file_marks_source_keys_missing(jar_factory, tmp_path, capsys):
    values = {"one": "Source one.", "two": "Source two."}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    assert rc == 0
    fields = _dry_fields(dry)
    assert fields["Total source keys"] == "2"
    assert fields["Existing target keys"] == "0"
    assert fields["Cached keys"] == "0"
    assert fields["Planned items"] == "2"
    assert not out.exists()
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["one", "two"]
    assert set(_read_json(_target(out))) == {"one", "two"}
    assert not (out / "backups").exists()
    assert "draft_statuses" not in _results(out)


@pytest.mark.parametrize("bad_bytes", [b'{"broken": ', b"[]", b"not-json"])
def test_invalid_target_json_is_recorded_ignored_and_backed_up(
    jar_factory, tmp_path, capsys, bad_bytes
):
    values = {"one": "A valid source value for target recovery.", "two": "Another valid source."}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _target(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(bad_bytes)
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry_capture = capsys.readouterr()
    assert rc == 0
    assert "target_file_invalid" in dry_capture.err
    assert _dry_fields(dry_capture.out)["Planned items"] == "2"
    assert target.read_bytes() == bad_bytes
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["one", "two"]
    draft = _read_json(target)
    assert set(draft) == {"one", "two"}
    assert all(value.startswith("[ZH_CN] ") for value in draft.values())
    payload = _results(out)
    warnings = [item for item in payload["warnings"] if item["code"] == "target_file_invalid"]
    assert len(warnings) == 1
    assert warnings[0]["error_code"] in {
        "target_parse_error",
        "target_not_object",
    }
    assert payload["draft_statuses"][0]["status"] == "updated"
    backups = list((out / "backups").rglob("zh_cn.json"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == bad_bytes
    markdown = (out / "translation_summary.md").read_text(encoding="utf-8")
    assert "target_file_invalid" in markdown


def test_results_fallback_is_exact_by_mod_language_key_and_source(
    jar_factory, tmp_path, capsys
):
    values = {"keep": "Source kept via fallback.", "other": "Source still needing translation."}
    _, report_path, scan_report = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    out.mkdir(parents=True)
    target_path = "assets/examplemod/lang/zh_cn.json"

    def entry(key, text, **overrides):
        base = {
            "modid": "examplemod",
            "source_language": "en_us",
            "target_language": "zh_cn",
            "jar": "",
            "source_path": "assets/examplemod/lang/en_us.json",
            "target_path": target_path,
            "format": "json",
            "key": key,
            "source_text": values.get(key),
            "translated_text": text,
            "status": "translated",
            "cache_hit": False,
            "validation": {"passed": True, "errors": [], "warnings": []},
        }
        base.update(overrides)
        return base

    results_payload = {
        "version": 1,
        "source_language": "en_us",
        "target_language": "zh_cn",
        "model_name": MODEL_NAME,
        "prompt_version": PROMPT_VERSION,
        "summary": {},
        "results": [
            entry("keep", "回退保留的译文"),
            entry("legacy", "回退额外旧键", source_text=None, status="cached"),
            entry("other", "旧的其他源译文", source_text="An old stale source text."),
            entry("keep", "其他语言译文", target_language="de_de"),
            entry("keep", "其他模组译文", modid="othermod"),
            entry("other", "旧文件其他路径译文", target_path="assets/other/lang/zh_cn.json"),
            {"modid": "examplemod", "target_language": "zh_cn", "key": "keep", "status": "failed", "translated_text": "失败译文"},
        ],
    }
    (out / "translation_results.json").write_text(
        json.dumps(results_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    assert rc == 0
    fields = _dry_fields(dry)
    assert fields["Existing target keys"] == "2"
    assert fields["Additional preserved target-only keys"] == "1"
    assert fields["Planned items"] == "1"
    assert _dry_batch_identities(dry) == ["examplemod:other"]
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["other"]
    draft = _read_json(_target(out))
    assert draft == {
        "keep": "回退保留的译文",
        "legacy": "回退额外旧键",
        "other": "[ZH_CN] " + values["other"],
    }
    assert _results(out)["draft_statuses"][0]["status"] == "generated"
    assert not (out / "backups").exists()


def test_original_target_snapshot_distinguishes_preexisting_keys_from_cache_hits(
    jar_factory, tmp_path, capsys
):
    values = {
        "keep_same": "Source whose original translation equals a cache value.",
        "keep_diff": "Source whose original translation differs from cache.",
        "new_hit": "Source supplied by a cache hit only.",
        "placeholder": "Source still shown as an English placeholder.",
    }
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    original = {
        "keep_same": "相同的旧中文",
        "keep_diff": "不同的旧中文",
        "legacy": "原有额外键",
    }
    _write_target(
        out,
        {
            **original,
            "new_hit": "缓存补入的新译文",
            "placeholder": values["placeholder"],
        },
    )
    # A retained original-target snapshot is authoritative provenance even
    # when some original keys happen to have the same text as cache entries.
    (out / "original_zh_cn.json").write_text(
        json.dumps(original, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    _write_cache(
        out,
        [
            _cache_entry("keep_same", values["keep_same"], "相同的旧中文"),
            _cache_entry("keep_diff", values["keep_diff"], "缓存里的不同译文"),
            _cache_entry("new_hit", values["new_hit"], "缓存补入的新译文"),
        ],
    )
    backend = _RecordingBackend()
    assert _run_offline(report_path, out, backend, dry_run=True) == 0
    dry = capsys.readouterr().out
    fields = _dry_fields(dry)
    assert fields["Existing target keys"] == "3"
    assert fields["Existing English placeholder keys"] == "1"
    assert fields["Cached keys"] == "1"
    assert fields["Planned items"] == "1"
    assert fields["Additional preserved target-only keys"] == "1"
    assert _dry_batch_identities(dry) == ["examplemod:placeholder"]
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["placeholder"]
    draft = _read_json(_target(out))
    assert draft["keep_same"] == "相同的旧中文"
    assert draft["keep_diff"] == "不同的旧中文"
    assert draft["legacy"] == "原有额外键"
    assert draft["new_hit"] == "缓存补入的新译文"
    assert draft["placeholder"].startswith("[ZH_CN] ")
    baseline = _read_json(out / TARGET_BASELINE_FILENAME)
    assert set(baseline["targets"]["translated/examplemod/zh_cn.json"]) == set(original)


def _realistic_source_target_cache(tmp_path: Path):
    source = {f"source_key_{i}": f"Source English text for key {i} enough length." for i in range(99)}
    target_payload = {f"source_key_{i}": f"原有中文文本 key {i}" for i in range(36)}
    target_payload["extra_legacy"] = "额外保留的中文"
    cache_entries = []
    for i in list(range(6)) + list(range(36, 55)):
        key = f"source_key_{i}"
        cache_entries.append(
            _cache_entry(key, source[key], f"缓存译文 key {i}")
        )
    return source, target_payload, cache_entries


def test_real_data_counts_and_merged_100_key_draft(jar_factory, tmp_path, capsys):
    source, target_payload, cache_entries = _realistic_source_target_cache(tmp_path)
    jar = jar_factory(
        "realistic.jar",
        {
            "META-INF/mods.toml": 'modId="examplemod"\n',
            "assets/examplemod/lang/en_us.json": _json_text(source),
        },
    )
    report = scan_paths([jar.parent])
    scan_dir = tmp_path / "scan"
    write_reports(report, scan_dir)
    report_path = scan_dir / "scan_report.json"
    out = tmp_path / "out"
    target = _write_target(out, target_payload)
    original_bytes = target.read_bytes()
    _write_cache(out, cache_entries)

    backend = _RecordingBackend()
    # Dry-run before any write: 37 existing, 19 cache hits, 44 planned.
    rc = _run_offline(report_path, out, backend, dry_run=True)
    first = capsys.readouterr().out
    assert rc == 0
    first_fields = _dry_fields(first)
    assert first_fields["Total source keys"] == "99"
    assert first_fields["Existing target keys"] == "37"
    assert first_fields["Existing English placeholder keys"] == "0"
    assert first_fields["Existing invalid target keys"] == "0"
    assert first_fields["Cached keys"] == "19"
    assert first_fields["Planned items"] == "44"
    assert first_fields["Additional preserved target-only keys"] == "1"
    assert first_fields["Final draft keys"] == "100"

    # A zero-new-job formal run materialises all cache hits plus source English
    # placeholders for the 44 not-yet-translated keys without calling a backend.
    rc = _run_offline(report_path, out, backend, limit=0)
    assert rc == 0
    assert backend.calls == []
    draft = _read_json(target)
    assert len(draft) == 100
    for key, value in target_payload.items():
        assert draft[key] == value
    for i in range(36, 55):
        assert draft[f"source_key_{i}"] == f"缓存译文 key {i}"
    for i in range(55, 99):
        assert draft[f"source_key_{i}"] == source[f"source_key_{i}"]
    assert len(_read_json(out / "translation_results.json")["results"]) == 55
    backups = list((out / "backups").rglob("zh_cn.json"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original_bytes
    assert _results(out)["draft_statuses"][0]["status"] == "merged"
    baseline = _read_json(out / TARGET_BASELINE_FILENAME)
    original_keys = baseline["targets"]["translated/examplemod/zh_cn.json"]
    assert len(original_keys) == 37
    assert set(original_keys) == set(target_payload)

    # The repeated dry-run has the exact idempotent classification: the 19
    # cached values and 37 original Chinese keys are both out of the queue.
    rc = _run_offline(report_path, out, backend, dry_run=True)
    second = capsys.readouterr().out
    assert rc == 0
    second_fields = _dry_fields(second)
    assert second_fields["Total source keys"] == "99"
    assert second_fields["Existing target keys"] == "37"
    assert second_fields["Existing English placeholder keys"] == "44"
    assert second_fields["Existing invalid target keys"] == "0"
    assert second_fields["Cached keys"] == "19"
    assert second_fields["Planned items"] == "44"
    assert second_fields["Additional preserved target-only keys"] == "1"
    assert second_fields["Final draft keys"] == "100"
    identities = _dry_batch_identities(second)
    assert len(identities) == 44
    assert all(key.split(":", 1)[1] not in {
        *[f"source_key_{i}" for i in range(55)],
        "extra_legacy",
    } for key in identities)
    assert {key.split(":", 1)[1] for key in identities} == {
        f"source_key_{i}" for i in range(55, 99)
    }


def test_successful_19_translations_keep_37_original_and_44_placeholders(
    jar_factory, tmp_path, capsys
):
    source = {f"key_{i}": f"English source text number {i} with enough length." for i in range(99)}
    target_payload = {f"key_{i}": f"原有中文 {i}" for i in range(36)}
    target_payload["extra_only"] = "源语言外的旧中文"
    jar = jar_factory(
        "nineteen.jar",
        {
            "META-INF/mods.toml": 'modId="examplemod"\n',
            "assets/examplemod/lang/en_us.json": _json_text(source),
        },
    )
    report = scan_paths([jar.parent])
    scan_dir = tmp_path / "scan"
    write_reports(report, scan_dir)
    report_path = scan_dir / "scan_report.json"
    out = tmp_path / "out"
    target = _write_target(out, target_payload)
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, limit=19)
    assert rc == 0
    assert len(backend.calls) == 19
    draft = _read_json(target)
    assert len(draft) == 100
    for i in range(36):
        assert draft[f"key_{i}"] == f"原有中文 {i}"
    assert draft["extra_only"] == "源语言外的旧中文"
    translated_keys = {call["key"] for call in backend.calls}
    assert len(translated_keys) == 19
    assert all(draft[key].startswith("[ZH_CN] ") for key in translated_keys)
    remaining_keys = set(source) - {f"key_{i}" for i in range(36)} - translated_keys
    assert len(remaining_keys) == 44
    assert all(draft[key] == source[key] for key in remaining_keys)
    backups = list((out / "backups").rglob("zh_cn.json"))
    assert len(backups) == 1

    # A follow-up dry-run must not queue any of the 37 original or 19 newly
    # translated keys; only the 44 English placeholders remain planned.
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    fields = _dry_fields(dry)
    assert fields["Existing target keys"] == "37"
    assert fields["Existing English placeholder keys"] == "44"
    assert fields["Cached keys"] == "19"
    assert fields["Planned items"] == "44"
    identities = {item.split(":", 1)[1] for item in _dry_batch_identities(dry)}
    assert identities == remaining_keys
    assert identities.isdisjoint(translated_keys)
    assert identities.isdisjoint({f"key_{i}" for i in range(36)})


# ---------------------------------------------------------------------------
# Byte stability, backup and atomic-write guarantees
# ---------------------------------------------------------------------------


def test_byte_identical_merge_does_not_rewrite_backup_or_change_mtime(
    jar_factory, tmp_path
):
    values = {"greeting": "Hello deterministic target.", "description": LONG}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    # Generate the complete deterministic draft first.
    assert run_cli(["translate", str(report_path), "--output", str(out)]) == 0
    target = _target(out)
    before_bytes = target.read_bytes()
    before_mtime = target.stat().st_mtime_ns
    backend = _RecordingBackend()
    # Force-rendering the same translation yields byte-identical merged content.
    rc = _run_offline(report_path, out, backend, force_translate=True)
    assert rc == 0
    assert len(backend.calls) == 2
    assert target.read_bytes() == before_bytes
    assert target.stat().st_mtime_ns == before_mtime
    assert not (out / "backups").exists()
    assert _results(out)["draft_statuses"] == [
        {"path": "translated/examplemod/zh_cn.json", "status": "unchanged"}
    ]


def test_changed_target_is_backed_up_and_atomically_written(jar_factory, tmp_path):
    values = {"greeting": "Hello changed target source.", "description": LONG}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _write_target(out, {"greeting": "需要更新的旧中文"})
    old_bytes = target.read_bytes()
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert target.read_bytes() != old_bytes
    backups = list((out / "backups").rglob("zh_cn.json"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == old_bytes
    relative = backups[0].relative_to(out / "backups")
    assert relative.parts[-3:] == ("translated", "examplemod", "zh_cn.json")
    status = _results(out)["draft_statuses"][0]
    assert status["status"] == "merged"
    assert status["backup_path"] == backups[0].relative_to(out).as_posix()
    # No temporary files survive an atomic replacement.
    assert not list(target.parent.glob("*.tmp"))


def test_atomic_write_failure_leaves_original_target_intact(jar_factory, tmp_path, monkeypatch):
    values = {"greeting": "Hello write failure source.", "description": LONG}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _write_target(out, {"greeting": "写失败前的旧译文"})
    old_bytes = target.read_bytes()
    from src import translation_report as report_module

    original = report_module._atomic_write_bytes
    target_resolved = target.resolve()

    def flaky(path, data):
        if Path(path).resolve() == target_resolved:
            raise OSError("simulated atomic replace failure")
        return original(path, data)

    monkeypatch.setattr(report_module, "_atomic_write_bytes", flaky)
    with pytest.raises(OSError, match="simulated atomic replace failure"):
        _run_offline(report_path, out, _RecordingBackend())
    assert target.read_bytes() == old_bytes
    assert not list(target.parent.glob("*.tmp"))
    # The old target was backed up before the attempted write; it is intact.
    backups = list((out / "backups").rglob("zh_cn.json"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == old_bytes


def test_json_style_bom_endings_indentation_and_key_order_are_preserved(
    jar_factory, tmp_path
):
    values = {"greeting": "Hello style source.", "description": LONG}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _target(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"greeting": "旧中文问候", "legacy": "旧额外项"}
    text = json.dumps(payload, ensure_ascii=False, indent=4).replace("\n", "\r\n") + "\r\n"
    old_bytes = codecs.BOM_UTF8 + text.encode("utf-8")
    target.write_bytes(old_bytes)
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    new_bytes = target.read_bytes()
    assert new_bytes.startswith(codecs.BOM_UTF8)
    decoded = new_bytes.decode("utf-8-sig")
    assert decoded.startswith("{\r\n    \"greeting\"")
    assert "\r\n    \"legacy\"" in decoded
    assert decoded.endswith("\r\n")
    assert "\n" not in decoded.replace("\r\n", "")
    draft = json.loads(decoded)
    assert list(draft) == ["greeting", "legacy", "description"]
    assert draft["greeting"] == "旧中文问候"
    assert draft["legacy"] == "旧额外项"
    assert draft["description"].startswith("[ZH_CN] ")
    backups = list((out / "backups").rglob("zh_cn.json"))
    assert backups[0].read_bytes() == old_bytes


def test_json_escaped_unicode_style_is_preserved(jar_factory, tmp_path):
    values = {"greeting": "Hello escaped style source.", "description": LONG}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _target(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw_old = (
        json.dumps(
            {"greeting": "旧中文问候", "legacy": "旧额外"},
            ensure_ascii=True,
            indent=4,
        )
        + "\n"
    )
    old_bytes = raw_old.encode("ascii")
    target.write_bytes(old_bytes)
    rc = _run_offline(report_path, out, _RecordingBackend())
    assert rc == 0
    new_bytes = target.read_bytes()
    assert new_bytes.isascii()
    decoded = json.loads(new_bytes.decode("ascii"))
    assert decoded["greeting"] == "旧中文问候"
    assert decoded["legacy"] == "旧额外"
    assert decoded["description"].startswith("[ZH_CN] ")
    assert "\\u65e7" in new_bytes.decode("ascii")
    assert list(decoded) == ["greeting", "legacy", "description"]


def test_invalid_json_string_target_survives_a_changed_merge_safely(
    jar_factory, tmp_path, capsys
):
    values = {
        "bad": "Source for an invalid surrogate target value.",
        "new": "Source for a missing key in the same file.",
    }
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    target = _target(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    old_bytes = b'{"bad": "\\ud800"}\n'
    target.write_bytes(old_bytes)
    backend = _RecordingBackend(fail_keys={"bad"})
    assert _run_offline(report_path, out, backend, dry_run=True) == 0
    dry = _dry_fields(capsys.readouterr().out)
    assert dry["Existing invalid target keys"] == "1"
    assert dry["Planned items"] == "2"
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    # bad failed and keeps its old surrogate value; new succeeded and triggered
    # a safe, atomic rewrite using JSON escapes for the unrepresentable value.
    draft = json.loads(target.read_text(encoding="utf-8"))
    assert draft["bad"] == "\ud800"
    assert draft["new"].startswith("[ZH_CN] ")
    backups = list((out / "backups").rglob("zh_cn.json"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == old_bytes


# ---------------------------------------------------------------------------
# .lang targets, multiple mods/languages and stage-4 exclusion
# ---------------------------------------------------------------------------


def test_lang_target_inheritance_and_merge_preserves_comments_extra_and_layout(
    jar_factory, tmp_path, capsys
):
    source_text = (
        "# source comment\n"
        "greeting=Hello from the lang source.\n"
        "placeholder=Hello placeholder.\n"
        "missing=Missing lang source.\n"
    )
    jar = jar_factory(
        "langmod.jar",
        {
            "META-INF/mods.toml": 'modId="langmod"\n',
            "assets/langmod/lang/en_us.lang": source_text,
        },
    )
    report = scan_paths([jar.parent])
    scan_dir = tmp_path / "scan"
    write_reports(report, scan_dir)
    report_path = scan_dir / "scan_report.json"
    out = tmp_path / "out"
    target = _target(out, "langmod", ext="lang")
    target.parent.mkdir(parents=True, exist_ok=True)
    old_text = (
        "# target comment kept\n"
        "greeting=旧中文问候\n"
        "placeholder=Hello placeholder.\n"
        "legacy=额外旧值\n"
    )
    target.write_text(old_text, encoding="utf-8")
    backend = _RecordingBackend()
    rc = _run_offline(report_path, out, backend, dry_run=True)
    dry = capsys.readouterr().out
    assert rc == 0
    fields = _dry_fields(dry)
    assert fields["Total source keys"] == "3"
    assert fields["Existing target keys"] == "2"
    assert fields["Existing English placeholder keys"] == "1"
    assert fields["Planned items"] == "2"
    assert _dry_batch_identities(dry) == [
        "langmod:placeholder",
        "langmod:missing",
    ]
    rc = _run_offline(report_path, out, backend)
    assert rc == 0
    assert [call["key"] for call in backend.calls] == ["placeholder", "missing"]
    result_text = target.read_text(encoding="utf-8")
    assert result_text.startswith("# target comment kept\n")
    lines = result_text.splitlines()
    assert lines[:4] == [
        "# target comment kept",
        "greeting=旧中文问候",
        "placeholder=[ZH_CN] Hello placeholder.",
        "legacy=额外旧值",
    ]
    assert lines[4] == "missing=[ZH_CN] Missing lang source."
    assert result_text.endswith("\n")
    assert len(lines) == 5
    backups = list((out / "backups").rglob("zh_cn.lang"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == old_text


def test_multiple_mods_and_target_languages_merge_their_own_paths(
    jar_factory, tmp_path
):
    jars = {
        "alphamod.jar": {
            "META-INF/mods.toml": 'modId="alphamod"\n',
            "assets/alphamod/lang/en_us.json": _json_text(
                {"alpha.keep": "Alpha source existing target.", "alpha.new": "Alpha source new key."}
            ),
        },
        "betamod.jar": {
            "META-INF/mods.toml": 'modId="betamod"\n',
            "assets/betamod/lang/en_us.json": _json_text(
                {"beta.keep": "Beta source existing target.", "beta.new": "Beta source new key."}
            ),
        },
    }
    _, report_path, _ = _make_scan(jar_factory, tmp_path, jars)
    out = tmp_path / "out"
    _write_target(out, {"alpha.keep": "阿尔法旧中文", "alpha.extra": "阿尔法额外"}, modid="alphamod")
    _write_target(out, {"beta.keep": "贝塔旧中文", "beta.extra": "贝塔额外"}, modid="betamod")
    de_alpha = _write_target(
        out, {"alpha.keep": "Alpha Alt Bestehend"}, modid="alphamod", language="de_de"
    )
    de_beta = _write_target(
        out, {"beta.keep": "Beta Alt Bestehend"}, modid="betamod", language="de_de"
    )
    de_alpha_before = de_alpha.read_bytes()
    de_beta_before = de_beta.read_bytes()

    assert run_cli(["translate", str(report_path), "--output", str(out)]) == 0
    alpha = _read_json(_target(out, "alphamod"))
    beta = _read_json(_target(out, "betamod"))
    assert alpha["alpha.keep"] == "阿尔法旧中文"
    assert alpha["alpha.extra"] == "阿尔法额外"
    assert alpha["alpha.new"].startswith("[ZH_CN] ")
    assert beta["beta.keep"] == "贝塔旧中文"
    assert beta["beta.extra"] == "贝塔额外"
    assert beta["beta.new"].startswith("[ZH_CN] ")
    assert de_alpha.read_bytes() == de_alpha_before
    assert de_beta.read_bytes() == de_beta_before
    zh_alpha_bytes = _target(out, "alphamod").read_bytes()
    zh_beta_bytes = _target(out, "betamod").read_bytes()
    backups = [path.relative_to(out / "backups").as_posix() for path in (out / "backups").rglob("*.json")]
    assert any(item.endswith("translated/alphamod/zh_cn.json") for item in backups)
    assert any(item.endswith("translated/betamod/zh_cn.json") for item in backups)

    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(out),
                "--target-language",
                "de_de",
            ]
        )
        == 0
    )
    alpha_de = _read_json(_target(out, "alphamod", "de_de"))
    beta_de = _read_json(_target(out, "betamod", "de_de"))
    assert alpha_de["alpha.keep"] == "Alpha Alt Bestehend"
    assert alpha_de["alpha.new"].startswith("[DE_DE] ")
    assert beta_de["beta.keep"] == "Beta Alt Bestehend"
    assert beta_de["beta.new"].startswith("[DE_DE] ")
    assert _target(out, "alphamod").read_bytes() == zh_alpha_bytes
    assert _target(out, "betamod").read_bytes() == zh_beta_bytes
    assert not (out / "translated" / "alphamod" / "zh_cn.json").samefile(
        _target(out, "alphamod", "de_de")
    )
    assert len(list((out / "backups").rglob("*.json"))) == 4


def test_stage4_pack_excludes_backups_and_keeps_merged_keys(jar_factory, tmp_path):
    values = {"kept": "Kept source value.", "new": "New source value."}
    _, report_path, _ = _single_scan(jar_factory, tmp_path, values)
    out = tmp_path / "out"
    _write_target(out, {"kept": "已有中文保留", "legacy": "旧额外中文"})
    assert run_cli(["translate", str(report_path), "--output", str(out)]) == 0
    assert list((out / "backups").rglob("zh_cn.json"))

    pack_out = tmp_path / "pack"
    assert (
        run_cli(
            [
                "pack",
                str(out),
                "--output",
                str(pack_out),
                "--pack-format",
                "15",
            ]
        )
        == 0
    )
    zip_path = pack_out / "mc-lang-pack.zip"
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
        assert not any("backup" in name.lower() for name in names)
        assert not any(name.endswith("translation_results.json") for name in names)
        assert not any(name.endswith(".tmp") for name in names)
        lang_name = next(name for name in names if name.endswith("/zh_cn.json"))
        packed = json.loads(archive.read(lang_name).decode("utf-8"))
    # Stage 4 validates result keys against the original source JAR, so the
    # target-only legacy key stays in the merged draft but is not invented as
    # a source-key success in the pack.
    assert packed == {
        "kept": "已有中文保留",
        "new": "[ZH_CN] New source value.",
    }
    assert _read_json(_target(out))["legacy"] == "旧额外中文"
    if (pack_out / "pack_failures.json").exists():
        assert not any(
            item.get("error_code") == "unknown_key"
            for item in _read_json(pack_out / "pack_failures.json").get("items", [])
        )
    assert any("backups" in path.as_posix() for path in out.rglob("zh_cn.json") if path.is_file())
