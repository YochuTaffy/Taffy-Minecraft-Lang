"""Stage-4 resource pack generation and deterministic ZIP packaging.

This module is entirely local: it reads stage-2/3 translation results and
formal drafts, rebuilds missing drafts from the original JARs in read-only mode,
creates a standard Minecraft resource-pack directory and writes a reproducible
ZIP plus pack reports.  It never calls a translation API or modifies original
JARs, PCL mods directories, translation drafts or caches.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

from .translation_report import (
    _atomic_write_bytes,
    _build_file_unit,
    _decode_lang_source,
    _parse_lang_source,
    _render_draft,
    _safe_component,
    _write_json_file,
)
from .validator import validate_translation


FIXED_PACK_DESCRIPTION = "MC Lang Packer generated translation resource pack"
PACK_REPORT_FILENAME = "pack_report.json"
PACK_SUMMARY_FILENAME = "pack_summary.md"
PACK_FAILURES_FILENAME = "pack_failures.json"
PACK_REVIEW_FILENAME = "pack_review_items.json"
RESOURCE_PACK_DIRNAME = "resource_pack"
ZIP_FILENAME = "mc-lang-pack.zip"

SUPPORTED_LOADERS: dict[str, list[str]] = {
    "json": [
        "vanilla_minecraft",
        "fabric",
        "neoforge",
        "forge_1_13_plus",
    ],
    "lang": [
        "forge_1_12_x_or_older",
        "other_loaders_explicitly_using_lang",
    ],
}

REVIEWABLE_ERROR_CODES = frozenset(
    {
        "placeholder_mismatch",
        "color_code_mismatch",
        "escape_error",
        "untranslated",
    }
)

# Stage 2/3 uses "empty_value" as the skip_reason for empty/null source
# values and "empty_translation" for a failed empty model output.  Stage 4
# keeps the raw error_code untouched and exposes this canonical mapping to
# downstream consumers in pack_failures.json.
CANONICAL_ERROR_CODE_MAP: dict[str, str] = {
    "empty_value": "empty_translation",
}


def canonicalize_error_code(error_code: str) -> str:
    """Return the canonical stage-4 error code for a raw stage-2/3 code."""

    return CANONICAL_ERROR_CODE_MAP.get(error_code, error_code)

_VALIDATION_ERROR_MAP = {
    "empty_translation": "empty_translation",
    "placeholder_missing": "placeholder_mismatch",
    "placeholder_count_mismatch": "placeholder_mismatch",
    "color_code_missing": "color_code_mismatch",
    "escape_sequence_mismatch": "escape_error",
    "unexpected_line_break": "escape_error",
    "invalid_json_string": "invalid_json",
    "untranslated_text": "untranslated",
}

# Priority when several validation/result issues are present.  Empty text is
# most fundamental; untranslated is checked through warnings/equality below.
_FAILURE_PRIORITY = (
    "empty_translation",
    "placeholder_mismatch",
    "color_code_mismatch",
    "escape_error",
    "invalid_json",
    "untranslated",
    "truncated",
    "empty_json_content",
    "budget_exceeded",
    "authentication_failed",
    "insufficient_balance",
    "payload_too_large",
    "invalid_parameters",
    "failed",
)

_EXPLICIT_VALIDATION_CODES = frozenset(
    {
        "empty_translation",
        "placeholder_mismatch",
        "color_code_mismatch",
        "escape_error",
        "invalid_json",
        "untranslated",
    }
)


class PackCommandError(Exception):
    """Expected pack-stage failure; printed as a CLI error and exit code 1."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class PackFormatUnknownError(PackCommandError):
    def __init__(self, message: str) -> None:
        super().__init__("PACK_FORMAT_UNKNOWN", message)


@dataclass
class ResourcePackOptions:
    input_dir: str | os.PathLike[str]
    output_dir: str | os.PathLike[str] | None = None
    target_language: str | None = None
    mc_version: str | None = None
    pack_format: int | None = None
    modids: tuple[str, ...] = ()
    include_failed: bool = False
    overwrite_output: bool = False
    overwrite_zip: bool = False
    clean_output: bool = False
    no_zip: bool = False
    dry_run: bool = False
    # Optional GUI/player-facing resource pack name.  When omitted, the
    # historical fixed description and mc-lang-pack.zip name are unchanged.
    pack_description: str | None = None
    zip_filename: str | None = None


@dataclass(frozen=True)
class PackVersionRange:
    minimum: tuple[int, int, int]
    maximum: tuple[int, int, int]
    pack_format: int


# Verified traditional pack_format nodes.  Keep ranges as data rather than
# duplicating every patch version.  1.21.9+ min_format/max_format metadata is
# intentionally not guessed here.
MC_VERSION_PACK_FORMATS: tuple[PackVersionRange, ...] = (
    PackVersionRange((1, 20, 0), (1, 20, 1), 15),
    PackVersionRange((1, 20, 2), (1, 20, 2), 18),
    PackVersionRange((1, 20, 3), (1, 20, 4), 22),
    PackVersionRange((1, 20, 5), (1, 20, 6), 32),
    PackVersionRange((1, 21, 0), (1, 21, 1), 34),
    PackVersionRange((1, 21, 2), (1, 21, 3), 42),
    PackVersionRange((1, 21, 4), (1, 21, 4), 46),
    PackVersionRange((1, 21, 5), (1, 21, 5), 55),
    PackVersionRange((1, 21, 6), (1, 21, 6), 63),
    PackVersionRange((1, 21, 7), (1, 21, 8), 64),
)

_MC_VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?$")


def _parse_mc_version(version: str) -> tuple[int, int, int] | None:
    match = _MC_VERSION_PATTERN.fullmatch(version.strip())
    if not match:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def map_mc_version_to_pack_format(mc_version: str) -> int | None:
    """Return the traditional pack_format for a known verified MC version."""

    parsed = _parse_mc_version(str(mc_version))
    if parsed is None:
        return None
    for item in MC_VERSION_PACK_FORMATS:
        if item.minimum <= parsed <= item.maximum:
            return item.pack_format
    return None


def resolve_pack_format(
    mc_version: str | None, pack_format: int | None
) -> int:
    """Resolve pack_format from --pack-format first, then --mc-version.

    Never reads config files and never guesses adjacent versions or 1.21.9+
    min_format/max_format metadata.
    """

    if pack_format is not None:
        if isinstance(pack_format, bool) or not isinstance(pack_format, int):
            raise PackCommandError(
                "PACK_FORMAT_INVALID", "--pack-format must be a positive integer"
            )
        if pack_format <= 0:
            raise PackCommandError(
                "PACK_FORMAT_INVALID", "--pack-format must be a positive integer"
            )
        return pack_format
    if mc_version is None or not str(mc_version).strip():
        raise PackFormatUnknownError(
            "cannot determine resource pack format because neither --pack-format "
            "nor --mc-version was provided\n"
            "Use --pack-format to specify the required format explicitly."
        )
    version = str(mc_version).strip()
    mapped = map_mc_version_to_pack_format(version)
    if mapped is not None:
        return mapped
    parsed = _parse_mc_version(version)
    if parsed is not None and parsed >= (1, 21, 9):
        raise PackFormatUnknownError(
            f"cannot determine resource pack format for Minecraft version {version}\n"
            "Use --pack-format to specify the required format explicitly.\n"
            "min_format/max_format metadata is not implemented in this version."
        )
    raise PackFormatUnknownError(
        f"cannot determine resource pack format for Minecraft version {version}\n"
        "Use --pack-format to specify the required format explicitly."
    )


def pack_mcmeta_bytes(
    pack_format: int, *, description: str = FIXED_PACK_DESCRIPTION
) -> bytes:
    """Deterministic pack.mcmeta; description must never contain dynamic data."""

    payload = {
        "pack": {
            "pack_format": int(pack_format),
            "description": description,
        }
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _normalise_language(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return None


def _safe_modid(value: str) -> str:
    return _safe_component(str(value), "unknown_mod") or "unknown_mod"


def _safe_language(value: str) -> str:
    return _safe_component(str(value), "target") or "target"


def _posix_relative_path(value: str) -> str | None:
    """Return a safe relative POSIX path, or None for absolute/traversal input."""

    text = str(value).replace("\\", "/").strip()
    if not text or "\x00" in text:
        return None
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _source_file_for_result(
    result: Mapping[str, Any],
    *,
    modid: str,
    fmt: str,
    source_language: str | None,
) -> str:
    raw = result.get("source_path")
    if isinstance(raw, str):
        relative = _posix_relative_path(raw)
        if relative is not None:
            return relative
    language = source_language or "source"
    return f"assets/{_safe_modid(modid)}/lang/{_safe_language(language)}.{fmt or 'json'}"


def _target_file_for(
    modid: str, fmt: str, target_language: str
) -> str:
    return (
        f"assets/{_safe_modid(modid)}/lang/"
        f"{_safe_language(target_language)}.{fmt}"
    )


def _report_relative_path(
    path: str | os.PathLike[str], cwd: str | os.PathLike[str] | None = None
) -> tuple[str, bool]:
    """Return (POSIX path relative to cwd, used_absolute).

    If the path cannot be represented relative to the current working directory
    (for example different Windows drives), return an absolute POSIX path and
    used_absolute=True.
    """

    base = Path(os.path.abspath(os.fspath(cwd if cwd is not None else os.getcwd())))
    absolute = Path(os.path.abspath(os.fspath(path)))
    try:
        relative = os.path.relpath(str(absolute), str(base))
    except ValueError:
        return absolute.as_posix(), True
    return Path(relative).as_posix(), False


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _compact_timestamp() -> str:
    return datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _zip_entry_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(filename=name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = (0o100644 & 0xFFFF) << 16
    return info


def _build_zip_file(
    destination: Path,
    entries: Sequence[tuple[str, bytes]],
) -> None:
    """Write deterministic ZIP bytes atomically to destination."""

    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent)
    )
    os.close(fd)
    temp_path = Path(temporary)
    try:
        with zipfile.ZipFile(
            temp_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as archive:
            for name, data in entries:
                archive.writestr(
                    _zip_entry_info(name),
                    data,
                    compress_type=zipfile.ZIP_DEFLATED,
                    compresslevel=9,
                )
        os.replace(temp_path, destination)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_FORBIDDEN_ZIP_BASENAMES = frozenset(
    {
        "translation_cache.json",
        "translation_results.json",
        "translation_jobs.json",
        "translation_summary.md",
        "translation_progress.json",
        "api_usage.json",
        "failed_translations.json",
        "pack_report.json",
        "pack_summary.md",
        "pack_failures.json",
        "pack_review_items.json",
        "config.json",
        "config.example.json",
    }
)
_FORBIDDEN_ZIP_SUFFIXES = (".jar", ".log", ".pyc", ".pyo", ".tmp", ".env", ".zip")
_LANG_ZIP_PATH = re.compile(r"^assets/[^/]+/lang/[^/]+\.(?:json|lang)$")
_LANG_LINE_PATH = re.compile(r"^assets/[^/]+/lang/[^/]+\.lang$")


def validate_zip_archive(
    path: str | os.PathLike[str],
    *,
    expected_files: Iterable[str] | None = None,
    target_language: str | None = None,
    pack_format: int | None = None,
    expected_description: str | None = FIXED_PACK_DESCRIPTION,
) -> dict[str, Any]:
    """Validate a generated resource-pack ZIP and return its manifest details.

    Raises PackCommandError(PACK_ZIP_VALIDATION_FAILED) on any structural,
    traversal, JSON, lang-line, forbidden-file or expected-set violation.
    """

    archive_path = Path(path)

    def fail(reason: str) -> None:
        raise PackCommandError(
            "PACK_ZIP_VALIDATION_FAILED",
            f"ZIP validation failed for {archive_path.as_posix()}: {reason}",
        )

    try:
        archive = zipfile.ZipFile(archive_path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        fail(f"cannot open ZIP ({exc})")
        raise AssertionError("unreachable")
    try:
        with archive:
            try:
                bad = archive.testzip()
            except Exception as exc:
                fail(f"CRC/test error ({exc})")
                bad = "unknown"
            if bad is not None:
                fail(f"corrupt entry {bad!r}")
            names = archive.namelist()
            if len(names) != len(set(names)):
                fail("duplicate ZIP entry names")

            for name in names:
                if not isinstance(name, str) or not name:
                    fail("empty ZIP entry name")
                if name.endswith("/"):
                    fail(f"directory entries are not expected in ZIP: {name!r}")
                if "\\" in name:
                    fail(f"backslash in ZIP entry name: {name!r}")
                if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                    fail(f"absolute ZIP entry path: {name!r}")
                pure = PurePosixPath(name)
                if any(part in {"", ".", ".."} for part in pure.parts):
                    fail(f"path traversal ZIP entry: {name!r}")
                basename = pure.name.lower()
                if basename in _FORBIDDEN_ZIP_BASENAMES:
                    fail(f"forbidden runtime file in ZIP: {name!r}")
                if basename.endswith(_FORBIDDEN_ZIP_SUFFIXES):
                    fail(f"forbidden file type in ZIP: {name!r}")
                if "__pycache__" in pure.parts or ".pytest_cache" in pure.parts:
                    fail(f"cache directory in ZIP: {name!r}")
                if name != "pack.mcmeta" and not _LANG_ZIP_PATH.fullmatch(name):
                    fail(f"non-language file outside assets/<modid>/lang/: {name!r}")
                if target_language is not None and _LANG_ZIP_PATH.fullmatch(name):
                    stem = PurePosixPath(name).stem
                    if stem != target_language:
                        fail(
                            f"language file target mismatch: {name!r} "
                            f"(expected {target_language})"
                        )

            if "pack.mcmeta" not in names:
                fail("pack.mcmeta missing at ZIP root")
            if any(name == "resource_pack" or name.startswith("resource_pack/") for name in names):
                fail("ZIP must not contain an outer resource_pack/ directory")
            if expected_files is not None:
                expected = set(expected_files)
                if set(names) != expected:
                    fail(
                        "ZIP entries differ from expected manifest: "
                        f"missing={sorted(expected - set(names))}, "
                        f"extra={sorted(set(names) - expected)}"
                    )

            raw_meta = archive.read("pack.mcmeta")
            try:
                meta = json.loads(raw_meta.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                fail(f"pack.mcmeta is not valid JSON ({exc})")
                meta = None
            if not isinstance(meta, dict) or not isinstance(meta.get("pack"), dict):
                fail("pack.mcmeta must contain a 'pack' object")
            elif (
                expected_description is not None
                and meta["pack"].get("description") != expected_description
            ):
                fail("pack.mcmeta description does not match the expected pack name")
            elif pack_format is not None and meta["pack"].get("pack_format") != pack_format:
                fail(
                    f"pack.mcmeta pack_format {meta['pack'].get('pack_format')!r} "
                    f"does not match requested {pack_format}"
                )

            json_count = 0
            lang_count = 0
            for name in names:
                if name == "pack.mcmeta":
                    continue
                raw = archive.read(name)
                if name.endswith(".json"):
                    try:
                        parsed = json.loads(raw.decode("utf-8-sig"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        fail(f"invalid JSON language file {name!r}: {exc}")
                        parsed = None
                    if not isinstance(parsed, dict):
                        fail(f"language JSON must be an object: {name!r}")
                    if any(not isinstance(k, str) for k in parsed):
                        fail(f"JSON language keys must be strings: {name!r}")
                    if any(not isinstance(v, str) for v in parsed.values()):
                        fail(f"JSON language values must be strings: {name!r}")
                    json_count += 1
                elif name.endswith(".lang"):
                    try:
                        text = raw.decode("utf-8-sig")
                    except UnicodeDecodeError as exc:
                        fail(f".lang file is not UTF-8: {name!r} ({exc})")
                        text = ""
                    for line_number, line in enumerate(text.splitlines(), start=1):
                        stripped = line.strip()
                        if not stripped or line.lstrip().startswith("#"):
                            continue
                        if "=" not in line:
                            fail(
                                f".lang non-comment line {line_number} is not key=value: {name!r}"
                            )
                        key = line.split("=", 1)[0]
                        if not key.strip():
                            fail(
                                f".lang empty key on line {line_number}: {name!r}"
                            )
                    lang_count += 1
    finally:
        try:
            archive.close()
        except Exception:
            pass

    return {
        "entry_count": len(names),
        "entries": names,
        "json_files": sorted(name for name in names if name.endswith(".json") and name != "pack.mcmeta"),
        "lang_files": sorted(name for name in names if name.endswith(".lang")),
        "json_count": json_count,
        "lang_count": lang_count,
        "sha256": _sha256_file(archive_path),
        "size_bytes": archive_path.stat().st_size,
    }


# ---------------------------------------------------------------------------
# Draft / translation-result loading and classification
# ---------------------------------------------------------------------------

_LANGUAGE_CODE_PATTERN = re.compile(r"^[a-z]{2,3}(?:_[a-z0-9]{2,4})*$", re.I)


@dataclass
class _JsonDraft:
    path: Path
    raw: bytes
    payload: dict[str, Any] | None
    order: list[str]
    error: str | None = None


@dataclass
class _LangDraft:
    path: Path
    raw: bytes
    text: str | None
    contents: list[str]
    endings: list[str]
    records: dict[str, dict[str, Any]]
    order: list[str]
    error: str | None = None


@dataclass
class _FailureItem:
    modid: str
    language_key: str | None
    source_file: str
    target_file: str | None
    status: str
    error_code: str
    message: str
    source_text: str | None = None
    attempted_translation: str | None = None
    fmt: str | None = None
    source_path: str | None = None
    reviewable: bool = False
    order: int = 0
    source_language: str | None = None
    original_status: str | None = None
    result: dict[str, Any] | None = None
    validation: dict[str, Any] = field(default_factory=dict)
    selected_source: str | None = None
    draft_error_code: str | None = None
    result_error_code: str | None = None

    def failure_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "modid": self.modid,
            "language_key": self.language_key,
            "source_file": self.source_file,
            "target_file": self.target_file,
            "status": self.status,
            "error_code": self.error_code,
            "canonical_error_code": canonicalize_error_code(self.error_code),
            "message": self.message,
            "source_text": self.source_text,
            "attempted_translation": self.attempted_translation,
            "format": self.fmt,
        }
        if self.selected_source is not None:
            payload["selected_source"] = self.selected_source
        if self.draft_error_code is not None:
            payload["draft_error_code"] = self.draft_error_code
        if self.result_error_code is not None:
            payload["result_error_code"] = self.result_error_code
        return payload

    def review_dict(self) -> dict[str, Any]:
        return {
            "modid": self.modid,
            "language_key": self.language_key,
            "source_file": self.source_file,
            "target_file": self.target_file,
            "error_code": self.error_code,
            "source_text": self.source_text,
            "attempted_translation": self.attempted_translation,
            "message": self.message,
        }


@dataclass
class _RawSuccess:
    order: int
    result: dict[str, Any]
    modid: str
    fmt: str
    key: str
    value: str
    source_text: str | None
    source_path: str
    source_language: str | None
    validation: dict[str, Any]
    source_file: str
    target_file: str


@dataclass
class _Candidate:
    order: int
    modid: str
    fmt: str
    key: str
    value: str
    source_text: str | None
    source_path: str
    source_language: str | None
    validation: dict[str, Any]
    result_translated: str | None
    source_file: str
    target_file: str
    result: dict[str, Any] | None = None
    from_draft: bool = False


def _read_optional_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _load_json_draft(path: Path) -> _JsonDraft:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return _JsonDraft(path, b"", None, [], f"cannot read draft: {exc}")
    try:
        text = raw.decode("utf-8-sig")
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError("JSON draft top-level must be an object")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return _JsonDraft(path, raw, None, [], f"invalid JSON draft: {exc}")
    return _JsonDraft(path, raw, payload, list(payload.keys()))


def _load_lang_draft(path: Path) -> _LangDraft:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return _LangDraft(path, b"", None, [], [], {}, [], f"cannot read draft: {exc}")
    text = _decode_lang_source(raw, {})
    if text is None:
        return _LangDraft(path, raw, None, [], [], {}, [], "cannot decode .lang draft")
    contents, endings, records, order = _parse_lang_source(text)
    return _LangDraft(path, raw, text, contents, endings, records, order)


def _scan_drafts(input_dir: Path) -> dict[tuple[str, str, str], _JsonDraft | _LangDraft]:
    drafts: dict[tuple[str, str, str], _JsonDraft | _LangDraft] = {}
    root = input_dir / "translated"
    if not root.is_dir():
        return drafts
    try:
        mod_dirs = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return drafts
    for mod_dir in mod_dirs:
        if not mod_dir.is_dir():
            continue
        try:
            files = sorted(mod_dir.iterdir(), key=lambda item: item.name)
        except OSError:
            continue
        for path in files:
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            if suffix not in {".json", ".lang"}:
                continue
            language = _normalise_language(path.stem)
            if language is None or not _LANGUAGE_CODE_PATTERN.fullmatch(language):
                continue
            fmt = "json" if suffix == ".json" else "lang"
            if fmt == "json":
                drafts[(mod_dir.name, fmt, language)] = _load_json_draft(path)
            else:
                drafts[(mod_dir.name, fmt, language)] = _load_lang_draft(path)
    return drafts


def _load_failed_translations(input_dir: Path) -> list[dict[str, Any]]:
    payload = _read_optional_json(input_dir / "failed_translations.json")
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        return [item for item in payload["items"] if isinstance(item, dict)]
    return []


def _failed_lookup(
    failures: Sequence[dict[str, Any]], result: Mapping[str, Any]
) -> dict[str, Any] | None:
    modid = result.get("modid")
    key = result.get("key")
    source_path = result.get("source_path")
    for item in failures:
        if (
            item.get("modid") == modid
            and item.get("key") == key
            and item.get("source_path") == source_path
        ):
            return item
    return None


def _result_format(result: Mapping[str, Any]) -> str | None:
    raw = result.get("format")
    if isinstance(raw, str) and raw.strip().lower() in {"json", "lang"}:
        return raw.strip().lower()
    for field in ("target_path", "source_path"):
        value = result.get(field)
        if isinstance(value, str):
            suffix = Path(value).suffix.lower()
            if suffix in {".json", ".lang"}:
                return suffix[1:]
    return None


def _language_from_path(path: str | None) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    stem = _normalise_language(Path(path.replace("\\", "/")).stem)
    if stem and _LANGUAGE_CODE_PATTERN.fullmatch(stem):
        return stem
    return None


def _map_validation_code(code: Any) -> str:
    return _VALIDATION_ERROR_MAP.get(str(code), str(code))


def _validation_error_codes(validation: Any) -> list[str]:
    if not isinstance(validation, dict):
        return []
    errors = validation.get("errors")
    if not isinstance(errors, list):
        return []
    return [
        _map_validation_code(error.get("code"))
        for error in errors
        if isinstance(error, dict) and error.get("code")
    ]


def _validation_warning_codes(validation: Any) -> list[str]:
    if not isinstance(validation, dict):
        return []
    warnings = validation.get("warnings")
    if not isinstance(warnings, list):
        return []
    return [
        _map_validation_code(warning.get("code"))
        for warning in warnings
        if isinstance(warning, dict) and warning.get("code")
    ]


def _choose_failure_code(codes: Iterable[str]) -> str:
    code_set = {code for code in codes if code}
    for candidate in _FAILURE_PRIORITY:
        if candidate in code_set:
            return candidate
    for candidate in codes:
        if candidate and candidate not in {"validation_failed", "failed"}:
            return candidate
    return "failed"


def _issue_message(
    validation: Any,
    chosen: str,
    explicit_message: str | None = None,
    fallback: str | None = None,
) -> str:
    messages: list[str] = []
    if isinstance(validation, dict):
        for group in ("errors", "warnings"):
            issues = validation.get(group)
            if not isinstance(issues, list):
                continue
            for issue in issues:
                if not isinstance(issue, dict):
                    continue
                if _map_validation_code(issue.get("code")) == chosen:
                    text = issue.get("message")
                    if isinstance(text, str) and text:
                        messages.append(text)
    if messages:
        return "; ".join(messages)
    if isinstance(explicit_message, str) and explicit_message.strip():
        return explicit_message.strip()
    if fallback:
        return fallback
    return chosen


def _failed_result_code(
    result: Mapping[str, Any],
    validation: Any,
    *,
    translated_text: str | None,
    source_text: str | None,
) -> tuple[str, str]:
    explicit_raw = result.get("error_code")
    explicit = (
        _map_validation_code(explicit_raw)
        if isinstance(explicit_raw, str) and explicit_raw.strip()
        else None
    )
    error_codes = _validation_error_codes(validation)
    warning_codes = _validation_warning_codes(validation)
    explicit_message = result.get("error_message") or result.get("error")
    if not isinstance(explicit_message, str):
        explicit_message = None

    if explicit and explicit not in {"validation_failed", "failed"}:
        if explicit not in _EXPLICIT_VALIDATION_CODES:
            return explicit, _issue_message(
                validation, explicit, explicit_message, fallback=explicit
            )
        if error_codes:
            chosen = _choose_failure_code([*error_codes, explicit])
        else:
            chosen = explicit
        return chosen, _issue_message(
            validation, chosen, explicit_message, fallback=chosen
        )
    codes = list(error_codes)
    if "untranslated" in warning_codes or (
        isinstance(source_text, str)
        and isinstance(translated_text, str)
        and translated_text == source_text
    ):
        codes.append("untranslated")
    if not isinstance(translated_text, str) or not translated_text.strip():
        codes.append("empty_translation")
    if explicit:
        codes.append(explicit)
    chosen = _choose_failure_code(codes)
    return chosen, _issue_message(
        validation, chosen, explicit_message, fallback="translation failed"
    )


def _classify_basic_result(
    result: Mapping[str, Any],
    *,
    order: int,
    target_language: str,
    failed_lookup: Sequence[dict[str, Any]],
) -> _RawSuccess | _FailureItem:
    modid = result.get("modid")
    modid = str(modid) if isinstance(modid, str) and modid else "unknown_mod"
    status = str(result.get("status") or "").strip().lower()
    fmt = _result_format(result)
    key = result.get("key") if isinstance(result.get("key"), str) else None
    source_path_raw = result.get("source_path")
    source_path = (
        _posix_relative_path(source_path_raw)
        if isinstance(source_path_raw, str)
        else None
    ) or ""
    source_language = _normalise_language(result.get("source_language")) or _language_from_path(
        source_path_raw if isinstance(source_path_raw, str) else None
    )
    source_file = _source_file_for_result(
        result,
        modid=modid,
        fmt=fmt or "json",
        source_language=source_language,
    )
    target_file = _target_file_for(modid, fmt, target_language) if fmt else None
    source_text_raw = result.get("source_text")
    source_text = source_text_raw if isinstance(source_text_raw, str) else None
    translated_raw = result.get("translated_text")
    translated_text = translated_raw if isinstance(translated_raw, str) else None
    validation = result.get("validation") if isinstance(result.get("validation"), dict) else {}
    attempted = translated_text
    if attempted is None:
        extra = _failed_lookup(failed_lookup, result)
        if extra is not None and isinstance(extra.get("translated_text"), str):
            attempted = extra["translated_text"]
    attempted = attempted if isinstance(attempted, str) and attempted else None

    def failure(code: str, message: str, *, reviewable: bool | None = None) -> _FailureItem:
        if reviewable is None:
            reviewable = (
                code in REVIEWABLE_ERROR_CODES
                and isinstance(attempted, str)
                and bool(attempted.strip())
                and key is not None
            )
        return _FailureItem(
            modid=modid,
            language_key=key,
            source_file=source_file,
            target_file=target_file,
            status="failed",
            error_code=code,
            message=message,
            source_text=source_text,
            attempted_translation=attempted,
            fmt=fmt,
            source_path=source_path or None,
            reviewable=bool(reviewable),
            order=order,
            source_language=source_language,
            original_status=status,
            result=dict(result),
            validation=validation,
        )

    if status == "skipped":
        reason = result.get("skip_reason")
        reason = str(reason) if isinstance(reason, str) and reason else "skipped"
        return _FailureItem(
            modid=modid,
            language_key=key,
            source_file=source_file,
            target_file=target_file,
            status="skipped",
            error_code=reason,
            message=f"skipped: {reason}",
            source_text=source_text,
            attempted_translation=attempted,
            fmt=fmt,
            source_path=source_path or None,
            order=order,
            source_language=source_language,
            original_status=status,
            result=dict(result),
            validation=validation,
        )

    if status not in {"translated", "cached"}:
        code, message = _failed_result_code(
            result,
            validation,
            translated_text=translated_text,
            source_text=source_text,
        )
        return failure(code, message)

    if fmt not in {"json", "lang"}:
        return failure("failed", "unsupported or missing language file format")
    if key is None or not key:
        return failure("failed", "successful result has no language key")
    if not isinstance(translated_raw, str) or not translated_raw.strip():
        return failure(
            "empty_translation",
            "translated text is empty or only whitespace",
            reviewable=False,
        )
    error_codes = _validation_error_codes(validation)
    if error_codes or validation.get("passed") is False:
        code = _choose_failure_code(error_codes or ["failed"])
        return failure(code, _issue_message(validation, code, fallback=code))
    warning_codes = _validation_warning_codes(validation)
    if "untranslated" in warning_codes or (
        source_text is not None and translated_raw == source_text
    ):
        return failure(
            "untranslated",
            _issue_message(
                validation,
                "untranslated",
                fallback="translation is identical to the source text",
            ),
        )
    return _RawSuccess(
        order=order,
        result=dict(result),
        modid=modid,
        fmt=fmt,
        key=key,
        value=translated_raw,
        source_text=source_text,
        source_path=source_path,
        source_language=source_language,
        validation=validation,
        source_file=source_file,
        target_file=target_file or _target_file_for(modid, fmt, target_language),
    )


def _evaluate_final_value(
    *,
    source_text: str | None,
    value: Any,
    fmt: str,
    target_language: str,
    fallback_validation: Any = None,
) -> tuple[bool, str | None, str, dict[str, Any]]:
    """Validate a final (possibly draft-overridden) translation value."""

    if not isinstance(value, str) or not value.strip():
        return (
            False,
            "empty_translation",
            "translated text is empty or only whitespace",
            {"passed": False, "errors": [], "warnings": []},
        )
    validation: dict[str, Any] = (
        fallback_validation
        if isinstance(fallback_validation, dict)
        else {"passed": True, "errors": [], "warnings": []}
    )
    if isinstance(source_text, str):
        validation = validate_translation(
            source_text,
            value,
            format=fmt,
            target_language=target_language,
        )
    error_codes = _validation_error_codes(validation)
    if error_codes or validation.get("passed") is False:
        code = _choose_failure_code(error_codes or ["failed"])
        return (
            False,
            code,
            _issue_message(validation, code, fallback=code),
            validation,
        )
    warning_codes = _validation_warning_codes(validation)
    if "untranslated" in warning_codes or (
        isinstance(source_text, str) and value == source_text
    ):
        return (
            False,
            "untranslated",
            _issue_message(
                validation,
                "untranslated",
                fallback="translation is identical to the source text",
            ),
            validation,
        )
    return True, None, "", validation


class _SourceKeyLookup:
    """Read-only key-existence check against source JARs, with jobs fallback."""

    def __init__(self, input_dir: Path) -> None:
        self.cache: dict[tuple[str, str, str], set[str] | None] = {}
        self.job_keys: dict[tuple[str, str, str], set[str]] = {}
        self.job_files: set[tuple[str, str, str]] = set()
        jobs_payload = _read_optional_json(input_dir / "translation_jobs.json")
        if isinstance(jobs_payload, dict) and isinstance(jobs_payload.get("jobs"), list):
            for job in jobs_payload["jobs"]:
                if not isinstance(job, dict):
                    continue
                modid = job.get("modid")
                source_path = job.get("source_path")
                key = job.get("key")
                fmt = job.get("format")
                if not all(isinstance(part, str) for part in (modid, source_path, key)):
                    continue
                fmt_value = fmt if isinstance(fmt, str) and fmt in {"json", "lang"} else ""
                identity = (
                    modid,
                    _posix_relative_path(source_path) or source_path,
                    fmt_value,
                )
                self.job_keys.setdefault(identity, set()).add(key)
                self.job_files.add(identity)

    def keys_for(self, result: Mapping[str, Any], fmt: str) -> set[str] | None:
        jar = result.get("jar")
        source_path = result.get("source_path")
        modid = result.get("modid")
        if not isinstance(jar, str) or not isinstance(source_path, str):
            return None
        relative = _posix_relative_path(source_path) or source_path
        cache_key = (jar, relative, fmt)
        if cache_key in self.cache:
            return self.cache[cache_key]
        keys: set[str] | None = None
        try:
            with zipfile.ZipFile(Path(jar), "r") as archive:
                try:
                    data = archive.read(relative)
                except KeyError:
                    data = None
                    for info in archive.infolist():
                        if info.filename.replace("\\", "/") == relative:
                            data = archive.read(info)
                            break
                    if data is None:
                        raise KeyError(relative)
            if fmt == "json":
                payload = json.loads(data.decode("utf-8-sig"))
                if isinstance(payload, dict):
                    keys = {str(key) for key in payload}
            else:
                text = _decode_lang_source(data, {})
                if text is not None:
                    _, _, _, order = _parse_lang_source(text)
                    keys = set(order)
        except Exception:
            keys = None
        if keys is None and isinstance(modid, str):
            identity = (
                modid,
                relative,
                fmt,
            )
            if identity in self.job_files:
                keys = set(self.job_keys.get(identity, set()))
        self.cache[cache_key] = keys
        return keys


# ---------------------------------------------------------------------------
# Draft override, duplicate resolution and output rendering
# ---------------------------------------------------------------------------


def _draft_presence(
    draft: _JsonDraft | _LangDraft | None, key: str
) -> tuple[bool, Any, str | None]:
    """Return (present, raw draft value, comparable string value)."""

    if isinstance(draft, _JsonDraft):
        if draft.payload is None or key not in draft.payload:
            return False, None, None
        value = draft.payload[key]
        return True, value, value if isinstance(value, str) else None
    if isinstance(draft, _LangDraft):
        record = draft.records.get(key)
        if record is None:
            return False, None, None
        return True, record.get("core", ""), record.get("core", "")
    return False, None, None


def _draft_order(draft: _JsonDraft | _LangDraft | None) -> list[str]:
    if isinstance(draft, _JsonDraft) and draft.payload is not None:
        return list(draft.order)
    if isinstance(draft, _LangDraft) and draft.text is not None:
        return list(draft.order)
    return []


def _draft_file_relative(input_dir: Path, draft: _JsonDraft | _LangDraft) -> str:
    try:
        return draft.path.relative_to(input_dir).as_posix()
    except ValueError:
        return draft.path.name


def _mismatch_warning(
    *, modid: str, target: str, fmt: str, key: str, difference_type: str
) -> dict[str, Any]:
    if difference_type == "missing_in_draft":
        message = "successful result key is missing from the formal draft; rebuilt from translation_results.json"
    elif difference_type == "extra_in_draft":
        message = "draft contains a key that is absent from translation_results.json; the extra draft key was not packaged"
    else:
        message = "formal draft value differs from translation_results.json; the draft value was used"
    return {
        "code": "draft_result_mismatch",
        "type": difference_type,
        "modid": modid,
        "language": target,
        "format": fmt,
        "key": key,
        "difference_type": difference_type,
        "message": message,
    }


_VALUE_CONFLICT_ERROR_CODES = frozenset(
    {
        "empty_translation",
        "placeholder_mismatch",
        "color_code_mismatch",
        "escape_error",
        "untranslated",
        "invalid_json",
        "failed",
    }
)


@dataclass
class _DraftAssessment:
    value: str | None
    display_value: Any
    valid: bool
    code: str | None = None
    message: str = ""
    validation: dict[str, Any] = field(default_factory=dict)


def _assess_draft_value(
    draft: _JsonDraft | _LangDraft,
    key: str,
    *,
    source_text: str | None,
    fmt: str,
    target_language: str,
) -> _DraftAssessment | None:
    """Validate a formal-draft value independently of its result value."""

    present, raw_value, comparable = _draft_presence(draft, key)
    if not present:
        return None
    if fmt == "lang":
        display = comparable if isinstance(comparable, str) else comparable
        value = comparable if isinstance(comparable, str) else None
    else:
        display = raw_value
        value = raw_value if isinstance(raw_value, str) else None
    if value is None:
        return _DraftAssessment(
            value=None,
            display_value=display,
            valid=False,
            code="invalid_json",
            message="draft value is not a string",
            validation={"passed": False, "errors": [], "warnings": []},
        )
    ok, code, message, validation = _evaluate_final_value(
        source_text=source_text,
        value=value,
        fmt=fmt,
        target_language=target_language,
        fallback_validation={"passed": True, "errors": [], "warnings": []},
    )
    return _DraftAssessment(
        value=value,
        display_value=display if display is not None else value,
        valid=ok,
        code=None if ok else code,
        message="" if ok else message,
        validation=validation,
    )


def _conflict_warning(
    *,
    modid: str,
    target: str,
    fmt: str,
    key: str,
    selected_source: str,
    selected_value: Any,
    rejected_source: str,
    rejected_value: Any,
    rejected_reason: str,
    difference_type: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Build the fixed draft-result conflict record plus legacy aliases."""

    legacy_type = difference_type or rejected_reason
    if message is None:
        if rejected_reason == "value_differs":
            message = (
                "both the formal draft and translation_results are valid but "
                "their values differ; the draft value was selected"
            )
        elif selected_source == "draft":
            message = "formal draft value was selected; the result value was rejected"
        else:
            message = "formal draft value was rejected; translation_results value was selected"
    return {
        "code": "draft_result_mismatch",
        "type": legacy_type,
        "modid": modid,
        "language": target,
        "format": fmt,
        "key": key,
        "selected_source": selected_source,
        "selected_value": selected_value,
        "rejected_source": rejected_source,
        "rejected_value": rejected_value,
        "rejected_reason": rejected_reason,
        "difference_type": legacy_type,
        "message": message,
    }


def _is_value_conflict_failure(item: _FailureItem) -> bool:
    """Whether a result failure is a validation/value failure draft can replace."""

    if item.status != "failed":
        return False
    if item.original_status in {"translated", "cached"}:
        return True
    if item.original_status == "failed" and item.error_code in _VALUE_CONFLICT_ERROR_CODES:
        return True
    return False


def _failure_from_raw(
    raw: _RawSuccess,
    *,
    code: str,
    message: str,
    attempted_translation: str | None,
    reviewable: bool | None = None,
) -> _FailureItem:
    if reviewable is None:
        reviewable = (
            code in REVIEWABLE_ERROR_CODES
            and isinstance(attempted_translation, str)
            and bool(attempted_translation.strip())
            and bool(raw.key)
        )
    return _FailureItem(
        modid=raw.modid,
        language_key=raw.key,
        source_file=raw.source_file,
        target_file=raw.target_file,
        status="failed",
        error_code=code,
        message=message,
        source_text=raw.source_text,
        attempted_translation=attempted_translation,
        fmt=raw.fmt,
        source_path=raw.source_path or None,
        reviewable=bool(reviewable),
        order=raw.order,
        source_language=raw.source_language,
        original_status="translated",
        result=dict(raw.result),
        validation=raw.validation,
    )


@dataclass
class _GroupResult:
    modid: str
    fmt: str
    draft: _JsonDraft | _LangDraft | None
    draft_only: bool
    selected_order: list[str] = field(default_factory=list)
    selected_values: dict[str, str] = field(default_factory=dict)
    selected_sources: dict[str, str] = field(default_factory=dict)
    selected_from_draft: dict[str, bool] = field(default_factory=dict)
    selected_candidates: dict[str, _Candidate] = field(default_factory=dict)
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    failures: list[_FailureItem] = field(default_factory=list)
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    output_bytes: bytes | None = None
    output_relative: str | None = None


def _process_result_group_legacy(
    *,
    modid: str,
    fmt: str,
    raw_successes: Sequence[_RawSuccess],
    draft: _JsonDraft | _LangDraft | None,
    target_language: str,
    all_result_keys: set[str] | None = None,
) -> _GroupResult:
    """Apply formal-draft authority, validate final values and resolve duplicates."""

    group = _GroupResult(modid=modid, fmt=fmt, draft=draft, draft_only=False)
    if draft is not None and getattr(draft, "error", None):
        group.warnings.append(
            {
                "code": "draft_parse_error",
                "modid": modid,
                "format": fmt,
                "message": str(draft.error),
            }
        )
        draft = None
        group.draft = None

    candidates: list[_Candidate] = []
    for raw in raw_successes:
        final_for_validation: Any = raw.value
        attempted: str | None = raw.value
        if draft is not None:
            present, draft_raw, draft_core = _draft_presence(draft, raw.key)
            if not present:
                group.mismatches.append(
                    _mismatch_warning(
                        modid=modid,
                        target=target_language,
                        fmt=fmt,
                        key=raw.key,
                        difference_type="missing_in_draft",
                    )
                )
            else:
                if fmt == "lang":
                    comparable = draft_core if isinstance(draft_core, str) else None
                    draft_for_validation = draft_core
                    draft_attempt = draft_core
                else:
                    comparable = draft_raw if isinstance(draft_raw, str) else None
                    draft_for_validation = draft_raw
                    draft_attempt = draft_raw if isinstance(draft_raw, str) else None
                if comparable != raw.value:
                    group.mismatches.append(
                        _mismatch_warning(
                            modid=modid,
                            target=target_language,
                            fmt=fmt,
                            key=raw.key,
                            difference_type="value_mismatch",
                        )
                    )
                final_for_validation = draft_for_validation
                attempted = draft_attempt if isinstance(draft_attempt, str) else raw.value
        ok, code, message, validation = _evaluate_final_value(
            source_text=raw.source_text,
            value=final_for_validation,
            fmt=fmt,
            target_language=target_language,
            fallback_validation=raw.validation,
        )
        if not ok:
            assert code is not None
            group.failures.append(
                _failure_from_raw(
                    raw,
                    code=code,
                    message=message,
                    attempted_translation=attempted,
                )
            )
            continue
        final_string = (
            final_for_validation
            if isinstance(final_for_validation, str)
            else raw.value
        )
        candidates.append(
            _Candidate(
                order=raw.order,
                modid=modid,
                fmt=fmt,
                key=raw.key,
                value=final_string,
                source_text=raw.source_text,
                source_path=raw.source_path,
                source_language=raw.source_language,
                validation=validation,
                result_translated=raw.value,
                source_file=raw.source_file,
                target_file=raw.target_file,
                result=raw.result,
            )
        )

    if not candidates:
        group.warnings.extend(group.mismatches)
        return group

    grouped: dict[str, list[_Candidate]] = {}
    first_order: dict[str, int] = {}
    for candidate in candidates:
        grouped.setdefault(candidate.key, []).append(candidate)
        first_order.setdefault(candidate.key, candidate.order)

    selected: dict[str, _Candidate] = {}
    for key, items in grouped.items():
        source_files: list[str] = []
        for item in items:
            source = item.source_path or item.source_file
            if source and source not in source_files:
                source_files.append(source)
        values = {item.value for item in items}
        if len(items) > 1 and len(values) > 1:
            # A formal draft with this key resolves conflicts because candidate
            # values were already replaced by the draft value above.  This
            # branch therefore represents an unresolved source-file conflict.
            record = {
                "code": "duplicate_key_conflict",
                "type": "duplicate_key_conflict",
                "modid": modid,
                "language": target_language,
                "format": fmt,
                "key": key,
                "source_files": source_files,
            }
            group.duplicates.append(record)
            latest = items[-1]
            group.failures.append(
                _FailureItem(
                    modid=modid,
                    language_key=key,
                    source_file=latest.source_file,
                    target_file=latest.target_file,
                    status="failed",
                    error_code="duplicate_key_conflict",
                    message=(
                        "duplicate key has conflicting translations in multiple "
                        "source files and no formal draft resolves it"
                    ),
                    source_text=latest.source_text,
                    attempted_translation=latest.value,
                    fmt=fmt,
                    source_path=latest.source_path or None,
                )
            )
            continue
        if len(items) > 1:
            latest = items[-1]
            selected_source = latest.source_path or latest.source_file
            record = {
                "code": "duplicate_key_overwritten",
                "type": "duplicate_key_overwritten",
                "modid": modid,
                "language": target_language,
                "format": fmt,
                "key": key,
                "source_files": source_files,
                "selected_source_file": selected_source,
            }
            group.duplicates.append(record)
            selected[key] = latest
        else:
            selected[key] = items[0]

    draft_order = _draft_order(draft)
    selected_order = [key for key in draft_order if key in selected]
    for key, candidate in sorted(selected.items(), key=lambda item: first_order[item[0]]):
        if key not in selected_order:
            selected_order.append(key)
    group.selected_order = selected_order
    group.selected_values = {key: selected[key].value for key in selected_order}
    group.selected_sources = {
        key: (selected[key].source_path or selected[key].source_file)
        for key in selected_order
    }
    group.selected_candidates = {key: selected[key] for key in selected_order}
    if draft is not None:
        for draft_key in _draft_order(draft):
            if (
                draft_key not in selected
                and (all_result_keys is None or draft_key not in all_result_keys)
            ):
                group.mismatches.append(
                    _mismatch_warning(
                        modid=modid,
                        target=target_language,
                        fmt=fmt,
                        key=draft_key,
                        difference_type="extra_in_draft",
                    )
                )
    group.warnings.extend(group.mismatches)
    return group


def _process_result_group(
    *,
    modid: str,
    fmt: str,
    raw_successes: Sequence[_RawSuccess],
    draft: _JsonDraft | _LangDraft | None,
    target_language: str,
    all_result_keys: set[str] | None = None,
    basic_failures: Sequence[_FailureItem] = (),
) -> _GroupResult:
    """Resolve result/draft conflicts using only independently valid values.

    A draft value may replace a result value only when the draft file parses
    and the individual value is non-empty and passes the stage-2 validation
    rules.  Invalid draft values fall back to a valid result; when both values
    are invalid the key becomes ``draft_and_result_invalid`` and is excluded.
    """

    group = _GroupResult(modid=modid, fmt=fmt, draft=draft, draft_only=False)
    if draft is not None and getattr(draft, "error", None):
        # The orchestration layer emits the file-level draft_file_invalid
        # warning; an unreadable draft is treated as unavailable here.
        group.draft = None
        draft = None

    comparable_failures: list[_FailureItem] = []
    for failure in basic_failures:
        if failure.modid == modid and failure.fmt == fmt and _is_value_conflict_failure(failure):
            comparable_failures.append(failure)
        else:
            group.failures.append(failure)

    items: list[tuple[int, str, _RawSuccess | _FailureItem]] = []
    items.extend((raw.order, "raw", raw) for raw in raw_successes)
    items.extend((failure.order, "failure", failure) for failure in comparable_failures)
    items.sort(key=lambda entry: entry[0])

    def make_raw_candidate(
        raw: _RawSuccess, *, value: str, validation: dict[str, Any], from_draft: bool
    ) -> _Candidate:
        return _Candidate(
            order=raw.order,
            modid=modid,
            fmt=fmt,
            key=raw.key,
            value=value,
            source_text=raw.source_text,
            source_path=raw.source_path,
            source_language=raw.source_language,
            validation=validation,
            result_translated=raw.value,
            source_file=raw.source_file,
            target_file=raw.target_file,
            result=raw.result,
            from_draft=from_draft,
        )

    def make_failure_candidate(
        failure: _FailureItem, key: str, *, value: str, validation: dict[str, Any]
    ) -> _Candidate:
        return _Candidate(
            order=failure.order,
            modid=modid,
            fmt=fmt,
            key=key,
            value=value,
            source_text=failure.source_text,
            source_path=failure.source_path or "",
            source_language=failure.source_language,
            validation=validation,
            result_translated=failure.attempted_translation,
            source_file=failure.source_file,
            target_file=failure.target_file
            or _target_file_for(modid, fmt, target_language),
            result=failure.result,
            from_draft=True,
        )

    candidates: list[_Candidate] = []
    for _order, kind, item in items:
        if kind == "raw":
            raw = item  # type: ignore[assignment]
            assert isinstance(raw, _RawSuccess)
            key = raw.key
            source_text = raw.source_text
            source_path = raw.source_path
            source_file = raw.source_file
            target_file = raw.target_file
            source_language = raw.source_language
            attempted = raw.value
            result_evidence = raw.result
            original_status = "translated"
            result_ok, result_code, result_message, result_validation = _evaluate_final_value(
                source_text=raw.source_text,
                value=raw.value,
                fmt=fmt,
                target_language=target_language,
                fallback_validation=raw.validation,
            )
        else:
            failure = item  # type: ignore[assignment]
            assert isinstance(failure, _FailureItem)
            key = failure.language_key or ""
            source_text = failure.source_text
            source_path = failure.source_path or ""
            source_file = failure.source_file
            target_file = failure.target_file or _target_file_for(
                modid, fmt, target_language
            )
            source_language = failure.source_language
            attempted = failure.attempted_translation
            result_evidence = failure.result
            original_status = failure.original_status
            result_ok = False
            result_code = failure.error_code
            result_message = failure.message
            result_validation = failure.validation or {
                "passed": False,
                "errors": [],
                "warnings": [],
            }

        assessment = (
            _assess_draft_value(
                draft,
                key,
                source_text=source_text,
                fmt=fmt,
                target_language=target_language,
            )
            if draft is not None
            else None
        )

        if assessment is None:
            # Draft file is absent/corrupt, or a valid draft simply lacks this
            # key.  Use a valid result; preserve the result failure otherwise.
            if kind == "raw" and draft is not None:
                group.mismatches.append(
                    _conflict_warning(
                        modid=modid,
                        target=target_language,
                        fmt=fmt,
                        key=key,
                        selected_source="translation_results",
                        selected_value=raw.value,
                        rejected_source="draft",
                        rejected_value=None,
                        rejected_reason="missing_in_draft",
                        difference_type="missing_in_draft",
                        message=(
                            "successful result key is missing from the formal draft; "
                            "built from translation_results.json"
                        ),
                    )
                )
            if kind == "raw":
                if result_ok:
                    candidates.append(
                        make_raw_candidate(
                            raw,
                            value=raw.value,
                            validation=result_validation,
                            from_draft=False,
                        )
                    )
                else:
                    group.failures.append(
                        _failure_from_raw(
                            raw,
                            code=result_code or "failed",
                            message=result_message or "translation failed validation",
                            attempted_translation=raw.value,
                        )
                    )
            else:
                group.failures.append(failure)
            continue

        if result_ok:
            assert isinstance(item, _RawSuccess)
            if assessment.valid:
                assert assessment.value is not None
                if assessment.value != raw.value:
                    group.mismatches.append(
                        _conflict_warning(
                            modid=modid,
                            target=target_language,
                            fmt=fmt,
                            key=key,
                            selected_source="draft",
                            selected_value=assessment.value,
                            rejected_source="translation_results",
                            rejected_value=raw.value,
                            rejected_reason="value_differs",
                            difference_type="value_mismatch",
                        )
                    )
                candidates.append(
                    make_raw_candidate(
                        raw,
                        value=assessment.value,
                        validation=assessment.validation,
                        from_draft=True,
                    )
                )
            else:
                # Draft is present but invalid: keep the valid result and
                # record the actual draft validation error.
                group.mismatches.append(
                    _conflict_warning(
                        modid=modid,
                        target=target_language,
                        fmt=fmt,
                        key=key,
                        selected_source="translation_results",
                        selected_value=raw.value,
                        rejected_source="draft",
                        rejected_value=assessment.display_value,
                        rejected_reason=assessment.code or "failed",
                        difference_type="draft_invalid",
                        message=(
                            "formal draft value failed validation; "
                            "translation_results value was selected"
                        ),
                    )
                )
                candidates.append(
                    make_raw_candidate(
                        raw,
                        value=raw.value,
                        validation=result_validation,
                        from_draft=False,
                    )
                )
            continue

        # Result is invalid.  Hard API/skip/transport failures keep their
        # original error code; validation/value failures can be resolved
        # against a valid draft or become draft_and_result_invalid.
        result_is_value_conflict = (
            kind == "raw" or _is_value_conflict_failure(failure)  # type: ignore[arg-type]
        )
        if not result_is_value_conflict:
            assert isinstance(item, _FailureItem)
            group.failures.append(item)
            continue
        if assessment.valid:
            assert assessment.value is not None
            group.mismatches.append(
                _conflict_warning(
                    modid=modid,
                    target=target_language,
                    fmt=fmt,
                    key=key,
                    selected_source="draft",
                    selected_value=assessment.value,
                    rejected_source="translation_results",
                    rejected_value=attempted,
                    rejected_reason=result_code or "failed",
                    difference_type="result_invalid",
                    message=(
                        "translation_results value failed validation; "
                        "the valid draft value was selected"
                    ),
                )
            )
            if kind == "raw":
                candidates.append(
                    make_raw_candidate(
                        raw,
                        value=assessment.value,
                        validation=assessment.validation,
                        from_draft=True,
                    )
                )
            else:
                assert isinstance(item, _FailureItem)
                candidates.append(
                    make_failure_candidate(
                        item,
                        key,
                        value=assessment.value,
                        validation=assessment.validation,
                    )
                )
            continue

        group.failures.append(
            _FailureItem(
                modid=modid,
                language_key=key,
                source_file=source_file,
                target_file=target_file,
                status="failed",
                error_code="draft_and_result_invalid",
                message="草稿和结果中的译文均未通过校验",
                source_text=source_text,
                attempted_translation=attempted,
                fmt=fmt,
                source_path=source_path or None,
                reviewable=False,
                order=item.order,
                source_language=source_language,
                original_status=original_status,
                result=result_evidence,
                validation={},
                selected_source="both_invalid",
                draft_error_code=assessment.code,
                result_error_code=result_code,
            )
        )

    if not candidates:
        group.warnings.extend(group.mismatches)
        return group

    grouped: dict[str, list[_Candidate]] = {}
    first_order: dict[str, int] = {}
    for candidate in candidates:
        grouped.setdefault(candidate.key, []).append(candidate)
        first_order.setdefault(candidate.key, candidate.order)

    selected: dict[str, _Candidate] = {}
    for key, items_for_key in grouped.items():
        source_files: list[str] = []
        for item in items_for_key:
            source = item.source_path or item.source_file
            if source and source not in source_files:
                source_files.append(source)
        values = {item.value for item in items_for_key}
        if len(items_for_key) > 1 and len(values) > 1:
            record = {
                "code": "duplicate_key_conflict",
                "type": "duplicate_key_conflict",
                "modid": modid,
                "language": target_language,
                "format": fmt,
                "key": key,
                "source_files": source_files,
            }
            group.duplicates.append(record)
            latest = items_for_key[-1]
            group.failures.append(
                _FailureItem(
                    modid=modid,
                    language_key=key,
                    source_file=latest.source_file,
                    target_file=latest.target_file,
                    status="failed",
                    error_code="duplicate_key_conflict",
                    message=(
                        "duplicate key has conflicting translations in multiple "
                        "source files and no formal draft resolves it"
                    ),
                    source_text=latest.source_text,
                    attempted_translation=latest.value,
                    fmt=fmt,
                    source_path=latest.source_path or None,
                )
            )
            continue
        if len(items_for_key) > 1:
            latest = items_for_key[-1]
            selected_source = latest.source_path or latest.source_file
            record = {
                "code": "duplicate_key_overwritten",
                "type": "duplicate_key_overwritten",
                "modid": modid,
                "language": target_language,
                "format": fmt,
                "key": key,
                "source_files": source_files,
                "selected_source_file": selected_source,
            }
            group.duplicates.append(record)
            selected[key] = latest
        else:
            selected[key] = items_for_key[0]

    draft_order = _draft_order(draft)
    selected_order = [key for key in draft_order if key in selected]
    for key, candidate in sorted(selected.items(), key=lambda pair: first_order[pair[0]]):
        if key not in selected_order:
            selected_order.append(key)
    group.selected_order = selected_order
    group.selected_values = {key: selected[key].value for key in selected_order}
    group.selected_sources = {
        key: (selected[key].source_path or selected[key].source_file)
        for key in selected_order
    }
    group.selected_from_draft = {
        key: bool(selected[key].from_draft) for key in selected_order
    }
    group.selected_candidates = {key: selected[key] for key in selected_order}
    if draft is not None:
        for draft_key in _draft_order(draft):
            if draft_key not in selected and (
                all_result_keys is None or draft_key not in all_result_keys
            ):
                _present, draft_raw, _comparable = _draft_presence(draft, draft_key)
                group.mismatches.append(
                    _conflict_warning(
                        modid=modid,
                        target=target_language,
                        fmt=fmt,
                        key=draft_key,
                        selected_source="translation_results",
                        selected_value=None,
                        rejected_source="draft",
                        rejected_value=draft_raw,
                        rejected_reason="extra_in_draft",
                        difference_type="extra_in_draft",
                        message=(
                            "draft contains a key absent from translation_results; "
                            "the extra draft key was not packaged"
                        ),
                    )
                )
    group.warnings.extend(group.mismatches)
    return group


def _process_draft_only_group(
    *,
    modid: str,
    fmt: str,
    draft: _JsonDraft | _LangDraft,
    target_language: str,
) -> _GroupResult:
    group = _GroupResult(modid=modid, fmt=fmt, draft=draft, draft_only=True)
    if getattr(draft, "error", None):
        group.warnings.append(
            {
                "code": "draft_parse_error",
                "modid": modid,
                "format": fmt,
                "message": str(draft.error),
            }
        )
        return group
    safe_modid = _safe_modid(modid)
    source_file = f"assets/{safe_modid}/lang/source.{fmt}"
    target_file = _target_file_for(modid, fmt, target_language)
    order_counter = 0
    if isinstance(draft, _JsonDraft) and draft.payload is not None:
        items: list[tuple[str, Any]] = list(draft.payload.items())
        for key, value in items:
            if not isinstance(value, str) or not value.strip():
                group.failures.append(
                    _FailureItem(
                        modid=modid,
                        language_key=key,
                        source_file=source_file,
                        target_file=target_file,
                        status="skipped",
                        error_code="empty_translation",
                        message="draft value is not a non-empty string",
                        attempted_translation=value if isinstance(value, str) else None,
                        fmt=fmt,
                    )
                )
                continue
            candidate = _Candidate(
                order=order_counter,
                modid=modid,
                fmt=fmt,
                key=key,
                value=value,
                source_text=None,
                source_path=source_file,
                source_language=None,
                validation={"passed": True, "errors": [], "warnings": []},
                result_translated=None,
                source_file=source_file,
                target_file=target_file,
                result=None,
                from_draft=True,
            )
            group.selected_candidates[key] = candidate
            group.selected_values[key] = value
            group.selected_sources[key] = source_file
            group.selected_from_draft[key] = True
            group.selected_order.append(key)
            order_counter += 1
    elif isinstance(draft, _LangDraft) and draft.text is not None:
        for key in draft.order:
            record = draft.records.get(key) or {}
            core = record.get("core", "")
            if not isinstance(core, str) or not core.strip():
                group.failures.append(
                    _FailureItem(
                        modid=modid,
                        language_key=key,
                        source_file=source_file,
                        target_file=target_file,
                        status="skipped",
                        error_code="empty_translation",
                        message="draft value is not a non-empty string",
                        fmt=fmt,
                    )
                )
                continue
            candidate = _Candidate(
                order=order_counter,
                modid=modid,
                fmt=fmt,
                key=key,
                value=core,
                source_text=None,
                source_path=source_file,
                source_language=None,
                validation={"passed": True, "errors": [], "warnings": []},
                result_translated=None,
                source_file=source_file,
                target_file=target_file,
                result=None,
                from_draft=True,
            )
            group.selected_candidates[key] = candidate
            group.selected_values[key] = core
            group.selected_sources[key] = source_file
            group.selected_from_draft[key] = True
            group.selected_order.append(key)
            order_counter += 1
    return group


def _json_style(text: str) -> dict[str, Any]:
    newline = "\n"
    match = re.search(r"\r\n|\n|\r", text)
    if match:
        newline = match.group(0)
    indent: str | None = None
    indent_match = re.search(r"\{\s*(?:\r\n|\n|\r)([ \t]+)\"", text)
    if indent_match:
        indent = indent_match.group(1)
    return {
        "newline": newline,
        "indent": indent,
        "trailing": text.endswith(("\n", "\r")),
    }


def _dump_json_with_style(payload: Mapping[str, Any], style: Mapping[str, Any]) -> bytes:
    indent = style.get("indent")
    newline = style.get("newline") or "\n"
    if isinstance(indent, str) and indent:
        text = json.dumps(payload, ensure_ascii=False, indent=indent)
    else:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if newline != "\n":
        text = text.replace("\n", newline)
    if style.get("trailing"):
        text += newline
    return text.encode("utf-8")


def _source_record_for_candidate(candidate: _Candidate, modid: str, target: str) -> dict[str, Any] | None:
    result = candidate.result
    if not isinstance(result, dict):
        return None
    jar = result.get("jar")
    source_path = result.get("source_path")
    if not isinstance(jar, str) or not isinstance(source_path, str):
        return None
    return {
        "jar": jar,
        "path": source_path,
        "modid": modid,
        "language": result.get("source_language") or candidate.source_language or "",
        "format": candidate.fmt,
        "status": "ok",
        "path_type": result.get("path_type") or "standard",
        "encoding": result.get("encoding"),
    }


def _rendered_unit_bytes(
    candidate: _Candidate,
    *,
    modid: str,
    target_language: str,
    translations: Mapping[str, str],
) -> bytes | None:
    record = _source_record_for_candidate(candidate, modid, target_language)
    if record is None:
        return None
    try:
        unit = _build_file_unit(
            record,
            modid=modid,
            source_language=candidate.source_language or "",
            target_language=target_language,
            output_dir=Path("."),
        )
        if getattr(unit, "kind", None) != candidate.fmt:
            return None
        return _render_draft(unit, dict(translations))
    except Exception:
        return None


def _render_json_output(
    group: _GroupResult,
    *,
    input_dir: Path,
    target_language: str,
) -> bytes | None:
    selected_keys = set(group.selected_order)
    if not selected_keys:
        return None
    draft = group.draft
    if isinstance(draft, _JsonDraft) and draft.payload is not None:
        draft_keys = set(draft.payload.keys())
        if draft_keys == selected_keys and all(
            group.selected_values[key] == draft.payload.get(key)
            for key in group.selected_order
        ):
            raw = draft.raw
            if raw.startswith(b"\xef\xbb\xbf"):
                raw = raw[3:]
            return raw
        style = _json_style(draft.raw.decode("utf-8-sig", errors="replace"))
        payload = {key: group.selected_values[key] for key in group.selected_order}
        return _dump_json_with_style(payload, style)

    # Missing/invalid draft: rebuild from original source layout when possible.
    ordered_sources: list[str] = []
    for key in group.selected_order:
        source = group.selected_sources[key]
        if source not in ordered_sources:
            ordered_sources.append(source)
    merged: dict[str, str] = {}
    style: dict[str, Any] | None = None
    for source in ordered_sources:
        keys = [key for key in group.selected_order if group.selected_sources[key] == source]
        keys_set = set(keys)
        sample = group.selected_candidates[keys[0]]
        translations = {key: group.selected_values[key] for key in keys}
        rendered = _rendered_unit_bytes(
            sample,
            modid=group.modid,
            target_language=target_language,
            translations=translations,
        )
        if rendered is not None:
            try:
                parsed = json.loads(rendered.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None
            if isinstance(parsed, dict):
                if style is None:
                    style = _json_style(rendered.decode("utf-8-sig", errors="replace"))
                for key, value in parsed.items():
                    if key in keys_set and isinstance(value, str):
                        merged[key] = value
        for key in keys:
            if key not in merged:
                merged[key] = group.selected_values[key]
    payload = {key: merged[key] for key in merged}
    if style is None:
        style = {"newline": "\n", "indent": "  ", "trailing": True}
    return _dump_json_with_style(payload, style)


def _lang_filter_lines(
    contents: Sequence[str],
    endings: Sequence[str],
    records: Mapping[str, Mapping[str, Any]],
    *,
    selected_keys: set[str],
    keep_raw_keys: set[str] | None = None,
    replacements: Mapping[str, str] | None = None,
) -> list[tuple[str, str]]:
    last_index_to_key = {
        int(record["last"]): key
        for key, record in records.items()
        if isinstance(record.get("last"), int)
    }
    kept: list[tuple[str, str]] = []
    for index, (content, ending) in enumerate(zip(contents, endings)):
        stripped = content.strip()
        if not stripped or content.lstrip().startswith("#"):
            kept.append((content, ending))
            continue
        key = last_index_to_key.get(index)
        if key is not None and key in selected_keys:
            if keep_raw_keys is None or key in keep_raw_keys:
                kept.append((content, ending))
            elif replacements is not None and key in replacements:
                eq_index = content.find("=")
                prefix = content[:eq_index] if eq_index >= 0 else key
                kept.append((f"{prefix}={replacements[key]}", ending))
        # Other lines (removed keys, earlier duplicates, invalid non-key lines)
        # are intentionally dropped so failed/original translations never leak
        # into the resource pack and every non-comment line remains key=value.
    return kept


def _append_missing_lang_keys(
    kept: Sequence[tuple[str, str]],
    *,
    missing_keys: Sequence[str],
    selected_values: Mapping[str, str],
    preferred_newline: str | None = None,
) -> bytes:
    text = "".join(content + ending for content, ending in kept)
    if not missing_keys:
        return text.encode("utf-8")
    newline = preferred_newline or "\n"
    if not preferred_newline:
        for _, ending in kept:
            if ending:
                newline = ending
                break
    if text and not text.endswith(("\n", "\r")):
        text += newline
    for key in missing_keys:
        value = selected_values[key]
        text += f"{key}={value}{newline}"
    return text.encode("utf-8")


def _render_lang_output(
    group: _GroupResult,
    *,
    input_dir: Path,
    target_language: str,
) -> bytes | None:
    selected_keys = set(group.selected_order)
    if not selected_keys:
        return None
    draft = group.draft
    if isinstance(draft, _LangDraft) and draft.text is not None:
        keep_raw_keys = {
            key for key in selected_keys if group.selected_from_draft.get(key, True)
        }
        replacements = {
            key: group.selected_values[key]
            for key in selected_keys
            if not group.selected_from_draft.get(key, True)
        }
        kept = _lang_filter_lines(
            draft.contents,
            draft.endings,
            draft.records,
            selected_keys=selected_keys,
            keep_raw_keys=keep_raw_keys,
            replacements=replacements,
        )
        present = set(draft.records.keys())
        missing = [key for key in group.selected_order if key not in present]
        return _append_missing_lang_keys(
            kept,
            missing_keys=missing,
            selected_values=group.selected_values,
        )

    # Missing/invalid draft: rebuild per source file with stage-2 line layout.
    ordered_sources: list[str] = []
    for key in group.selected_order:
        source = group.selected_sources[key]
        if source not in ordered_sources:
            ordered_sources.append(source)
    sections: list[bytes] = []
    for source in ordered_sources:
        keys = [key for key in group.selected_order if group.selected_sources[key] == source]
        sample = group.selected_candidates[keys[0]]
        translations = {key: group.selected_values[key] for key in keys}
        rendered = _rendered_unit_bytes(
            sample,
            modid=group.modid,
            target_language=target_language,
            translations=translations,
        )
        if rendered is not None:
            text = _decode_lang_source(rendered, {})
            if text is not None:
                contents, endings, records, _ = _parse_lang_source(text)
                kept = _lang_filter_lines(
                    contents, endings, records, selected_keys=set(keys)
                )
                present = set(records.keys())
                missing = [key for key in keys if key not in present]
                section = _append_missing_lang_keys(
                    kept,
                    missing_keys=missing,
                    selected_values=group.selected_values,
                )
                if section:
                    sections.append(section)
                continue
        lines = "".join(f"{key}={group.selected_values[key]}\n" for key in keys)
        if lines:
            sections.append(lines.encode("utf-8"))
    if not sections:
        return None
    result = bytearray()
    for section in sections:
        if result and not bytes(result).endswith((b"\n", b"\r")):
            result.extend(b"\n")
        result.extend(section)
    return bytes(result)


# ---------------------------------------------------------------------------
# Plan construction and file/report writing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _OutputPaths:
    input_dir: Path
    artifact_root: Path
    pack_dir: Path
    zip_path: Path


@dataclass
class _OutputFile:
    modid: str
    fmt: str
    relative: str
    data: bytes


@dataclass
class _CleanupPlan:
    files: list[Path] = field(default_factory=list)
    relative_files: list[str] = field(default_factory=list)
    pack_dir_exists: bool = False
    zip_exists: bool = False


@dataclass
class _PackPlan:
    options: ResourcePackOptions
    paths: _OutputPaths
    target_language: str
    mc_version: str | None
    pack_format: int
    generated_at: str
    backup_stamp: str
    groups: list[_GroupResult]
    output_files: list[_OutputFile]
    failures: list[_FailureItem]
    selected_modids: list[str]
    missing_modids: list[str]
    target_warnings: list[dict[str, Any]]
    global_warnings: list[dict[str, Any]]
    modid_warnings: dict[str, list[dict[str, Any]]]
    cleanup: _CleanupPlan
    pack_mcmeta: bytes
    include_failed: bool
    info: list[dict[str, Any]] = field(default_factory=list)
    existing_issues: list[dict[str, Any]] = field(default_factory=list)
    excluded_files: int = 0
    excluded_keys: int = 0


@dataclass
class _WriteOutcome:
    files_written: int = 0
    files_skipped: int = 0
    files_backed_up: int = 0
    backup_root: Path | None = None
    backup_records: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    cleanup_deleted: list[str] = field(default_factory=list)
    pack_mcmeta_action: str = "none"
    zip_written: bool = False
    zip_backed_up: bool = False
    zip_sha256: str | None = None
    zip_size_bytes: int = 0
    simulated: bool = False


def _normalise_modids(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        for part in str(value).split(","):
            item = part.strip()
            if item and item not in result:
                result.append(item)
    return result


def _load_results_payload(input_dir: Path) -> dict[str, Any] | None:
    path = input_dir / "translation_results.json"
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackCommandError(
            "PACK_INPUT_INVALID",
            f"cannot read translation_results.json: {exc}",
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise PackCommandError(
            "PACK_INPUT_INVALID",
            "translation_results.json must contain a 'results' list",
        )
    return payload


def _determine_target_language(
    *,
    cli_target: str | None,
    results_payload: Mapping[str, Any] | None,
    all_results: Sequence[Mapping[str, Any]],
    drafts: Mapping[tuple[str, str, str], _JsonDraft | _LangDraft],
) -> tuple[str, list[Mapping[str, Any]], bool, list[dict[str, Any]]]:
    top_target = (
        _normalise_language(results_payload.get("target_language"))
        if isinstance(results_payload, dict)
        else None
    )
    result_targets: list[str] = []
    for result in all_results:
        target = _normalise_language(result.get("target_language"))
        if target and target not in result_targets:
            result_targets.append(target)
    draft_languages = sorted({lang for (_, _, lang) in drafts})

    if cli_target:
        target = cli_target
    elif top_target and top_target != "mixed":
        target = top_target
    elif len(result_targets) == 1:
        target = result_targets[0]
    elif not result_targets and len(draft_languages) == 1:
        target = draft_languages[0]
    elif not all_results and not draft_languages:
        raise PackCommandError(
            "PACK_INPUT_INVALID",
            "no translation results or translated drafts were found",
        )
    else:
        raise PackCommandError(
            "PACK_TARGET_LANGUAGE_REQUIRED",
            "the translation results contain multiple target languages; "
            "choose one with --target-language",
        )

    matching = [
        result
        for result in all_results
        if _normalise_language(result.get("target_language")) in (None, target)
    ]
    override_mode = False
    warnings: list[dict[str, Any]] = []
    if cli_target:
        if matching:
            entries = matching
        elif all_results:
            entries = list(all_results)
            override_mode = True
        else:
            entries = []
    else:
        if matching:
            entries = matching
        elif all_results and not result_targets:
            entries = list(all_results)
        elif all_results:
            entries = list(all_results)
            override_mode = True
        else:
            entries = []

    if override_mode and result_targets:
        warnings.append(
            {
                "code": "target_language_override",
                "message": (
                    f"No results declared target language {target!r}; existing "
                    f"results for {', '.join(result_targets)} were packaged as {target}."
                ),
                "requested_target_language": target,
                "result_target_languages": list(result_targets),
            }
        )
    return target, entries, override_mode, warnings


def _select_modids(
    *,
    requested: Sequence[str],
    result_entries: Sequence[Mapping[str, Any]],
    drafts: Mapping[tuple[str, str, str], _JsonDraft | _LangDraft],
    failed_items: Sequence[Mapping[str, Any]],
    target_language: str,
    cli_target: str | None,
    override_mode: bool,
) -> tuple[list[str], list[str], dict[str, str]]:
    result_modids: list[str] = []
    for result in result_entries:
        modid = result.get("modid")
        if isinstance(modid, str) and modid and modid not in result_modids:
            result_modids.append(modid)
    failed_modids: list[str] = []
    for item in failed_items:
        modid = item.get("modid")
        item_target = _normalise_language(item.get("target_language"))
        if not isinstance(modid, str) or not modid:
            continue
        if item_target and item_target != target_language and not override_mode:
            continue
        if modid not in failed_modids:
            failed_modids.append(modid)

    raw_by_safe = {_safe_modid(modid): modid for modid in [*result_modids, *requested, *failed_modids]}
    draft_modids: list[str] = []
    for dmod, _fmt, _lang in drafts:
        raw = raw_by_safe.get(dmod, dmod)
        if raw not in draft_modids:
            draft_modids.append(raw)

    all_modids: list[str] = []
    for modid in [*result_modids, *draft_modids, *failed_modids]:
        if modid not in all_modids:
            all_modids.append(modid)

    if requested:
        selected = list(requested)
        missing = [modid for modid in requested if modid not in all_modids]
    else:
        selected = sorted(all_modids)
        missing = []
    return selected, missing, raw_by_safe


def _is_within_path(path: Path, base: Path) -> bool:
    try:
        return os.path.commonpath(
            [os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(base))]
        ) == os.path.normcase(os.path.abspath(base))
    except ValueError:
        return False


def _resolve_output_paths(
    input_dir: Path,
    output_dir: str | os.PathLike[str] | None,
    zip_filename: str | None = None,
) -> _OutputPaths:
    if output_dir is None:
        artifact_root = input_dir
        pack_dir = input_dir / RESOURCE_PACK_DIRNAME
    else:
        explicit = Path(os.path.abspath(os.fspath(output_dir)))
        if explicit.name.lower() == RESOURCE_PACK_DIRNAME:
            pack_dir = explicit
            artifact_root = explicit.parent
        else:
            artifact_root = explicit
            pack_dir = explicit / RESOURCE_PACK_DIRNAME
    protected = input_dir / "translated"
    if _is_within_path(artifact_root, protected) or _is_within_path(pack_dir, protected):
        raise PackCommandError(
            "PACK_OUTPUT_UNSAFE",
            "the resource-pack output must not be inside the translated/ drafts directory",
        )
    if pack_dir == artifact_root:
        raise PackCommandError(
            "PACK_OUTPUT_UNSAFE", "resource pack directory must not equal the output root"
        )
    zip_name = Path(str(zip_filename or ZIP_FILENAME)).name
    if not zip_name.lower().endswith(".zip"):
        zip_name += ".zip"
    zip_path = artifact_root / zip_name
    return _OutputPaths(
        input_dir=input_dir,
        artifact_root=artifact_root,
        pack_dir=pack_dir,
        zip_path=zip_path,
    )


def _validate_clean_target(
    pack_dir: Path,
    artifact_root: Path,
    zip_path: Path,
    *,
    expected_description: str = FIXED_PACK_DESCRIPTION,
) -> _CleanupPlan:
    plan = _CleanupPlan()
    if zip_path.exists():
        if zip_path.is_dir():
            raise PackCommandError(
                "PACK_CLEAN_REFUSED",
                f"clean target ZIP path is a directory and cannot be safely removed: {zip_path}",
            )
        plan.zip_exists = True
        plan.files.append(zip_path)
        plan.relative_files.append(zip_path.name)
    if not pack_dir.exists():
        return plan
    if pack_dir.is_symlink() or not pack_dir.is_dir():
        raise PackCommandError(
            "PACK_CLEAN_REFUSED",
            f"clean target is not a tool-generated resource pack directory: {pack_dir}",
        )
    if pack_dir == artifact_root or pack_dir.parent == pack_dir:
        raise PackCommandError(
            "PACK_CLEAN_REFUSED", f"refusing to clean unsafe path: {pack_dir}"
        )
    try:
        top_names = {entry.name for entry in pack_dir.iterdir()}
    except OSError as exc:
        raise PackCommandError(
            "PACK_CLEAN_REFUSED", f"cannot inspect clean target: {exc}"
        ) from exc
    if not top_names.issubset({"pack.mcmeta", "assets"}):
        raise PackCommandError(
            "PACK_CLEAN_REFUSED",
            "clean target contains files that are not part of a tool-generated "
            "resource pack; refusing to delete the directory",
        )
    meta_path = pack_dir / "pack.mcmeta"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PackCommandError(
                "PACK_CLEAN_REFUSED",
                f"clean target pack.mcmeta is not valid tool metadata: {exc}",
            ) from exc
        if (
            not isinstance(meta, dict)
            or not isinstance(meta.get("pack"), dict)
            or meta["pack"].get("description") != expected_description
        ):
            raise PackCommandError(
                "PACK_CLEAN_REFUSED",
                "clean target is not recognised as a resource pack generated by this tool",
            )
    assets_dir = pack_dir / "assets"
    if assets_dir.exists() and not assets_dir.is_dir():
        raise PackCommandError(
            "PACK_CLEAN_REFUSED", "clean target 'assets' entry is not a directory"
        )
    plan.pack_dir_exists = True
    try:
        all_files = sorted(
            (path for path in pack_dir.rglob("*") if path.is_file() or path.is_symlink()),
            key=lambda item: item.relative_to(pack_dir).as_posix(),
        )
    except OSError as exc:
        raise PackCommandError(
            "PACK_CLEAN_REFUSED", f"cannot enumerate clean target: {exc}"
        ) from exc
    for path in all_files:
        relative = path.relative_to(artifact_root).as_posix()
        plan.files.append(path)
        plan.relative_files.append(relative)
    return plan


def _output_file_rel(modid: str, fmt: str, target_language: str) -> str:
    return _target_file_for(modid, fmt, target_language)


@dataclass
class _ExistingValidation:
    valid: bool
    error_code: str | None = None
    invalid_keys: list[str] = field(default_factory=list)
    key_errors: dict[str, str] = field(default_factory=dict)
    messages: dict[str, str] = field(default_factory=dict)
    values: dict[str, str] = field(default_factory=dict)


_JSON_KEY_CANDIDATE_PATTERN = re.compile(r'"((?:\\.|[^"\\])*)"\s*:')


def _extract_json_key_candidates(text: str) -> list[str]:
    keys: list[str] = []
    for match in _JSON_KEY_CANDIDATE_PATTERN.finditer(text):
        raw = match.group(1)
        try:
            key = json.loads(f'"{raw}"')
        except json.JSONDecodeError:
            key = raw
        if isinstance(key, str) and key not in keys:
            keys.append(key)
    return keys


def _empty_existing_validation(error_code: str, messages: dict[str, str] | None = None) -> _ExistingValidation:
    return _ExistingValidation(
        valid=False,
        error_code=error_code,
        invalid_keys=[],
        key_errors={},
        messages=messages or {},
    )


def _validate_existing_json_file(
    raw: bytes,
    *,
    source_texts: Mapping[str, str],
    fmt: str,
    target_language: str,
) -> _ExistingValidation:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return _empty_existing_validation(
            "invalid_json", {"_file": f"cannot decode existing JSON: {exc}"}
        )

    class _PairsObject(dict):
        pass

    def pairs_hook(pairs: list[tuple[str, Any]]) -> _PairsObject:
        obj = _PairsObject()
        obj._pairs = pairs  # type: ignore[attr-defined]
        for pair_key, pair_value in pairs:
            obj[pair_key] = pair_value
        return obj

    try:
        payload = json.loads(text, object_pairs_hook=pairs_hook)
    except (json.JSONDecodeError, ValueError) as exc:
        return _ExistingValidation(
            valid=False,
            error_code="invalid_json",
            invalid_keys=_extract_json_key_candidates(text),
            key_errors={},
            messages={"_file": f"invalid JSON syntax: {exc}"},
        )
    if not isinstance(payload, dict):
        return _ExistingValidation(
            valid=False,
            error_code="invalid_json",
            invalid_keys=_extract_json_key_candidates(text),
            key_errors={},
            messages={"_file": "existing JSON target must be an object"},
        )

    invalid_keys: list[str] = []
    key_errors: dict[str, str] = {}
    messages: dict[str, str] = {}
    values: dict[str, str] = {}

    def mark_invalid(key: str, code: str, message: str) -> None:
        if key not in invalid_keys:
            invalid_keys.append(key)
        key_errors.setdefault(key, code)
        messages.setdefault(key, message)

    pairs = getattr(payload, "_pairs", [])
    per_key_values: dict[str, list[Any]] = {}
    for pair_key, pair_value in pairs:
        per_key_values.setdefault(pair_key, []).append(pair_value)
    for pair_key, pair_values in per_key_values.items():
        if len({json.dumps(value, sort_keys=True, ensure_ascii=False) for value in pair_values}) > 1:
            mark_invalid(
                pair_key,
                "duplicate_key_conflict",
                "existing target has duplicate keys with different values",
            )

    if not payload:
        return _ExistingValidation(
            valid=False,
            error_code="empty_translation",
            invalid_keys=[],
            key_errors={},
            messages={"_file": "existing target language object is empty"},
        )

    for key, value in payload.items():
        if not isinstance(key, str) or not key:
            mark_invalid(str(key), "invalid_json", "existing JSON key must be a non-empty string")
            continue
        if not isinstance(value, str):
            mark_invalid(key, "invalid_json", "existing JSON value must be a string")
            continue
        values[key] = value
        if key in key_errors:
            continue
        ok, code, message, _validation = _evaluate_final_value(
            source_text=source_texts.get(key),
            value=value,
            fmt=fmt,
            target_language=target_language,
            fallback_validation={"passed": True, "errors": [], "warnings": []},
        )
        if not ok:
            mark_invalid(key, code or "failed", message or "existing target value failed validation")

    ordered_errors = [(key, key_errors[key]) for key in invalid_keys if key in key_errors]
    error_code = ordered_errors[0][1] if ordered_errors else None
    return _ExistingValidation(
        valid=error_code is None,
        error_code=error_code,
        invalid_keys=invalid_keys,
        key_errors=key_errors,
        messages=messages,
        values=values,
    )


def _validate_existing_lang_file(
    raw: bytes,
    *,
    source_texts: Mapping[str, str],
    fmt: str,
    target_language: str,
) -> _ExistingValidation:
    text = _decode_lang_source(raw, {})
    if text is None:
        return _empty_existing_validation(
            "invalid_lang", {"_file": "cannot decode existing .lang target"}
        )
    occurrences: dict[str, list[str]] = {}
    key_order: list[str] = []
    format_errors: list[str] = []
    for line_number, segment in enumerate(text.splitlines(), start=1):
        content = segment
        if not content.strip() or content.lstrip().startswith("#"):
            continue
        if "=" not in content:
            format_errors.append(f"line {line_number} is not key=value")
            continue
        eq_index = content.find("=")
        key = content[:eq_index]
        if not key.strip():
            format_errors.append(f"line {line_number} has an empty key")
            continue
        core = content[eq_index + 1 :].strip()
        if key not in occurrences:
            key_order.append(key)
            occurrences[key] = []
        occurrences[key].append(core)

    invalid_keys: list[str] = []
    key_errors: dict[str, str] = {}
    messages: dict[str, str] = {}
    values: dict[str, str] = {}

    def mark_invalid(key: str, code: str, message: str) -> None:
        if key not in invalid_keys:
            invalid_keys.append(key)
        key_errors.setdefault(key, code)
        messages.setdefault(key, message)

    if format_errors:
        # A malformed non-comment line invalidates the whole file.  List every
        # parseable key as affected because the file cannot be delivered as a
        # complete, well-formed language file.
        for key in key_order:
            mark_invalid(key, "invalid_lang", "; ".join(format_errors))
        if not key_order:
            invalid_keys = []
        return _ExistingValidation(
            valid=False,
            error_code="invalid_lang",
            invalid_keys=invalid_keys,
            key_errors={key: "invalid_lang" for key in key_order},
            messages={key: "; ".join(format_errors) for key in key_order}
            or {"_file": "; ".join(format_errors)},
            values=values,
        )
    if not occurrences:
        return _empty_existing_validation(
            "empty_translation", {"_file": "existing .lang target has no entries"}
        )

    for key in key_order:
        key_values = occurrences[key]
        final_value = key_values[-1]
        values[key] = final_value
        if len(set(key_values)) > 1:
            mark_invalid(
                key,
                "duplicate_key_conflict",
                "existing .lang target has duplicate keys with different values",
            )
            continue
        ok, code, message, _validation = _evaluate_final_value(
            source_text=source_texts.get(key),
            value=final_value,
            fmt=fmt,
            target_language=target_language,
            fallback_validation={"passed": True, "errors": [], "warnings": []},
        )
        if not ok:
            mark_invalid(key, code or "failed", message or "existing .lang value failed validation")

    ordered_errors = [(key, key_errors[key]) for key in invalid_keys if key in key_errors]
    error_code = ordered_errors[0][1] if ordered_errors else None
    return _ExistingValidation(
        valid=error_code is None,
        error_code=error_code,
        invalid_keys=invalid_keys,
        key_errors=key_errors,
        messages=messages,
        values=values,
    )


def _validate_existing_target_file(
    path: Path,
    *,
    fmt: str,
    source_texts: Mapping[str, str],
    target_language: str,
) -> _ExistingValidation:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return _empty_existing_validation(
            "invalid_json" if fmt == "json" else "invalid_lang",
            {"_file": f"cannot read existing target: {exc}"},
        )
    if fmt == "json":
        return _validate_existing_json_file(
            raw, source_texts=source_texts, fmt=fmt, target_language=target_language
        )
    return _validate_existing_lang_file(
        raw, source_texts=source_texts, fmt=fmt, target_language=target_language
    )


def _build_plan(options: ResourcePackOptions) -> _PackPlan:
    input_dir = Path(os.path.abspath(os.fspath(options.input_dir)))
    if not input_dir.exists() or not input_dir.is_dir():
        raise PackCommandError(
            "PACK_INPUT_INVALID", f"input directory does not exist or is not a directory: {input_dir}"
        )
    results_payload = _load_results_payload(input_dir)
    all_results = (
        [item for item in results_payload["results"] if isinstance(item, dict)]
        if isinstance(results_payload, dict)
        else []
    )
    drafts = _scan_drafts(input_dir)
    failed_items = _load_failed_translations(input_dir)
    # Read the optional markdown summary so this stage's input contract includes it;
    # results/drafts remain authoritative for structured data.
    summary_path = input_dir / "translation_summary.md"
    if summary_path.is_file():
        try:
            summary_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    if results_payload is None and not drafts:
        raise PackCommandError(
            "PACK_INPUT_INVALID",
            "no translation_results.json or translated drafts were found in the input directory",
        )

    cli_target = _normalise_language(options.target_language)
    target_language, entries, override_mode, target_warnings = _determine_target_language(
        cli_target=cli_target,
        results_payload=results_payload,
        all_results=all_results,
        drafts=drafts,
    )
    requested = _normalise_modids(options.modids)
    selected_modids, missing_modids, raw_by_safe = _select_modids(
        requested=requested,
        result_entries=entries,
        drafts=drafts,
        failed_items=failed_items,
        target_language=target_language,
        cli_target=cli_target,
        override_mode=override_mode,
    )
    if requested:
        entries = [
            item
            for item in entries
            if isinstance(item.get("modid"), str) and item.get("modid") in requested
        ]
    if not selected_modids:
        raise PackCommandError(
            "PACK_INPUT_INVALID",
            "no modids could be selected from the translation output",
        )

    pack_description = options.pack_description or FIXED_PACK_DESCRIPTION
    paths = _resolve_output_paths(
        input_dir, options.output_dir, options.zip_filename
    )
    pack_format = resolve_pack_format(options.mc_version, options.pack_format)
    cleanup = (
        _validate_clean_target(
            paths.pack_dir,
            paths.artifact_root,
            paths.zip_path,
            expected_description=pack_description,
        )
        if options.clean_output
        else _CleanupPlan()
    )
    if (
        not options.no_zip
        and not options.clean_output
        and paths.zip_path.exists()
        and not options.overwrite_zip
    ):
        raise PackCommandError(
            "PACK_ZIP_EXISTS",
            f"resource pack ZIP already exists: {paths.zip_path.as_posix()}. "
            "Use --overwrite-zip to overwrite it (an automatic backup will be made).",
        )
    if paths.zip_path.exists() and paths.zip_path.is_dir():
        raise PackCommandError(
            "PACK_ZIP_WRITE_FAILED",
            f"ZIP path is a directory: {paths.zip_path.as_posix()}",
        )

    lookup = _SourceKeyLookup(input_dir)
    failures: list[_FailureItem] = []
    raw_successes: dict[tuple[str, str], list[_RawSuccess]] = {}
    result_group_presence: set[tuple[str, str]] = set()
    result_group_targets: dict[tuple[str, str], list[str]] = {}
    result_keys_by_group: dict[tuple[str, str], set[str]] = {}
    group_basic_failures: dict[tuple[str, str], list[_FailureItem]] = {}
    source_texts_by_group: dict[tuple[str, str], dict[str, str]] = {}
    source_files_by_group: dict[tuple[str, str], dict[str, str]] = {}
    result_identities: set[tuple[str, str, str | None]] = set()
    order_counter = 0
    for result in entries:
        modid = result.get("modid")
        if not isinstance(modid, str) or not modid:
            modid = "unknown_mod"
        if requested and modid not in requested:
            continue
        fmt = _result_format(result)
        if fmt:
            result_group_presence.add((modid, fmt))
            result_key = result.get("key")
            if isinstance(result_key, str):
                result_keys_by_group.setdefault((modid, fmt), set()).add(result_key)
                source_text_raw = result.get("source_text")
                if isinstance(source_text_raw, str):
                    source_texts_by_group.setdefault((modid, fmt), {}).setdefault(
                        result_key, source_text_raw
                    )
                result_source_language = _normalise_language(
                    result.get("source_language")
                ) or _language_from_path(
                    result.get("source_path")
                    if isinstance(result.get("source_path"), str)
                    else None
                )
                source_files_by_group.setdefault((modid, fmt), {}).setdefault(
                    result_key,
                    _source_file_for_result(
                        result,
                        modid=modid,
                        fmt=fmt,
                        source_language=result_source_language,
                    ),
                )
            result_target = _normalise_language(result.get("target_language"))
            if result_target:
                result_group_targets.setdefault((modid, fmt), [])
                if result_target not in result_group_targets[(modid, fmt)]:
                    result_group_targets[(modid, fmt)].append(result_target)
        source_path_raw = result.get("source_path")
        if isinstance(source_path_raw, str):
            result_identities.add(
                (
                    modid,
                    _posix_relative_path(source_path_raw) or source_path_raw,
                    result.get("key") if isinstance(result.get("key"), str) else None,
                )
            )
        basic = _classify_basic_result(
            result,
            order=order_counter,
            target_language=target_language,
            failed_lookup=failed_items,
        )
        order_counter += 1
        if isinstance(basic, _FailureItem):
            if fmt in {"json", "lang"} and basic.language_key and basic.modid == modid:
                group_basic_failures.setdefault((modid, fmt), []).append(basic)
            else:
                failures.append(basic)
            continue
        keys = lookup.keys_for(result, basic.fmt)
        if keys is not None and basic.key not in keys:
            failures.append(
                _failure_from_raw(
                    basic,
                    code="unknown_key",
                    message="key does not exist in the original source language file",
                    attempted_translation=basic.value,
                    reviewable=False,
                )
            )
            continue
        raw_successes.setdefault((modid, basic.fmt), []).append(basic)

    # failed_translations.json can carry failed attempts that are absent from
    # translation_results.json; include those in failures/review output too.
    selected_result_modids = {
        modid for modid in selected_modids
    }

    # Draft candidates keyed by raw modid and format.
    draft_candidates: dict[tuple[str, str], list[tuple[str, _JsonDraft | _LangDraft]]] = {}
    for (dmod, fmt, lang), draft in drafts.items():
        raw_modid = raw_by_safe.get(dmod, dmod)
        if raw_modid not in selected_result_modids:
            continue
        if requested and raw_modid not in requested:
            continue
        draft_candidates.setdefault((raw_modid, fmt), []).append((lang, draft))

    group_keys: set[tuple[str, str]] = set()
    group_keys.update(raw_successes.keys())
    group_keys.update(
        (modid, fmt)
        for (modid, fmt) in result_group_presence
        if fmt in {"json", "lang"} and (not requested or modid in requested)
    )
    group_keys.update(draft_candidates.keys())

    groups: list[_GroupResult] = []
    info: list[dict[str, Any]] = []
    modid_warnings: dict[str, list[dict[str, Any]]] = {}
    global_warnings: list[dict[str, Any]] = list(target_warnings)
    draft_language_warning_added = any(
        warning.get("code") == "target_language_override" for warning in target_warnings
    )

    for modid in missing_modids:
        warning = {
            "code": "modid_not_found",
            "modid": modid,
            "message": f"requested modid {modid!r} was not present in the translation output",
        }
        modid_warnings.setdefault(modid, []).append(warning)
        global_warnings.append(warning)

    for modid, fmt in sorted(group_keys, key=lambda item: (item[0], 0 if item[1] == "json" else 1)):
        if fmt not in {"json", "lang"}:
            continue
        if requested and modid not in requested:
            continue
        raws = raw_successes.get((modid, fmt), [])
        has_result_entries = (modid, fmt) in result_group_presence
        candidates = draft_candidates.get((modid, fmt), [])
        draft: _JsonDraft | _LangDraft | None = None
        draft_language: str | None = None
        exact = [item for item in candidates if item[0] == target_language]
        if exact:
            draft_language, draft = exact[0]
        elif candidates:
            for result_target in result_group_targets.get((modid, fmt), []):
                match = [item for item in candidates if item[0] == result_target]
                if match:
                    draft_language, draft = match[0]
                    break
            # Only fall back to a single draft with a different filename when
            # results carry no target-language metadata (or this is a draft-only
            # input).  A draft for a different declared target language is not
            # a valid value for the requested target.
            if (
                draft is None
                and len(candidates) == 1
                and not result_group_targets.get((modid, fmt))
            ):
                draft_language, draft = candidates[0]
        if draft is not None and getattr(draft, "error", None):
            global_warnings.append(
                {
                    "code": "draft_file_invalid",
                    "modid": modid,
                    "language": target_language,
                    "path": _draft_file_relative(input_dir, draft),
                    "error_code": "invalid_json" if fmt == "json" else "invalid_lang",
                    "action": "fallback_to_translation_results",
                }
            )
            modid_warnings.setdefault(modid, []).append(global_warnings[-1])
            draft = None
        elif draft is None:
            info.append(
                {
                    "code": "draft_file_missing",
                    "modid": modid,
                    "language": target_language,
                    "path": (
                        f"translated/{_safe_modid(modid)}/"
                        f"{_safe_language(target_language)}.{fmt}"
                    ),
                    "error_code": "draft_file_missing",
                    "action": "fallback_to_translation_results",
                }
            )
        if draft is not None and draft_language != target_language and not draft_language_warning_added:
            global_warnings.append(
                {
                    "code": "target_language_override",
                    "message": (
                        f"Translated draft resources for {draft_language!r} were "
                        f"packaged using target language {target_language!r}."
                    ),
                    "requested_target_language": target_language,
                    "draft_language": draft_language,
                }
            )
            draft_language_warning_added = True
        group_failures = group_basic_failures.get((modid, fmt), [])
        if raws or group_failures:
            group = _process_result_group(
                modid=modid,
                fmt=fmt,
                raw_successes=raws,
                draft=draft,
                target_language=target_language,
                all_result_keys=result_keys_by_group.get((modid, fmt)),
                basic_failures=group_failures,
            )
        elif not has_result_entries and draft is not None:
            group = _process_draft_only_group(
                modid=modid,
                fmt=fmt,
                draft=draft,
                target_language=target_language,
            )
        else:
            continue
        groups.append(group)
        failures.extend(group.failures)
        modid_warnings.setdefault(modid, []).extend(group.warnings)

    # Merge failed translation entries that are not represented in results.
    for item in failed_items:
        modid = item.get("modid")
        if not isinstance(modid, str) or not modid:
            continue
        if modid not in selected_modids:
            continue
        if requested and modid not in requested:
            continue
        item_target = _normalise_language(item.get("target_language"))
        if item_target and item_target != target_language and not override_mode:
            continue
        source_path_raw = item.get("source_path")
        source_path = (
            _posix_relative_path(source_path_raw) if isinstance(source_path_raw, str) else None
        )
        key = item.get("key") if isinstance(item.get("key"), str) else None
        identity = (modid, source_path or (source_path_raw or ""), key)
        if identity in result_identities:
            continue
        pseudo = {
            "modid": modid,
            "source_language": item.get("source_language"),
            "target_language": target_language,
            "jar": item.get("jar"),
            "source_path": source_path_raw,
            "target_path": item.get("target_path"),
            "format": item.get("format"),
            "key": key,
            "source_text": item.get("source_text"),
            "translated_text": item.get("translated_text"),
            "status": "failed",
            "validation": item.get("validation")
            if isinstance(item.get("validation"), dict)
            else {},
            "error_code": item.get("error_code"),
            "error_message": item.get("error_message") or item.get("error"),
        }
        basic = _classify_basic_result(
            pseudo,
            order=order_counter,
            target_language=target_language,
            failed_lookup=[],
        )
        order_counter += 1
        if isinstance(basic, _FailureItem):
            failures.append(basic)
            result_identities.add(identity)

    output_files: list[_OutputFile] = []
    seen_relative: dict[str, str] = {}
    for group in groups:
        if not group.selected_order:
            continue
        if group.fmt == "json":
            data = _render_json_output(
                group, input_dir=input_dir, target_language=target_language
            )
        else:
            data = _render_lang_output(
                group, input_dir=input_dir, target_language=target_language
            )
        if data is None:
            continue
        relative = _output_file_rel(group.modid, group.fmt, target_language)
        if relative in seen_relative and seen_relative[relative] != group.modid:
            raise PackCommandError(
                "PACK_OUTPUT_CONFLICT",
                f"modids {seen_relative[relative]!r} and {group.modid!r} map to the same output path {relative!r}",
            )
        seen_relative[relative] = group.modid
        output_files.append(
            _OutputFile(modid=group.modid, fmt=group.fmt, relative=relative, data=data)
        )
    output_files.sort(key=lambda item: item.relative)

    existing_issues: list[dict[str, Any]] = []
    excluded_files = 0
    excluded_keys = 0
    if output_files and not options.clean_output:
        kept_outputs: list[_OutputFile] = []
        for output in output_files:
            target = paths.pack_dir / output.relative
            if not target.exists():
                kept_outputs.append(output)
                continue
            source_texts = source_texts_by_group.get((output.modid, output.fmt), {})
            source_files = source_files_by_group.get((output.modid, output.fmt), {})
            validation = _validate_existing_target_file(
                target,
                fmt=output.fmt,
                source_texts=source_texts,
                target_language=target_language,
            )
            if validation.valid:
                kept_outputs.append(output)
                continue
            action = (
                "overwritten_after_backup"
                if options.overwrite_output
                else "excluded_from_zip"
            )
            issue: dict[str, Any] = {
                "code": "existing_file_invalid",
                "modid": output.modid,
                "language": target_language,
                "path": output.relative,
                "format": output.fmt,
                "error_code": validation.error_code or "failed",
                "invalid_keys": list(validation.invalid_keys),
                "action": action,
            }
            if validation.key_errors:
                issue["key_errors"] = dict(validation.key_errors)
            existing_issues.append(issue)
            global_warnings.append(issue)
            modid_warnings.setdefault(output.modid, []).append(issue)
            if options.overwrite_output:
                kept_outputs.append(output)
                continue
            excluded_files += 1
            excluded_keys += len(validation.invalid_keys)
            fallback_source_file = (
                next(iter(source_files.values()))
                if source_files
                else f"assets/{_safe_modid(output.modid)}/lang/source.{output.fmt}"
            )
            if validation.invalid_keys:
                for key in validation.invalid_keys:
                    code = validation.key_errors.get(
                        key, validation.error_code or "failed"
                    )
                    message = validation.messages.get(
                        key, f"existing target value failed validation ({code})"
                    )
                    failures.append(
                        _FailureItem(
                            modid=output.modid,
                            language_key=key,
                            source_file=source_files.get(key, fallback_source_file),
                            target_file=output.relative,
                            status="failed",
                            error_code=code,
                            message=(
                                "existing target file is invalid and excluded from ZIP: "
                                + message
                            ),
                            source_text=source_texts.get(key),
                            attempted_translation=validation.values.get(key),
                            fmt=output.fmt,
                            source_path=None,
                            reviewable=False,
                        )
                    )
            else:
                code = validation.error_code or "failed"
                failures.append(
                    _FailureItem(
                        modid=output.modid,
                        language_key=None,
                        source_file=fallback_source_file,
                        target_file=output.relative,
                        status="failed",
                        error_code=code,
                        message=(
                            "existing target file is invalid and excluded from ZIP: "
                            + validation.messages.get(
                                "_file", "existing target file could not be delivered"
                            )
                        ),
                        source_text=None,
                        attempted_translation=None,
                        fmt=output.fmt,
                        source_path=None,
                        reviewable=False,
                    )
                )
        output_files = kept_outputs

    # Preserve the original result order for failures, then group failures in
    # the order they were added; duplicates were appended during group handling.
    generated_at = _now_iso()
    backup_stamp = _compact_timestamp()
    return _PackPlan(
        options=options,
        paths=paths,
        target_language=target_language,
        mc_version=options.mc_version,
        pack_format=pack_format,
        generated_at=generated_at,
        backup_stamp=backup_stamp,
        groups=groups,
        output_files=output_files,
        failures=failures,
        selected_modids=selected_modids,
        missing_modids=missing_modids,
        target_warnings=target_warnings,
        global_warnings=global_warnings,
        modid_warnings=modid_warnings,
        cleanup=cleanup,
        pack_mcmeta=pack_mcmeta_bytes(pack_format, description=pack_description),
        include_failed=bool(options.include_failed),
        info=info,
        existing_issues=existing_issues,
        excluded_files=excluded_files,
        excluded_keys=excluded_keys,
    )


def _next_backup_root(plan: _PackPlan) -> Path:
    base = plan.paths.artifact_root / "backups" / plan.backup_stamp
    candidate = base
    counter = 2
    while candidate.exists():
        candidate = base.with_name(f"{base.name}-{counter}")
        counter += 1
    return candidate


def _backup_rel_from_root(plan: _PackPlan, backup_root: Path, backup_path: Path) -> str:
    try:
        return backup_path.relative_to(plan.paths.artifact_root).as_posix()
    except ValueError:
        return backup_path.name


def _backup_file(
    plan: _PackPlan,
    outcome: _WriteOutcome,
    source: Path,
    *,
    kind: str,
    backup_relative: str,
) -> None:
    if outcome.backup_root is None:
        outcome.backup_root = _next_backup_root(plan)
    destination = outcome.backup_root / backup_relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    outcome.files_backed_up += 1
    try:
        source_relative = source.relative_to(plan.paths.artifact_root).as_posix()
    except ValueError:
        source_relative = source.name
    outcome.backup_records.append(
        {
            "kind": kind,
            "source": source_relative,
            "backup": _backup_rel_from_root(plan, outcome.backup_root, destination),
        }
    )


def _perform_cleanup(plan: _PackPlan, outcome: _WriteOutcome) -> None:
    if not plan.options.clean_output:
        return
    outcome.cleanup_deleted = list(plan.cleanup.relative_files)
    paths = plan.paths
    if paths.zip_path.exists():
        if paths.zip_path.is_dir():
            raise PackCommandError(
                "PACK_CLEAN_REFUSED",
                f"clean target ZIP path is a directory: {paths.zip_path.as_posix()}",
            )
        paths.zip_path.unlink()
    if paths.pack_dir.exists():
        if paths.pack_dir.is_symlink() or not paths.pack_dir.is_dir():
            raise PackCommandError(
                "PACK_CLEAN_REFUSED",
                f"clean target is not a tool-generated resource pack directory: {paths.pack_dir.as_posix()}",
            )
        shutil.rmtree(paths.pack_dir)


def _existing_skip_warning(modid: str, relative: str) -> dict[str, Any]:
    return {
        "code": "existing_target_skipped",
        "modid": modid,
        "path": relative,
        "message": (
            "existing target language file was left unchanged; "
            "use --overwrite-output to replace it with a backup"
        ),
    }


def _existing_meta_warning() -> dict[str, Any]:
    return {
        "code": "existing_pack_mcmeta_skipped",
        "path": "pack.mcmeta",
        "message": (
            "existing pack.mcmeta differs from the requested pack_format and was "
            "left unchanged; use --overwrite-output or --clean-output to regenerate it"
        ),
    }


def _write_output_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _execute_plan(plan: _PackPlan) -> _WriteOutcome:
    options = plan.options
    paths = plan.paths
    outcome = _WriteOutcome()
    paths.artifact_root.mkdir(parents=True, exist_ok=True)
    if options.clean_output:
        _perform_cleanup(plan, outcome)

    if plan.output_files:
        paths.pack_dir.mkdir(parents=True, exist_ok=True)
        for output in plan.output_files:
            target = paths.pack_dir / output.relative
            if target.exists() and not options.overwrite_output:
                outcome.files_skipped += 1
                outcome.warnings.append(
                    _existing_skip_warning(output.modid, output.relative)
                )
                continue
            if target.exists():
                _backup_file(
                    plan,
                    outcome,
                    target,
                    kind="language",
                    backup_relative=f"resource_pack/{output.relative}",
                )
            _write_output_bytes(target, output.data)
            outcome.files_written += 1

        meta_path = paths.pack_dir / "pack.mcmeta"
        if meta_path.exists() and not options.overwrite_output:
            outcome.pack_mcmeta_action = "skipped"
            try:
                existing_meta = meta_path.read_bytes()
            except OSError:
                existing_meta = b""
            if existing_meta != plan.pack_mcmeta:
                outcome.warnings.append(_existing_meta_warning())
        else:
            if meta_path.exists():
                _backup_file(
                    plan,
                    outcome,
                    meta_path,
                    kind="pack_mcmeta",
                    backup_relative="resource_pack/pack.mcmeta",
                )
            _write_output_bytes(meta_path, plan.pack_mcmeta)
            outcome.pack_mcmeta_action = "written"

        if not options.no_zip:
            entries: list[tuple[str, bytes]] = [("pack.mcmeta", meta_path.read_bytes())]
            for output in plan.output_files:
                source = paths.pack_dir / output.relative
                entries.append((output.relative, source.read_bytes()))
            expected = {"pack.mcmeta", *(output.relative for output in plan.output_files)}
            fd, temporary_name = tempfile.mkstemp(
                prefix=".mc-lang-pack.",
                suffix=".tmp.zip",
                dir=str(paths.artifact_root),
            )
            os.close(fd)
            temp_zip = Path(temporary_name)
            temp_zip.unlink(missing_ok=True)
            try:
                _build_zip_file(temp_zip, entries)
                validation = validate_zip_archive(
                    temp_zip,
                    expected_files=expected,
                    target_language=plan.target_language,
                    pack_format=plan.pack_format,
                    expected_description=plan.options.pack_description
                    or FIXED_PACK_DESCRIPTION,
                )
            except BaseException:
                temp_zip.unlink(missing_ok=True)
                raise
            if paths.zip_path.exists():
                if not options.overwrite_zip and not options.clean_output:
                    temp_zip.unlink(missing_ok=True)
                    raise PackCommandError(
                        "PACK_ZIP_EXISTS",
                        f"resource pack ZIP already exists: {paths.zip_path.as_posix()}. "
                        "Use --overwrite-zip to overwrite it.",
                    )
                try:
                    _backup_file(
                        plan,
                        outcome,
                        paths.zip_path,
                        kind="zip",
                        backup_relative=paths.zip_path.name,
                    )
                except BaseException:
                    temp_zip.unlink(missing_ok=True)
                    raise
                outcome.zip_backed_up = True
            try:
                os.replace(temp_zip, paths.zip_path)
            except BaseException:
                temp_zip.unlink(missing_ok=True)
                raise
            outcome.zip_written = True
            outcome.zip_sha256 = validation.get("sha256") or _sha256_file(paths.zip_path)
            outcome.zip_size_bytes = int(
                validation.get("size_bytes") or paths.zip_path.stat().st_size
            )
    return outcome


def _simulate_outcome(plan: _PackPlan) -> _WriteOutcome:
    """Predict write/backup/skip counts without touching the filesystem."""

    options = plan.options
    paths = plan.paths
    outcome = _WriteOutcome(simulated=True)
    clean = bool(options.clean_output)
    if clean:
        outcome.cleanup_deleted = list(plan.cleanup.relative_files)

    backup_counter = 0

    def note_backup(source: Path, kind: str, backup_relative: str) -> None:
        nonlocal backup_counter
        if outcome.backup_root is None:
            outcome.backup_root = _next_backup_root(plan)
        backup_counter += 1
        destination = outcome.backup_root / backup_relative
        outcome.files_backed_up += 1
        try:
            source_relative = source.relative_to(paths.artifact_root).as_posix()
        except ValueError:
            source_relative = source.name
        outcome.backup_records.append(
            {
                "kind": kind,
                "source": source_relative,
                "backup": _backup_rel_from_root(plan, outcome.backup_root, destination),
            }
        )

    if plan.output_files:
        for output in plan.output_files:
            target = paths.pack_dir / output.relative
            exists = (not clean) and target.exists()
            if exists and not options.overwrite_output:
                outcome.files_skipped += 1
                outcome.warnings.append(
                    _existing_skip_warning(output.modid, output.relative)
                )
            else:
                if exists:
                    note_backup(
                        target,
                        "language",
                        f"resource_pack/{output.relative}",
                    )
                outcome.files_written += 1
        meta_path = paths.pack_dir / "pack.mcmeta"
        meta_exists = (not clean) and meta_path.exists()
        if meta_exists and not options.overwrite_output:
            outcome.pack_mcmeta_action = "skipped"
            try:
                existing_meta = meta_path.read_bytes()
            except OSError:
                existing_meta = b""
            if existing_meta != plan.pack_mcmeta:
                outcome.warnings.append(_existing_meta_warning())
        else:
            if meta_exists:
                note_backup(
                    meta_path,
                    "pack_mcmeta",
                    "resource_pack/pack.mcmeta",
                )
            outcome.pack_mcmeta_action = "written"
        if not options.no_zip:
            zip_exists = (not clean) and paths.zip_path.exists()
            if zip_exists and options.overwrite_zip:
                note_backup(paths.zip_path, "zip", paths.zip_path.name)
                outcome.zip_backed_up = True
            outcome.zip_written = True
    return outcome


def _collect_review_items(plan: _PackPlan) -> list[_FailureItem]:
    if not plan.include_failed:
        return []
    items: list[_FailureItem] = []
    for item in plan.failures:
        if (
            item.status == "failed"
            and item.error_code in REVIEWABLE_ERROR_CODES
            and item.language_key
            and isinstance(item.attempted_translation, str)
            and item.attempted_translation.strip()
            and item.reviewable
        ):
            items.append(item)
    return items


def _assemble_report(
    plan: _PackPlan, outcome: _WriteOutcome
) -> tuple[dict[str, Any], dict[str, Any]]:
    options = plan.options
    paths = plan.paths
    reviews = _collect_review_items(plan)
    output_by_mod: dict[str, list[_OutputFile]] = {}
    for output in plan.output_files:
        output_by_mod.setdefault(output.modid, []).append(output)
    groups_by_mod: dict[str, list[_GroupResult]] = {}
    for group in plan.groups:
        groups_by_mod.setdefault(group.modid, []).append(group)
    failures_by_mod: dict[str, list[_FailureItem]] = {}
    for failure in plan.failures:
        failures_by_mod.setdefault(failure.modid, []).append(failure)
    outcome_warnings_by_mod: dict[str, list[dict[str, Any]]] = {}
    for warning in outcome.warnings:
        modid = warning.get("modid")
        if isinstance(modid, str):
            outcome_warnings_by_mod.setdefault(modid, []).append(warning)
    all_duplicates_by_mod: dict[str, list[dict[str, Any]]] = {}
    for group in plan.groups:
        all_duplicates_by_mod.setdefault(group.modid, []).extend(group.duplicates)

    mods_payload: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for modid in plan.selected_modids:
        mod_outputs = output_by_mod.get(modid, [])
        mod_groups = groups_by_mod.get(modid, [])
        mod_failures = failures_by_mod.get(modid, [])
        duplicate_records = all_duplicates_by_mod.get(modid, [])
        output_format_set = {(output.modid, output.fmt) for output in mod_outputs}
        successful_keys = sum(
            len(group.selected_order)
            for group in mod_groups
            if (group.modid, group.fmt) in output_format_set
        )
        skipped_keys = sum(1 for item in mod_failures if item.status == "skipped")
        failed_keys = sum(1 for item in mod_failures if item.status == "failed")
        packed = bool(mod_outputs) and successful_keys > 0
        mod_warnings = list(plan.modid_warnings.get(modid, []))
        mod_warnings.extend(duplicate_records)
        mod_warnings.extend(outcome_warnings_by_mod.get(modid, []))
        json_files = sorted(
            output.relative for output in mod_outputs if output.fmt == "json"
        )
        lang_files = sorted(
            output.relative for output in mod_outputs if output.fmt == "lang"
        )
        format_support = [
            {
                "format": output.fmt,
                "path": output.relative,
                "supported_loaders": list(SUPPORTED_LOADERS[output.fmt]),
            }
            for output in mod_outputs
        ]
        mods_payload.append(
            {
                "modid": modid,
                "status": "packed" if packed else "no_successful_entries",
                "json_files": json_files,
                "lang_files": lang_files,
                "format_support": format_support,
                "successful_keys": successful_keys,
                "skipped_keys": skipped_keys,
                "failed_keys": failed_keys,
                "duplicate_keys": duplicate_records,
                "warnings": mod_warnings,
            }
        )
        if not packed:
            errors.append(
                {
                    "code": "no_successful_entries",
                    "modid": modid,
                    "message": "no successful translated entries were available for this modid",
                }
            )

    mods_packed = sum(1 for mod in mods_payload if mod["status"] == "packed")
    mods_failed = sum(
        1
        for mod in mods_payload
        if mod["status"] != "packed"
        and (mod["failed_keys"] > 0 or mod["skipped_keys"] == 0)
    )
    mods_skipped = sum(
        1
        for mod in mods_payload
        if mod["status"] != "packed"
        and mod["failed_keys"] == 0
        and mod["skipped_keys"] > 0
    )
    all_duplicates = [record for group in plan.groups for record in group.duplicates]
    summary = {
        "mods_total": len(mods_payload),
        "mods_packed": mods_packed,
        "mods_failed": mods_failed,
        "mods_skipped": mods_skipped,
        "files_written": outcome.files_written,
        "files_skipped": outcome.files_skipped,
        "files_backed_up": outcome.files_backed_up,
        "successful_keys": sum(mod["successful_keys"] for mod in mods_payload),
        "skipped_keys": sum(mod["skipped_keys"] for mod in mods_payload),
        "failed_keys": sum(mod["failed_keys"] for mod in mods_payload),
        "review_items": len(reviews),
        "duplicate_keys": len(all_duplicates),
        "files_excluded": plan.excluded_files,
        "excluded_keys": plan.excluded_keys,
    }

    group_warnings = [warning for group in plan.groups for warning in group.warnings]
    mismatches = [
        warning
        for warning in group_warnings
        if warning.get("code") == "draft_result_mismatch"
    ]
    warnings: list[dict[str, Any]] = []
    warnings.extend(plan.global_warnings)
    warnings.extend(group_warnings)
    warnings.extend(all_duplicates)
    warnings.extend(outcome.warnings)

    display_warnings: list[dict[str, Any]] = []
    absolute_fields: list[str] = []

    def display(field_name: str, value: Path | None) -> str | None:
        if value is None:
            return None
        text, absolute = _report_relative_path(value)
        if absolute and field_name not in absolute_fields:
            absolute_fields.append(field_name)
        return text

    input_display = display("input_dir", paths.input_dir)
    pack_display = display("resource_pack_dir", paths.pack_dir)
    zip_display = (
        display("zip_path", paths.zip_path) if outcome.zip_written else None
    )
    backup_display = (
        display("backup_dir", outcome.backup_root)
        if outcome.backup_root is not None and outcome.files_backed_up > 0
        else None
    )
    if absolute_fields:
        warnings.append(
            {
                "code": "absolute_path_used",
                "fields": absolute_fields,
                "message": "Some report paths could not be represented relative to the current working directory.",
            }
        )

    report: dict[str, Any] = {
        "version": 1,
        "generated_at": plan.generated_at,
        "target_language": plan.target_language,
        "mc_version": plan.mc_version,
        "pack_format": plan.pack_format,
        "input_dir": input_display,
        "resource_pack_dir": pack_display,
        "zip_path": zip_display,
        "zip_sha256": outcome.zip_sha256 if outcome.zip_written else None,
        "zip_size_bytes": outcome.zip_size_bytes if outcome.zip_written else 0,
        "backup_dir": backup_display,
        "mods": mods_payload,
        "summary": summary,
        "warnings": warnings,
        "info": list(plan.info),
        "errors": errors,
        "existing_file_invalid": list(plan.existing_issues),
        "draft_result_mismatches": mismatches,
        "duplicate_keys": all_duplicates,
        "cleanup_deleted": list(outcome.cleanup_deleted),
        "backups": list(outcome.backup_records),
        "zip_backed_up": bool(outcome.zip_backed_up),
    }
    return report, summary


def _format_failure_line(item: _FailureItem) -> str:
    identity = item.language_key if item.language_key is not None else "(file-level)"
    canonical = canonicalize_error_code(item.error_code)
    suffix = f" [canonical: {canonical}]" if canonical != item.error_code else ""
    return (
        f"- `{item.modid}` / `{identity}`: `{item.error_code}`{suffix}"
        + (f" — {item.message}" if item.message else "")
    )


def _render_pack_summary(
    report: Mapping[str, Any],
    plan: _PackPlan,
) -> str:
    summary = report["summary"]
    lines: list[str] = ["# Resource Pack Summary", ""]
    lines.extend(
        [
            "## Overview",
            "",
            f"- Target language: `{report['target_language']}`",
            f"- Minecraft version: `{report['mc_version']}`"
            if report.get("mc_version")
            else "- Minecraft version: 未指定（使用显式 --pack-format）",
            f"- Pack format: `{report['pack_format']}`",
            f"- Input directory: `{report['input_dir']}`",
            f"- Resource pack directory: `{report['resource_pack_dir']}`",
            f"- ZIP path: `{report['zip_path']}`"
            if report.get("zip_path")
            else "- ZIP path: 未生成（--no-zip 或没有成功条目）",
            f"- ZIP size: `{report['zip_size_bytes']}` bytes",
            f"- ZIP SHA-256: `{report['zip_sha256']}`"
            if report.get("zip_sha256")
            else "- ZIP SHA-256: 无",
            f"- Backup directory: `{report['backup_dir']}`"
            if report.get("backup_dir")
            else "- Backup directory: 无",
            (
                "- Backup files: "
                + ", ".join(f"`{item['backup']}`" for item in report.get("backups", []))
                if report.get("backups")
                else "- Backup files: 无"
            ),
            f"- Generated at: `{report['generated_at']}`",
            f"- 复核条目（--include-failed）: `{summary['review_items']}`",
            "",
            "## Totals",
            "",
            f"- Mods total: {summary['mods_total']} (packed: {summary['mods_packed']}, "
            f"failed: {summary['mods_failed']}, skipped: {summary['mods_skipped']})",
            f"- Files written: {summary['files_written']}; skipped: {summary['files_skipped']}; "
            f"excluded: {summary.get('files_excluded', 0)}; backed up: {summary['files_backed_up']}",
            f"- Successful keys: {summary['successful_keys']}; skipped keys: "
            f"{summary['skipped_keys']}; failed keys: {summary['failed_keys']}",
            f"- Duplicate-key records: {summary['duplicate_keys']}",
            f"- Info entries (e.g. draft_file_missing): {len(report.get('info', []))}",
            "",
            "## Mods",
            "",
        ]
    )
    if not report["mods"]:
        lines.append("无")
    for mod in report["mods"]:
        lines.append(f"### {mod['modid']}")
        lines.append("")
        lines.append(f"- Status: `{mod['status']}`")
        lines.append(
            f"- Keys: successful {mod['successful_keys']}, skipped "
            f"{mod['skipped_keys']}, failed {mod['failed_keys']}"
        )
        lines.append(
            f"- JSON files: {', '.join(f'`{path}`' for path in mod['json_files']) or '无'}"
        )
        lines.append(
            f"- Lang files: {', '.join(f'`{path}`' for path in mod['lang_files']) or '无'}"
        )
        if mod["format_support"]:
            for support in mod["format_support"]:
                lines.append(
                    f"- `{support['format']}` ({support['path']}) supported loaders: "
                    + ", ".join(f"`{loader}`" for loader in support["supported_loaders"])
                )
        for duplicate in mod["duplicate_keys"]:
            if duplicate.get("code") == "duplicate_key_conflict":
                lines.append(
                    f"- 重复键冲突（跳过）: `{duplicate.get('key')}` 来自 "
                    + ", ".join(f"`{name}`" for name in duplicate.get("source_files", []))
                )
            else:
                lines.append(
                    f"- 重复键已覆盖: `{duplicate.get('key')}` 来自 "
                    + ", ".join(f"`{name}`" for name in duplicate.get("source_files", []))
                    + f"，采用 `{duplicate.get('selected_source_file')}`"
                )
        for warning in mod["warnings"]:
            code = warning.get("code")
            if code == "draft_result_mismatch":
                lines.append(
                    f"- 草稿与结果不一致: `{warning.get('key')}` "
                    f"({warning.get('difference_type')}; selected={warning.get('selected_source')}; "
                    f"rejected={warning.get('rejected_source')}; reason={warning.get('rejected_reason')})"
                )
            elif code == "draft_file_invalid":
                lines.append(
                    f"- 草稿文件损坏，已回退到 translation_results: `{warning.get('path')}` "
                    f"({warning.get('error_code')})"
                )
            elif code == "existing_file_invalid":
                lines.append(
                    f"- 已有目标文件无效（{warning.get('action')}）: `{warning.get('path')}` "
                    f"({warning.get('error_code')}); invalid_keys={warning.get('invalid_keys', [])}"
                )
            elif code == "existing_target_skipped":
                lines.append(f"- 已存在目标文件，默认跳过: `{warning.get('path')}`")
            elif code == "existing_pack_mcmeta_skipped":
                lines.append("- 已存在 pack.mcmeta，默认跳过更新")
        lines.append("")

    if report.get("cleanup_deleted"):
        lines.extend(["## Cleanup (--clean-output)", ""])
        for deleted in report["cleanup_deleted"]:
            lines.append(f"- 已删除并记录: `{deleted}`")
        lines.append("")

    lines.extend(["## Info (Normal Fallbacks)", ""])
    info_entries = report.get("info", [])
    if not info_entries:
        lines.append("无")
    else:
        for entry in info_entries:
            lines.append(
                f"- `{entry.get('code')}`: modid=`{entry.get('modid')}`, "
                f"language=`{entry.get('language')}`, path=`{entry.get('path')}`, "
                f"action=`{entry.get('action')}`"
            )

    lines.extend(["## Warnings", ""])
    if not report["warnings"]:
        lines.append("无")
    else:
        for warning in report["warnings"]:
            code = warning.get("code", "warning")
            extras: list[str] = []
            for field in (
                "modid",
                "key",
                "language",
                "format",
                "difference_type",
                "selected_source",
                "rejected_source",
                "rejected_reason",
                "path",
                "action",
                "error_code",
            ):
                if warning.get(field) is not None:
                    extras.append(f"{field}={warning.get(field)}")
            if warning.get("fields"):
                extras.append("fields=" + ",".join(warning["fields"]))
            if warning.get("invalid_keys") is not None:
                extras.append("invalid_keys=" + ",".join(map(str, warning["invalid_keys"])))
            lines.append(
                f"- `{code}`"
                + (f" ({', '.join(extras)})" if extras else "")
                + (f": {warning.get('message')}" if warning.get("message") else "")
            )
    lines.extend(
        [
            "",
            "## Failure Summary",
            "",
        ]
    )
    if not plan.failures:
        lines.append("无失败或跳过条目。")
    else:
        by_code: dict[str, int] = {}
        for item in plan.failures:
            by_code[item.error_code] = by_code.get(item.error_code, 0) + 1
        lines.append(
            "按错误码统计: "
            + ", ".join(f"`{code}`={count}" for code, count in sorted(by_code.items()))
        )
        lines.append("")
        for item in plan.failures:
            lines.append(_format_failure_line(item))
    lines.extend(["", "## Review Items", ""])
    if plan.include_failed:
        review_count = report["summary"]["review_items"]
        lines.append(
            f"`--include-failed` 已开启：{review_count} 条可人工复核条目写入 "
            "`pack_review_items.json`；这些条目不会写入 `assets/`，也不会生成失败译文语言文件。"
        )
        lines.append(
            "仅 `placeholder_mismatch`、`color_code_mismatch`、`escape_error`、"
            "`untranslated` 可进入复核文件；`empty_translation` 不属于可复核候选译文，"
            "只进入 `pack_failures.json`。"
        )
    else:
        lines.append("未开启 `--include-failed`，未生成 `pack_review_items.json`。")
    lines.extend(
        [
            "",
            "## Format and Loader Notes",
            "",
            "- `.json` is used by vanilla Minecraft, Fabric, NeoForge and Forge 1.13+.",
            "- `.lang` is the legacy format used by Forge 1.12.x and older versions.",
            "- 同时生成两种格式不会导致加载错误，也不会自动替用户选择格式；实际加载哪种格式由目标游戏版本、加载器和模组实现决定。",
            "- 如果目标环境是原版、Fabric、NeoForge 或 Forge 1.13+，通常只需要 `.json`；如果目标环境是旧版 Forge，应确认 `.lang` 已生成。",
            "- JSON 与 Lang 的同一键分别保留，不会互相覆盖；同格式的重复键按扫描顺序合并并记录。",
            "- 格式冲突说明：JSON 与 Lang 同时存在时不构成冲突，分别生成两种文件，不会自动选择或互相覆盖。",
            "- 标准 JSON 不写注释；`.lang` 保留原注释、空行、键顺序与转义。",
            "",
            "## Resource Pack Load Priority",
            "",
            "生成资源包后，请在 Minecraft 的“资源包”界面中将汉化资源包放在模组资源之上，通常拖到资源包列表顶部。Minecraft 对语言文件采用按键合并：资源包只需要定义要修改的键，未定义的键会从下方资源包或模组资源回退。如果汉化资源包位于模组资源下方，可能出现汉化不生效或只部分生效。",
            "",
            "原版、Fabric、NeoForge 和 Forge 1.13+ 通常使用 `.json`；Forge 1.12.x 及更早版本使用 `.lang`。同时生成两种格式不会自动选择，也不会因格式并存而报错，但应根据目标加载器确认实际使用的文件。",
            "",
            "## Security and Scope",
            "",
            "- 本阶段完全离线，不调用 DeepSeek API，不读取或写入 API Key。",
            "- ZIP 仅包含 `pack.mcmeta` 与 `assets/<modid>/lang/` 下的成功语言文件；不包含缓存、用量、失败/复核报告、日志、原始 JAR 或草稿。",
            "- 原始 JAR、原始语言文件、PCL mods 目录、翻译草稿与缓存均未被修改。",
            "- 本阶段不会自动安装资源包或修改游戏目录。",
            "",
        ]
    )
    return "\n".join(lines)


def _write_reports(plan: _PackPlan, outcome: _WriteOutcome) -> dict[str, Any]:
    paths = plan.paths
    report, _summary = _assemble_report(plan, outcome)
    paths.artifact_root.mkdir(parents=True, exist_ok=True)
    _write_json_file(paths.artifact_root / PACK_REPORT_FILENAME, report)
    _write_output_bytes(
        paths.artifact_root / PACK_SUMMARY_FILENAME,
        _render_pack_summary(report, plan).encode("utf-8"),
    )
    failures_path = paths.artifact_root / PACK_FAILURES_FILENAME
    if plan.failures:
        failures_payload = {
            "version": 1,
            "target_language": plan.target_language,
            "items": [item.failure_dict() for item in plan.failures],
        }
        _write_json_file(failures_path, failures_payload)
    else:
        try:
            failures_path.unlink(missing_ok=True)
        except OSError:
            pass
    review_path = paths.artifact_root / PACK_REVIEW_FILENAME
    if plan.include_failed:
        review_payload = {
            "version": 1,
            "target_language": plan.target_language,
            "items": [item.review_dict() for item in _collect_review_items(plan)],
        }
        _write_json_file(review_path, review_payload)
    else:
        try:
            review_path.unlink(missing_ok=True)
        except OSError:
            pass
    return report


def _dry_run_actions(plan: _PackPlan) -> list[str]:
    options = plan.options
    paths = plan.paths
    actions: list[str] = []
    clean = bool(options.clean_output)
    for relative in plan.cleanup.relative_files:
        actions.append(f"DELETE (clean-output): {_report_relative_path(paths.artifact_root / relative)[0]}")
    for issue in plan.existing_issues:
        shown = _report_relative_path(paths.pack_dir / issue["path"])[0]
        if issue.get("action") == "excluded_from_zip":
            actions.append(
                f"EXCLUDE (existing invalid file; left unchanged): {shown} "
                f"[{issue.get('error_code')}]"
            )
        else:
            actions.append(
                f"INVALID EXISTING (backup then overwrite): {shown} "
                f"[{issue.get('error_code')}]"
            )
    if plan.output_files:
        for output in plan.output_files:
            target = paths.pack_dir / output.relative
            exists = (not clean) and target.exists()
            shown = _report_relative_path(target)[0]
            if exists and not options.overwrite_output:
                actions.append(f"SKIP (exists): {shown}")
            elif exists:
                actions.append(f"OVERWRITE (backup first): {shown}")
            else:
                actions.append(f"CREATE: {shown}")
        meta = paths.pack_dir / "pack.mcmeta"
        meta_exists = (not clean) and meta.exists()
        shown_meta = _report_relative_path(meta)[0]
        if meta_exists and not options.overwrite_output:
            actions.append(f"SKIP (exists): {shown_meta}")
        elif meta_exists:
            actions.append(f"OVERWRITE (backup first): {shown_meta}")
        else:
            actions.append(f"CREATE: {shown_meta}")
        if not options.no_zip:
            zip_exists = (not clean) and paths.zip_path.exists()
            shown_zip = _report_relative_path(paths.zip_path)[0]
            if zip_exists and options.overwrite_zip:
                actions.append(f"OVERWRITE (backup first): {shown_zip}")
            elif zip_exists and not clean:
                actions.append(f"SKIP (exists; use --overwrite-zip): {shown_zip}")
            else:
                actions.append(f"CREATE: {shown_zip}")
    else:
        actions.append("NO PACK FILES: no modid has a successful entry")
    return actions


def _print_dry_run(
    plan: _PackPlan, report: Mapping[str, Any], outcome: _WriteOutcome
) -> None:
    summary = report["summary"]
    paths = plan.paths
    print("Dry run: no files, directories, ZIP, backups or reports were written.")
    print(f"Target language: {plan.target_language}")
    print(
        "Minecraft version: "
        + (str(plan.mc_version) if plan.mc_version else "(not specified)")
    )
    print(f"Pack format: {plan.pack_format}")
    print(
        "Resource pack directory: "
        + _report_relative_path(paths.pack_dir)[0]
    )
    print(
        "ZIP path: "
        + (
            _report_relative_path(paths.zip_path)[0]
            if not plan.options.no_zip
            else "disabled (--no-zip)"
        )
    )
    print(
        f"Mods: total={summary['mods_total']} packed={summary['mods_packed']} "
        f"failed={summary['mods_failed']} skipped={summary['mods_skipped']}"
    )
    print(
        f"Files: would_write={summary['files_written']} would_skip={summary['files_skipped']} "
        f"would_exclude={summary.get('files_excluded', 0)} "
        f"would_backup={summary['files_backed_up']}"
    )
    print(
        f"Keys: successful={summary['successful_keys']} skipped={summary['skipped_keys']} "
        f"failed={summary['failed_keys']} review={summary['review_items']}"
    )
    print("Planned actions:")
    for action in _dry_run_actions(plan):
        print(f"  {action}")
    if outcome.backup_records:
        print("Planned backups:")
        for record in outcome.backup_records:
            print(
                "  BACKUP: "
                + _report_relative_path(paths.artifact_root / record["source"])[0]
                + " -> "
                + _report_relative_path(paths.artifact_root / record["backup"])[0]
            )


def run_pack_command(options: ResourcePackOptions) -> int:
    """Execute one stage-4 pack command and return its CLI exit code."""

    try:
        plan = _build_plan(options)
        if options.dry_run:
            outcome = _simulate_outcome(plan)
            report, _summary = _assemble_report(plan, outcome)
            _print_dry_run(plan, report, outcome)
            return 0 if report["summary"]["mods_packed"] > 0 else 1
        outcome = _execute_plan(plan)
        report = _write_reports(plan, outcome)
        summary = report["summary"]
        if report.get("zip_path"):
            print(
                f"Packed {summary['mods_packed']} mod(s), "
                f"{summary['successful_keys']} key(s); ZIP: {report['zip_path']}"
            )
        else:
            print(
                f"Packed {summary['mods_packed']} mod(s), "
                f"{summary['successful_keys']} key(s); ZIP was not generated"
            )
        print(
            f"Report: {_report_relative_path(plan.paths.artifact_root / PACK_REPORT_FILENAME)[0]}; "
            f"backup directory: {report.get('backup_dir') or 'none'}"
        )
        return 0 if summary["mods_packed"] > 0 else 1
    except PackCommandError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: PACK_IO_ERROR: {exc}", file=sys.stderr)
        return 1


def pack_options_from_args(args: Any) -> ResourcePackOptions:
    """Build options from an argparse namespace (helps main.py and tests)."""

    return ResourcePackOptions(
        input_dir=args.translation_output_dir,
        output_dir=getattr(args, "output", None),
        target_language=getattr(args, "target_language", None),
        mc_version=getattr(args, "mc_version", None),
        pack_format=getattr(args, "pack_format", None),
        modids=tuple(getattr(args, "modid", None) or ()),
        include_failed=bool(getattr(args, "include_failed", False)),
        overwrite_output=bool(getattr(args, "overwrite_output", False)),
        overwrite_zip=bool(getattr(args, "overwrite_zip", False)),
        clean_output=bool(getattr(args, "clean_output", False)),
        no_zip=bool(getattr(args, "no_zip", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        pack_description=getattr(args, "pack_name", None),
        zip_filename=getattr(args, "zip_filename", None),
    )


# Convenient public alias for callers that only need ZIP validation.
validate_zip = validate_zip_archive
