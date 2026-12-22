"""Parse individual Minecraft language files without touching the filesystem.

The public entry point is :func:`parse_language_bytes`.  It turns raw JAR
entry bytes into a report record plus the small amount of internal state that
the coverage selector needs.  Nothing in this module writes or decodes files
outside of memory.
"""

from __future__ import annotations

import codecs
import json
from dataclasses import dataclass
from typing import Any

import charset_normalizer


class _JsonObject(list):
    """Marker for a JSON object so duplicate keys survive ``object_pairs_hook``."""


@dataclass
class ParsedLanguageFile:
    """A language-file report record and its internal coverage information.

    ``key_states`` maps each recognized key to whether its final value is a
    non-empty string.  ``True`` means usable translated text, ``False`` means
    an empty value (empty/whitespace string or JSON null).  It is ``None`` for
    files that must be excluded from coverage.
    """

    record: dict[str, Any]
    key_states: dict[str, bool] | None = None
    coverage_eligible: bool = False


def _make_record(
    *,
    jar: str,
    path: str,
    modid: str,
    path_type: str,
    language: str,
    fmt: str,
) -> dict[str, Any]:
    """Create a language_files entry with every fixed schema field present."""

    return {
        "jar": jar,
        "path": path,
        "modid": modid,
        "path_type": path_type,
        "language": language,
        "format": fmt,
        "encoding": None,
        "encoding_confidence": None,
        "key_count": 0,
        "non_empty_count": 0,
        "empty_count": 0,
        "duplicate_keys": [],
        "invalid_values": [],
        "parse_errors": [],
        "status": "ok",
    }


def _json_type_name(value: Any) -> str:
    """Return the Python type name used by the report's ``actual_type`` field."""

    return type(value).__name__


def _collapse_json_objects(value: Any) -> Any:
    """Convert marked raw JSON objects into normal dicts (last duplicate wins)."""

    if isinstance(value, _JsonObject):
        collapsed: dict[str, Any] = {}
        for key, child in value:
            collapsed[key] = _collapse_json_objects(child)
        return collapsed
    if isinstance(value, list):
        return [_collapse_json_objects(child) for child in value]
    return value


def _collect_duplicate_keys(
    value: Any,
    prefix: str,
    duplicates: list[str],
    seen: set[tuple[Any, ...]],
    location: tuple[Any, ...] = (),
) -> None:
    """Walk raw JSON and record unique paths whose object contains duplicate keys.

    Top-level duplicates use the key name (``"a"``); nested objects use dot
    paths (``"a.b"``) and objects inside arrays use bracket indices
    (``"a[0].b"``).  Each duplicated *location* is listed once, in first-seen
    order.  Unescaped dot/bracket notation can render two distinct locations
    identically when a key name itself contains those separators; both
    locations are retained in that case rather than silently dropping one.
    """

    if isinstance(value, _JsonObject):
        local_seen: set[str] = set()
        for key, child in value:
            path = f"{prefix}.{key}" if prefix else key
            child_location = location + (("key", key),)
            if key in local_seen:
                if child_location not in seen:
                    seen.add(child_location)
                    duplicates.append(path)
            else:
                local_seen.add(key)
            _collect_duplicate_keys(child, path, duplicates, seen, child_location)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            path = f"{prefix}[{index}]" if prefix else f"[{index}]"
            child_location = location + (("index", index),)
            _collect_duplicate_keys(child, path, duplicates, seen, child_location)


def _reject_json_constant(token: str) -> None:
    """Reject Python's non-standard NaN/Infinity extensions as JSON syntax errors."""

    raise ValueError(f"invalid JSON constant: {token}")


def _parse_json(
    data: bytes,
    *,
    jar: str,
    path: str,
    modid: str,
    path_type: str,
    language: str,
) -> ParsedLanguageFile:
    record = _make_record(
        jar=jar,
        path=path,
        modid=modid,
        path_type=path_type,
        language=language,
        fmt="json",
    )

    # JSON deliberately never goes through charset-normalizer.
    if data.startswith(codecs.BOM_UTF8):
        encoding = "utf-8-sig"
    else:
        encoding = "utf-8"

    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        record["parse_errors"] = [
            {"type": "encoding_error", "message": "not valid utf-8"}
        ]
        record["status"] = "failed"
        return ParsedLanguageFile(record)

    record["encoding"] = encoding
    record["encoding_confidence"] = 1.0

    try:
        raw = json.loads(
            text,
            object_pairs_hook=_JsonObject,
            parse_constant=_reject_json_constant,
        )
    except json.JSONDecodeError as exc:
        record["parse_errors"] = [
            {
                "type": "json_decode_error",
                "message": exc.msg,
                "line": exc.lineno,
                "column": exc.colno,
            }
        ]
        record["status"] = "failed"
        return ParsedLanguageFile(record)
    except (ValueError, RecursionError) as exc:
        record["parse_errors"] = [
            {
                "type": "json_decode_error",
                "message": str(exc),
                "line": 1,
                "column": 1,
            }
        ]
        record["status"] = "failed"
        return ParsedLanguageFile(record)

    if not isinstance(raw, _JsonObject):
        record["parse_errors"] = [
            {
                "type": "json_decode_error",
                "message": "top-level JSON value must be an object",
                "line": 1,
                "column": 1,
            }
        ]
        record["status"] = "failed"
        return ParsedLanguageFile(record)

    duplicate_keys: list[str] = []
    _collect_duplicate_keys(raw, "", duplicate_keys, set())
    final = _collapse_json_objects(raw)

    key_states: dict[str, bool] = {}
    non_empty_count = 0
    empty_count = 0
    invalid_values: list[dict[str, str]] = []
    has_nested = False
    nested_key_count = 0

    for key, value in final.items():
        if isinstance(value, str):
            is_non_empty = bool(value.strip())
            key_states[key] = is_non_empty
            if is_non_empty:
                non_empty_count += 1
            else:
                empty_count += 1
        elif value is None:
            # JSON null is explicitly defined as an empty value, not as an
            # invalid non-string scalar.
            key_states[key] = False
            empty_count += 1
        elif isinstance(value, (dict, list)):
            has_nested = True
            nested_key_count += 1
            # Objects and arrays are also non-string values.  Record them in
            # invalid_values while the dedicated nested_structure error below
            # carries the structural information.
            invalid_values.append({"key": key, "actual_type": _json_type_name(value)})
        else:
            # int, float, bool, ...
            invalid_values.append({"key": key, "actual_type": _json_type_name(value)})

    parse_errors: list[dict[str, Any]] = [
        {"type": "invalid_value", "key": item["key"], "actual_type": item["actual_type"]}
        for item in invalid_values
    ]
    if has_nested:
        parse_errors.append(
            {"type": "nested_structure", "top_level_keys": list(final.keys())}
        )

    if has_nested:
        status = "non_standard_nested"
    elif invalid_values:
        status = "invalid_value"
    elif duplicate_keys:
        status = "ok_with_warnings"
    else:
        status = "ok"

    # Top-level object/array keys count as keys for a nested file, while
    # scalar invalid values (numbers, booleans, ...) never count.  In a normal
    # non-nested file this is simply all strings and nulls.
    record["key_count"] = len(key_states) + nested_key_count
    record["non_empty_count"] = non_empty_count
    record["empty_count"] = empty_count
    record["duplicate_keys"] = duplicate_keys
    record["invalid_values"] = invalid_values
    record["parse_errors"] = parse_errors
    record["status"] = status

    eligible = status in ("ok", "ok_with_warnings")
    return ParsedLanguageFile(
        record,
        key_states=key_states if eligible else None,
        coverage_eligible=eligible,
    )


def _best_charset_match(data: bytes) -> Any:
    """Run charset-normalizer defensively and return its best match or None."""

    try:
        matches = charset_normalizer.from_bytes(data)
    except Exception:
        return None
    if matches is None:
        return None
    best_method = getattr(matches, "best", None)
    if callable(best_method):
        try:
            return best_method()
        except Exception:
            return None
    # Useful for very small test doubles and still harmless for real objects.
    if hasattr(matches, "encoding"):
        return matches
    return None


def _normalise_codec_name(name: str) -> str:
    """Use the canonical lowercase Python codec name when it is known."""

    try:
        return codecs.lookup(name).name.lower()
    except LookupError:
        return name.lower()


def _decode_lang(data: bytes) -> tuple[str, str, float] | None:
    """Decode .lang bytes, preferring UTF-8/UTF-8 BOM and then charset-normalizer."""

    if data.startswith(codecs.BOM_UTF8):
        try:
            return data.decode("utf-8-sig"), "utf-8-sig", 1.0
        except UnicodeDecodeError:
            pass
    else:
        try:
            return data.decode("utf-8"), "utf-8", 1.0
        except UnicodeDecodeError:
            pass

    best = _best_charset_match(data)
    if best is None:
        return None

    raw_encoding = getattr(best, "encoding", None)
    if not isinstance(raw_encoding, str) or not raw_encoding.strip():
        return None

    try:
        confidence = float(best.percent_coherence) / 100.0
    except (AttributeError, TypeError, ValueError):
        return None

    normalized_encoding = _normalise_codec_name(raw_encoding)
    try:
        text = data.decode(normalized_encoding)
    except (LookupError, UnicodeDecodeError):
        # A detector result that cannot actually decode the bytes is not a
        # usable encoding determination for this stage.
        return None

    return text, normalized_encoding, confidence


def _parse_lang(
    data: bytes,
    *,
    jar: str,
    path: str,
    modid: str,
    path_type: str,
    language: str,
) -> ParsedLanguageFile:
    record = _make_record(
        jar=jar,
        path=path,
        modid=modid,
        path_type=path_type,
        language=language,
        fmt="lang",
    )

    decoded = _decode_lang(data)
    if decoded is None:
        record["parse_errors"] = [
            {"type": "encoding_error", "message": "encoding not determined"}
        ]
        record["status"] = "needs_review"
        return ParsedLanguageFile(record)

    text, encoding, confidence = decoded
    record["encoding"] = encoding
    record["encoding_confidence"] = confidence

    lines = text.splitlines()

    # #PARSE_ESCAPES changes the separator semantics of the whole file.  Only
    # a line that equals the directive after removing leading whitespace
    # counts; trailing whitespace or inline commentary makes it an ordinary
    # comment.  Splitlines() has already removed CR/LF from each line.
    directive: tuple[int, str] | None = None
    for line_number, raw_line in enumerate(lines, start=1):
        if raw_line.lstrip() == "#PARSE_ESCAPES":
            directive = (line_number, raw_line)
            break

    if directive is not None:
        line_number, raw_line = directive
        record["parse_errors"] = [
            {
                "type": "lang_parse_error",
                "line": line_number,
                "content": raw_line,
            }
        ]
        record["status"] = "needs_review"
        return ParsedLanguageFile(record)

    values: dict[str, bool] = {}
    duplicate_keys: list[str] = []
    duplicate_seen: set[str] = set()
    parse_errors: list[dict[str, Any]] = []

    for line_number, raw_line in enumerate(lines, start=1):
        if not raw_line.strip():
            continue
        if raw_line.lstrip().startswith("#"):
            continue
        if "=" not in raw_line:
            # Plain .lang is deliberately limited to '='.  Lines without an
            # equals sign (URLs, "foo: bar", unsupported "!" comments, ...)
            # are silently ignored rather than reported as parse errors.
            continue

        key, value = raw_line.split("=", 1)
        if not key.strip():
            parse_errors.append(
                {
                    "type": "lang_parse_error",
                    "line": line_number,
                    "content": raw_line,
                }
            )
            continue

        if key in values and key not in duplicate_seen:
            duplicate_seen.add(key)
            duplicate_keys.append(key)
        # The last occurrence wins, matching json.loads' duplicate-key rule.
        values[key] = bool(value.strip())

    key_count = len(values)
    non_empty_count = sum(1 for non_empty in values.values() if non_empty)
    empty_count = key_count - non_empty_count
    has_warnings = bool(parse_errors or duplicate_keys)

    record["key_count"] = key_count
    record["non_empty_count"] = non_empty_count
    record["empty_count"] = empty_count
    record["duplicate_keys"] = duplicate_keys
    record["parse_errors"] = parse_errors
    record["status"] = "ok_with_warnings" if has_warnings else "ok"

    return ParsedLanguageFile(record, key_states=values, coverage_eligible=True)


def _unsupported_properties(
    *,
    jar: str,
    path: str,
    modid: str,
    path_type: str,
    language: str,
) -> ParsedLanguageFile:
    record = _make_record(
        jar=jar,
        path=path,
        modid=modid,
        path_type=path_type,
        language=language,
        fmt="properties",
    )
    record["status"] = "unsupported"
    return ParsedLanguageFile(record)


def parse_language_bytes(
    data: bytes,
    fmt: str,
    *,
    jar: str,
    path: str,
    modid: str,
    path_type: str,
    language: str,
) -> ParsedLanguageFile:
    """Parse one language file from bytes read out of a JAR.

    ``fmt`` must be one of ``json``, ``lang`` or ``properties``.  ``jar`` and
    ``path`` must already use POSIX separators.  The returned record contains
    exactly the fields required by the fixed report schema.
    """

    if fmt == "json":
        return _parse_json(
            data, jar=jar, path=path, modid=modid, path_type=path_type, language=language
        )
    if fmt == "lang":
        return _parse_lang(
            data, jar=jar, path=path, modid=modid, path_type=path_type, language=language
        )
    if fmt == "properties":
        return _unsupported_properties(
            jar=jar, path=path, modid=modid, path_type=path_type, language=language
        )
    raise ValueError(f"unsupported language file format: {fmt}")
