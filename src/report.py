"""Build the fixed-schema JSON report and the human-readable Markdown summary."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Sequence

from .language_selector import LanguageAnalysis, select_primary_file


def _low_confidence_encodings(
    language_files: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Project low-confidence charset-normalizer results without re-rounding."""

    low: list[dict[str, Any]] = []
    for record in language_files:
        confidence = record.get("encoding_confidence")
        if (
            record.get("format") == "lang"
            and record.get("encoding") is not None
            and confidence is not None
            and confidence < 0.5
        ):
            # Reuse the exact value object stored in language_files so both
            # report locations compare and serialise identically.
            low.append(
                {
                    "jar": record["jar"],
                    "path": record["path"],
                    "encoding": record["encoding"],
                    "encoding_confidence": confidence,
                }
            )
    return low


def _duplicate_modids(jars: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for jar in jars:
        modid = jar.get("modid")
        if modid is not None:
            grouped[modid].append(jar["path"])

    duplicates: list[dict[str, Any]] = []
    for modid in sorted(grouped):
        paths = sorted(set(grouped[modid]))
        if len(paths) > 1:
            duplicates.append(
                {
                    "modid": modid,
                    "jar_paths": paths,
                    "status": "duplicate_modid",
                }
            )
    return duplicates


def build_report(
    jars: Iterable[dict[str, Any]],
    language_files: Iterable[Any],
    analysis: LanguageAnalysis,
) -> dict[str, Any]:
    """Assemble a report with exactly the fixed top-level and nested fields.

    ``language_files`` may contain :class:`ParsedLanguageFile` objects or plain
    report dictionaries.  Everything is sorted deterministically; the original
    JAR files are never opened here.
    """

    jar_records = sorted((dict(jar) for jar in jars), key=lambda item: item["path"])

    records: list[dict[str, Any]] = []
    for item in language_files:
        if hasattr(item, "record"):
            records.append(item.record)
        else:
            records.append(item)
    records.sort(key=lambda item: (item["jar"], item["path"]))

    # Detach the mappings from the scanner's working objects and fix key order.
    coverage = {modid: analysis.coverage[modid] for modid in sorted(analysis.coverage)}
    recommended = {
        modid: analysis.recommended[modid]
        for modid in sorted(analysis.recommended)
    }
    duplicates = _duplicate_modids(jar_records)
    failed_jars = [
        {"path": jar["path"], "error": jar["error"]}
        for jar in jar_records
        if jar.get("status") == "failed"
    ]
    low_confidence = _low_confidence_encodings(records)

    summary = {
        "jar_count": len(jar_records),
        "language_file_count": len(records),
        "failed_jar_count": len(failed_jars),
        "needs_review_count": sum(
            1 for record in records if record.get("status") == "needs_review"
        ),
    }

    return {
        "jars": jar_records,
        "language_files": records,
        "modid_language_coverage": coverage,
        "recommended_source_language": recommended,
        "duplicate_modids": duplicates,
        "failed_jars": failed_jars,
        "low_confidence_encodings": low_confidence,
        "summary": summary,
    }


def _percent(value: float) -> str:
    return f"{value:.0%}"


def _render_primary_files(
    language_files: Sequence[dict[str, Any]],
) -> list[str]:
    lines = ["## Primary Files"]
    if not language_files:
        return lines + ["", "无"]

    grouped: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for record in language_files:
        grouped[record["modid"]][record["language"]].append(record)

    for modid in sorted(grouped):
        for language in sorted(grouped[modid]):
            primary = select_primary_file(grouped[modid][language])
            if primary is not None:
                lines.append(
                    f"- {modid} / {language}: {primary['jar']} :: {primary['path']}"
                )
    return lines


def render_summary(
    report: dict[str, Any],
    *,
    warnings: Sequence[str] | None = None,
) -> str:
    """Render scan_summary.md with all template fields and optional extras."""

    summary = report["summary"]
    failed_jars = report["failed_jars"]

    sections: list[str] = ["# Scan Summary"]

    overview = [
        "## Overview",
        f"- JARs scanned: {summary['jar_count']}",
        f"- Successful JARs: {summary['jar_count'] - summary['failed_jar_count']}",
        f"- Failed JARs: {summary['failed_jar_count']}",
        f"- Language files: {summary['language_file_count']}",
        f"- Duplicate modids: {len(report['duplicate_modids'])}",
        f"- Files needing review: {summary['needs_review_count']}",
    ]
    if summary["jar_count"] == 0:
        overview.extend(["", "未找到 JAR"])
    sections.append("\n".join(overview))

    low_lines = ["## Low Confidence Encodings"]
    low_confidence = report["low_confidence_encodings"]
    if not low_confidence:
        low_lines.extend(["", "无"])
    else:
        for item in low_confidence:
            low_lines.append(f"- {item['jar']} :: {item['path']}")
            low_lines.append(f"  - encoding: {item['encoding']}")
            low_lines.append(f"  - confidence: {item['encoding_confidence']}")
    sections.append("\n".join(low_lines))

    per_mod = ["## Per Mod"]
    recommended = report["recommended_source_language"]
    coverage = report["modid_language_coverage"]
    if not recommended:
        per_mod.extend(["", "无"])
    else:
        for modid in sorted(recommended):
            rec = recommended[modid]
            candidates = coverage.get(modid, [])
            per_mod.extend(
                [
                    "",
                    f"### {modid}",
                    f"- Recommended source language: {rec['language'] if rec['language'] is not None else '无'}",
                    f"- Coverage: {_percent(rec['coverage'])}",
                    f"- Non-empty keys: {rec['non_empty_count']}",
                    f"- Language files: {sum(c['total_file_count'] for c in candidates)}",
                    "- Candidates:",
                ]
            )
            if not candidates:
                per_mod.append("  - 无")
            else:
                for candidate in candidates:
                    per_mod.append(
                        f"  - {candidate['language']}: {_percent(candidate['coverage'])}"
                    )
    sections.append("\n".join(per_mod))

    error_lines = ["## Errors"]
    if not failed_jars:
        error_lines.extend(["", "无"])
    else:
        for jar in failed_jars:
            error_lines.append(f"- {jar['path']}: {jar['error']}")
    sections.append("\n".join(error_lines))

    sections.append("\n".join(_render_primary_files(report["language_files"])))

    if warnings:
        warning_lines = ["## Scan Warnings"]
        warning_lines.extend(f"- {warning}" for warning in warnings)
        sections.append("\n".join(warning_lines))

    return "\n\n".join(sections) + "\n"


def write_reports(
    report: dict[str, Any],
    output_dir: str | Path,
    *,
    warnings: Sequence[str] | None = None,
) -> tuple[Path, Path]:
    """Create *output_dir* if needed and overwrite only the two report files."""

    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    json_path = output_path / "scan_report.json"
    summary_path = output_path / "scan_summary.md"

    json_text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    summary_text = render_summary(report, warnings=warnings)

    json_path.write_text(json_text, encoding="utf-8", newline="\n")
    summary_path.write_text(summary_text, encoding="utf-8", newline="\n")
    return json_path, summary_path
