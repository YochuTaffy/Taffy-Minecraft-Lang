"""Merge language keys and recommend a source language for each modid.

Two rules that look similar are intentionally kept separate here:

* primary-file selection picks a file for display / path-priority tie-breaks;
* coverage merging always walks all eligible files in ascending JAR-internal
  path order and lets the later file win on duplicate keys.

Neither rule changes the original files; this module only works on in-memory
records produced by :mod:`src.lang_parser`.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from .lang_parser import ParsedLanguageFile


PATH_PRIORITY: dict[str, int] = {
    "standard": 0,
    "data_path": 1,
    "custom": 2,
    "inferred_path": 3,
}

# The specification only needs JSON before .lang inside one path tier.
# Unsupported .properties is placed last so it is never preferred over a
# usable JSON/.lang file in the same directory.
FORMAT_PRIORITY: dict[str, int] = {
    "json": 0,
    "lang": 1,
    "properties": 2,
}


@dataclass
class LanguageAnalysis:
    """Coverage, recommendation and primary-file information for one scan."""

    coverage: dict[str, list[dict[str, Any]]]
    recommended: dict[str, dict[str, Any]]
    primary_files: dict[str, dict[str, dict[str, Any]]]


@dataclass
class _Candidate:
    language: str
    coverage: float
    non_empty_count: int
    file_count: int
    total_file_count: int
    path_priority: int
    lowest_confidence: float
    parse_error_count: int
    primary_path: str
    primary_jar: str

    def public(self, is_recommended: bool) -> dict[str, Any]:
        return {
            "language": self.language,
            "coverage": self.coverage,
            "non_empty_count": self.non_empty_count,
            "file_count": self.file_count,
            "total_file_count": self.total_file_count,
            "is_recommended": is_recommended,
        }


def primary_sort_key(record: Mapping[str, Any]) -> tuple[int, int, str, str]:
    """Return the ascending sort key for primary-file selection.

    Path tier comes first (standard, data, custom assets, inferred top-level);
    within one tier JSON wins over .lang, then the JAR-internal path ascending.
    The JAR path is only a final deterministic guard for the same internal path
    appearing in two JARs that share a modid.
    """

    return (
        PATH_PRIORITY.get(str(record.get("path_type")), 99),
        FORMAT_PRIORITY.get(str(record.get("format")), 99),
        str(record.get("path", "")),
        str(record.get("jar", "")),
    )


def select_primary_file(
    language_files: Iterable[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Select the main file from a group sharing one modid and language code.

    The sort order is *not* the coverage merge order.  Callers should pass all
    language-file records for one ``(modid, language)`` pair.  An empty input
    yields ``None``.
    """

    files = list(language_files)
    if not files:
        return None
    return min(files, key=primary_sort_key)


def _rank_key(candidate: _Candidate) -> tuple[Any, ...]:
    return (
        -candidate.coverage,
        -candidate.non_empty_count,
        candidate.path_priority,
        -candidate.lowest_confidence,
        candidate.parse_error_count,
        candidate.primary_path,
        candidate.language,
    )


def _reason_for(winner: _Candidate, runner: _Candidate | None) -> str:
    """Describe the first ranking criterion that distinguishes the winner."""

    if runner is None:
        return "highest coverage"
    if winner.coverage != runner.coverage:
        return "highest coverage"
    if winner.non_empty_count != runner.non_empty_count:
        return "tie-break: non_empty_count"
    if winner.path_priority != runner.path_priority:
        return "tie-break: path_priority"
    if winner.lowest_confidence != runner.lowest_confidence:
        return "tie-break: encoding_confidence"
    if winner.parse_error_count != runner.parse_error_count:
        return "tie-break: parse_errors"
    if winner.primary_path != runner.primary_path:
        return "tie-break: file_path"
    # Distinct language codes normally cannot share a primary file path, so
    # this is only a defensive fallback for synthetic/unusual inputs.
    return "highest coverage"


def analyze_language_files(
    parsed_files: Sequence[ParsedLanguageFile],
) -> LanguageAnalysis:
    """Compute per-modid coverage, recommendations and primary file choices."""

    grouped: dict[tuple[str, str], list[ParsedLanguageFile]] = defaultdict(list)
    for parsed in parsed_files:
        record = parsed.record
        grouped[(record["modid"], record["language"])].append(parsed)

    modids = sorted({modid for modid, _language in grouped})
    coverage: dict[str, list[dict[str, Any]]] = {}
    recommended: dict[str, dict[str, Any]] = {}
    primary_files: dict[str, dict[str, dict[str, Any]]] = {}

    for modid in modids:
        languages = sorted(language for m, language in grouped if m == modid)
        primary_for_mod: dict[str, dict[str, Any]] = {}
        candidates: list[_Candidate] = []
        union_keys: set[str] = set()

        for language in languages:
            group = grouped[(modid, language)]
            all_records = [parsed.record for parsed in group]

            primary = select_primary_file(all_records)
            assert primary is not None  # every group has at least one file
            primary_for_mod[language] = dict(primary)

            eligible = [
                parsed
                for parsed in group
                if parsed.coverage_eligible and parsed.key_states is not None
            ]

            # Coverage merge: pure JAR-internal path ascending, later file wins.
            # This direction is independent from primary-file selection.
            merged_states: dict[str, bool] = {}
            for parsed in sorted(
                eligible,
                key=lambda item: (
                    item.record["path"],
                    item.record["jar"],
                ),
            ):
                assert parsed.key_states is not None
                merged_states.update(parsed.key_states)

            union_keys.update(merged_states.keys())
            non_empty_count = sum(1 for value in merged_states.values() if value)

            confidence_values = [
                float(parsed.record["encoding_confidence"])
                for parsed in eligible
                if parsed.record["encoding_confidence"] is not None
            ]
            lowest_confidence = min(confidence_values) if confidence_values else 0.0
            error_count = sum(
                len(parsed.record["parse_errors"]) for parsed in eligible
            )

            candidates.append(
                _Candidate(
                    language=language,
                    coverage=0.0,  # filled after the shared union is known
                    non_empty_count=non_empty_count,
                    file_count=len(eligible),
                    total_file_count=len(group),
                    path_priority=PATH_PRIORITY.get(primary["path_type"], 99),
                    lowest_confidence=lowest_confidence,
                    parse_error_count=error_count,
                    primary_path=primary["path"],
                    primary_jar=primary["jar"],
                )
            )

        union_size = len(union_keys)
        for candidate in candidates:
            candidate.coverage = (
                candidate.non_empty_count / union_size if union_size else 0.0
            )

        ranked = sorted(candidates, key=_rank_key)
        has_valid_language = union_size > 0

        coverage[modid] = [
            candidate.public(is_recommended=(has_valid_language and index == 0))
            for index, candidate in enumerate(ranked)
        ]
        primary_files[modid] = primary_for_mod

        if not has_valid_language or not ranked:
            recommended[modid] = {
                "language": None,
                "coverage": 0.0,
                "non_empty_count": 0,
                "reason": "no_valid_language",
            }
        else:
            winner = ranked[0]
            runner = ranked[1] if len(ranked) > 1 else None
            recommended[modid] = {
                "language": winner.language,
                "coverage": winner.coverage,
                "non_empty_count": winner.non_empty_count,
                "reason": _reason_for(winner, runner),
            }

    return LanguageAnalysis(
        coverage=coverage,
        recommended=recommended,
        primary_files=primary_files,
    )


def build_coverage_and_recommendations(
    parsed_files: Sequence[ParsedLanguageFile],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Convenience wrapper returning only the two JSON report mappings."""

    analysis = analyze_language_files(parsed_files)
    return analysis.coverage, analysis.recommended
