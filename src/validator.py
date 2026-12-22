"""Validation for one source/translated string pair.

Validation never raises for ordinary bad translations; it returns a dict with
the fixed shape ``{"passed": bool, "errors": [...], "warnings": [...]}`` so the
caller can mark that item failed and continue with other keys.

The specification's warning-code list has no separate code for changed
placeholder order.  In non-strict mode this implementation records the order
change as a warning using the existing ``placeholder_count_mismatch`` code and
explains "order changed" in the message; ``--strict-placeholders`` promotes the
same issue to an error.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Iterable

from .translator import target_marker


# %% is consumed so literal percent pairs do not masquerade as placeholders.
PLACEHOLDER_PATTERN = re.compile(
    r"%%|%(?:\d+\$)?[sdf](?:\d+)?|\$\{[A-Za-z_][A-Za-z0-9_.-]*\}|\{\d+\}"
)
COLOR_CODE_PATTERN = re.compile(r"§[^\r\n]")
LINE_BREAK_PATTERN = re.compile(r"\r\n|\r|\n")

ERROR_CODES = frozenset(
    {
        "empty_translation",
        "placeholder_missing",
        "placeholder_count_mismatch",
        "color_code_missing",
        "escape_sequence_mismatch",
        "invalid_json_string",
        "unexpected_line_break",
    }
)
WARNING_CODES = frozenset(
    {
        "translation_too_long",
        "translation_too_short",
        "untranslated_text",
        "duplicate_translation",
    }
)


def _issue(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def extract_placeholders(text: str) -> list[str]:
    """Return placeholder tokens in source order, ignoring literal ``%%``."""

    return [
        match.group(0)
        for match in PLACEHOLDER_PATTERN.finditer(text)
        if match.group(0) != "%%"
    ]


def extract_color_codes(text: str) -> list[str]:
    """Return Minecraft § formatting codes in source order."""

    return COLOR_CODE_PATTERN.findall(text)


def _ordered_unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _validate_placeholders(
    source_text: str,
    translated_text: str,
    strict_placeholders: bool,
    errors: list[dict[str, str]],
    warnings: list[dict[str, str]],
) -> None:
    source_placeholders = extract_placeholders(source_text)
    translated_placeholders = extract_placeholders(translated_text)
    source_counts = Counter(source_placeholders)
    translated_counts = Counter(translated_placeholders)

    for token in _ordered_unique(source_placeholders):
        if translated_counts[token] == 0:
            errors.append(
                _issue(
                    "placeholder_missing",
                    f"source contains {token} but translated text does not",
                )
            )
        elif translated_counts[token] != source_counts[token]:
            errors.append(
                _issue(
                    "placeholder_count_mismatch",
                    f"source contains {source_counts[token]} occurrence(s) of "
                    f"{token} but translated text contains {translated_counts[token]}",
                )
            )

    for token in _ordered_unique(translated_placeholders):
        if token not in source_counts:
            errors.append(
                _issue(
                    "placeholder_count_mismatch",
                    f"translated text contains unexpected placeholder {token}",
                )
            )

    # Order only matters when the multiset of placeholders is identical.
    if source_counts == translated_counts and source_placeholders != translated_placeholders:
        issue = _issue(
            "placeholder_count_mismatch",
            "placeholder order changed: source "
            f"{source_placeholders!r} -> translated {translated_placeholders!r}",
        )
        if strict_placeholders:
            errors.append(issue)
        else:
            warnings.append(issue)


def _validate_colors(
    source_text: str, translated_text: str, errors: list[dict[str, str]]
) -> None:
    source_colors = extract_color_codes(source_text)
    translated_colors = extract_color_codes(translated_text)
    source_counts = Counter(source_colors)
    translated_counts = Counter(translated_colors)

    for code in _ordered_unique(source_colors):
        if translated_counts[code] < source_counts[code]:
            errors.append(
                _issue(
                    "color_code_missing",
                    f"source contains {source_counts[code]} occurrence(s) of "
                    f"{code} but translated text contains {translated_counts[code]}",
                )
            )
        elif translated_counts[code] > source_counts[code]:
            errors.append(
                _issue(
                    "color_code_missing",
                    f"translated text contains extra occurrences of color code {code}",
                )
            )

    for code in _ordered_unique(translated_colors):
        if code not in source_counts:
            errors.append(
                _issue(
                    "color_code_missing",
                    f"translated text contains unexpected color code {code}",
                )
            )


def _validate_escapes(
    source_text: str,
    translated_text: str,
    format_name: str,
    errors: list[dict[str, str]],
) -> None:
    source_breaks = LINE_BREAK_PATTERN.findall(source_text)
    translated_breaks = LINE_BREAK_PATTERN.findall(translated_text)
    if translated_breaks and not source_breaks:
        errors.append(
            _issue(
                "unexpected_line_break",
                "source contains no line break but translated text contains one",
            )
        )
    elif source_breaks != translated_breaks:
        errors.append(
            _issue(
                "escape_sequence_mismatch",
                "line break sequences differ between source and translated text",
            )
        )

    for character, label in (
        ("\t", "tab"),
        ("\\", "backslash"),
        ('"', "double quote"),
    ):
        if source_text.count(character) != translated_text.count(character):
            errors.append(
                _issue(
                    "escape_sequence_mismatch",
                    f"{label} count differs between source and translated text",
                )
            )

    json_valid = True
    if format_name == "json":
        try:
            encoded = json.dumps(translated_text, ensure_ascii=False)
            if json.loads(encoded) != translated_text:
                raise ValueError("JSON round-trip changed the string")
        except (
            TypeError,
            ValueError,
            UnicodeEncodeError,
            json.JSONDecodeError,
        ):
            json_valid = False
    # Even a .lang value is eventually written to UTF-8 reports/cache; lone
    # surrogates from a backend must never escape into those writers.
    try:
        translated_text.encode("utf-8")
    except UnicodeEncodeError:
        json_valid = False
    if not json_valid:
        errors.append(
            _issue(
                "invalid_json_string",
                "translated text cannot be represented as a valid JSON string",
            )
        )


def validate_translation(
    source_text: str,
    translated_text: str | None,
    *,
    format: str = "json",
    strict_placeholders: bool = False,
    target_language: str | None = None,
) -> dict[str, Any]:
    """Validate one translation and return the fixed validation mapping.

    ``format`` defaults to ``"json"`` so direct two-argument calls still run
    the JSON-string validity check.  ``target_language`` is optional and only
    used to decide whether identical source/translation already carries a
    Mock-style target marker.
    """

    if not isinstance(source_text, str):
        raise TypeError("source_text must be a string")

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    format_name = (format or "").strip().lower()

    if not isinstance(translated_text, str) or not translated_text.strip():
        errors.append(
            _issue(
                "empty_translation",
                "translated text is empty or contains only whitespace",
            )
        )
        return {"passed": False, "errors": errors, "warnings": warnings}

    _validate_placeholders(
        source_text, translated_text, strict_placeholders, errors, warnings
    )
    _validate_colors(source_text, translated_text, errors)
    _validate_escapes(source_text, translated_text, format_name, errors)

    source_length = len(source_text)
    translated_length = len(translated_text)
    if source_length > 0:
        if translated_length > source_length * 3:
            warnings.append(
                _issue(
                    "translation_too_long",
                    "translated text is much longer than source",
                )
            )
        if translated_length < source_length * 0.1:
            warnings.append(
                _issue(
                    "translation_too_short",
                    "translated text is much shorter than source",
                )
            )

    if translated_text == source_text:
        has_target_marker = False
        if target_language:
            has_target_marker = target_marker(target_language).strip() in translated_text
        if not has_target_marker:
            warnings.append(
                _issue(
                    "untranslated_text",
                    "translated text is identical to source and has no target-language marker",
                )
            )

    return {
        "passed": not errors,
        "errors": errors,
        "warnings": warnings,
    }


def apply_duplicate_translation_warnings(results: list[dict[str, Any]]) -> None:
    """Warn when different source texts collapse to the same translated text.

    Identical source strings naturally map to identical Mock output and are
    not treated as suspicious duplicates.
    """

    groups: dict[str, list[dict[str, Any]]] = {}
    for result in results:
        if result.get("status") not in {"translated", "cached"}:
            continue
        translated = result.get("translated_text")
        if isinstance(translated, str) and translated:
            groups.setdefault(translated, []).append(result)

    for group in groups.values():
        if len(group) < 2:
            continue
        source_set = {
            item.get("source_text")
            for item in group
            if isinstance(item.get("source_text"), str)
        }
        if len(source_set) < 2:
            continue
        for duplicate in group[1:]:
            validation = duplicate.get("validation")
            if not isinstance(validation, dict):
                continue
            warnings = validation.setdefault("warnings", [])
            if not any(
                isinstance(warning, dict)
                and warning.get("code") == "duplicate_translation"
                for warning in warnings
            ):
                warnings.append(
                    _issue(
                        "duplicate_translation",
                        "translated text duplicates another item's translation",
                    )
                )


class TranslationValidator:
    """Small stateful wrapper around :func:`validate_translation`."""

    def __init__(
        self,
        *,
        format: str = "json",
        strict_placeholders: bool = False,
    ) -> None:
        self.format = format
        self.strict_placeholders = strict_placeholders

    def validate(
        self,
        source_text: str,
        translated_text: str | None,
        *,
        format: str | None = None,
        strict_placeholders: bool | None = None,
        target_language: str | None = None,
    ) -> dict[str, Any]:
        return validate_translation(
            source_text,
            translated_text,
            format=self.format if format is None else format,
            strict_placeholders=(
                self.strict_placeholders
                if strict_placeholders is None
                else strict_placeholders
            ),
            target_language=target_language,
        )


__all__ = [
    "COLOR_CODE_PATTERN",
    "ERROR_CODES",
    "LINE_BREAK_PATTERN",
    "PLACEHOLDER_PATTERN",
    "WARNING_CODES",
    "TranslationValidator",
    "apply_duplicate_translation_warnings",
    "extract_color_codes",
    "extract_placeholders",
    "validate_translation",
]
