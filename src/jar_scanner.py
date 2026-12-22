"""Read-only JAR discovery and language-file extraction.

JARs are opened with :class:`zipfile.ZipFile` in mode ``"r"`` and entries are
read directly into memory.  Nothing is extracted, renamed, moved or written
beside an input JAR.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from .lang_parser import ParsedLanguageFile, parse_language_bytes
from .language_selector import analyze_language_files
from .modid_resolver import (
    LocalInspection,
    ModidResolutionError,
    ResolutionOutcome,
    inspect_jar_metadata,
    resolve_all_modids,
)
from .report import build_report


MODID_PATTERN = re.compile(r'modId\s*=\s*"([^"]+)"')

# File name (without extension) must look like a Minecraft locale code:
# en_us, zh_cn, de_de, pt_br, lzh, tok, es_419, ...
LANGUAGE_PATTERN = re.compile(r"[a-z]{2,3}(?:_[a-z0-9]{2,4})*")

TOP_LEVEL_LANGUAGE_DIRS = frozenset({"i18n", "locale", "locales", "translations"})
SUPPORTED_EXTENSIONS = {"json": "json", "lang": "lang", "properties": "properties"}
_REPARSE_POINT_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


@dataclass(frozen=True)
class _Candidate:
    path: str
    fmt: str
    language: str
    path_type: str
    path_modid: str | None
    info: zipfile.ZipInfo


def _posix(path: str | os.PathLike[str]) -> str:
    return Path(os.path.abspath(os.fspath(path))).as_posix()


def _error_text(exc: OSError) -> str:
    return getattr(exc, "strerror", None) or str(exc)


def _is_junction(item: os.DirEntry[str] | Path) -> bool:
    checker = getattr(item, "is_junction", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except OSError:
        return False


def _is_mount_point(path: Path) -> bool:
    try:
        return os.path.ismount(path)
    except OSError:
        return False


def discover_jars(
    inputs: Iterable[str | os.PathLike[str]] | str | os.PathLike[str],
    max_depth: int = 5,
) -> tuple[list[Path], list[str]]:
    """Find JAR files beneath the supplied files/folders.

    The explicit input path is depth 0.  Each directory costs one level, so
    ``max_depth=0`` only considers the supplied paths themselves and
    ``max_depth=1`` only considers their immediate children.  Symbolic links,
    junctions/reparse points and mount points are skipped at every level,
    including explicitly supplied roots, and recorded in warning strings.
    """

    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
        raise ValueError("max_depth must be a non-negative integer")

    if isinstance(inputs, (str, bytes, os.PathLike)):
        input_list: list[str | os.PathLike[str]] = [inputs]  # type: ignore[list-item]
    else:
        input_list = list(inputs)

    found: dict[str, Path] = {}
    warnings: list[str] = []

    def add_jar(path: Path) -> None:
        absolute = Path(os.path.abspath(os.fspath(path)))
        found.setdefault(os.path.normcase(str(absolute)), absolute)

    def walk(directory: Path, depth: int) -> None:
        # No directory listing at all is necessary once the limit is reached.
        if depth >= max_depth:
            return
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as exc:
            warnings.append(
                f"Skipped unreadable directory: {_posix(directory)} ({_error_text(exc)})"
            )
            return

        for entry in entries:
            child_depth = depth + 1
            if child_depth > max_depth:
                continue
            child = Path(entry.path)
            try:
                if entry.is_symlink() or _is_junction(entry):
                    warnings.append(
                        f"Skipped symbolic link or junction: {_posix(child)}"
                    )
                    continue

                entry_stat = entry.stat(follow_symlinks=False)
                attributes = getattr(entry_stat, "st_file_attributes", 0)
                if _REPARSE_POINT_FLAG and attributes & _REPARSE_POINT_FLAG:
                    warnings.append(f"Skipped reparse point: {_posix(child)}")
                    continue

                if entry.is_dir(follow_symlinks=False):
                    if _is_mount_point(child):
                        warnings.append(f"Skipped mount point: {_posix(child)}")
                        continue
                    if child_depth < max_depth:
                        walk(child, child_depth)
                elif entry.is_file(follow_symlinks=False):
                    if entry.name.lower().endswith(".jar"):
                        add_jar(child)
            except OSError as exc:
                warnings.append(
                    f"Skipped inaccessible path: {_posix(child)} ({_error_text(exc)})"
                )

    for raw_input in input_list:
        input_path = Path(os.path.abspath(os.fspath(raw_input)))
        try:
            input_lstat = os.lstat(input_path)
        except OSError as exc:
            warnings.append(
                f"Skipped input path: {_posix(input_path)} ({_error_text(exc)})"
            )
            continue

        try:
            if input_path.is_symlink() or _is_junction(input_path):
                warnings.append(
                    f"Skipped symbolic link or junction: {_posix(input_path)}"
                )
                continue
            attributes = getattr(input_lstat, "st_file_attributes", 0)
            if _REPARSE_POINT_FLAG and attributes & _REPARSE_POINT_FLAG:
                warnings.append(f"Skipped reparse point: {_posix(input_path)}")
                continue
            input_stat = os.stat(input_path)
            if stat.S_ISDIR(input_stat.st_mode):
                if _is_mount_point(input_path):
                    warnings.append(f"Skipped mount point: {_posix(input_path)}")
                    continue
                walk(input_path, 0)
            elif stat.S_ISREG(input_stat.st_mode):
                if input_path.suffix.lower() == ".jar":
                    add_jar(input_path)
                else:
                    warnings.append(f"Ignored non-JAR file: {_posix(input_path)}")
            else:
                warnings.append(
                    f"Ignored non-regular input path: {_posix(input_path)}"
                )
        except OSError as exc:
            warnings.append(
                f"Skipped inaccessible path: {_posix(input_path)} ({_error_text(exc)})"
            )

    jars = sorted(found.values(), key=lambda item: item.as_posix())
    return jars, warnings


def _classify_path(path: str, info: zipfile.ZipInfo) -> _Candidate | None:
    """Classify one JAR-internal path as a candidate language file."""

    parts = path.split("/")
    if len(parts) < 2:
        return None

    filename = parts[-1]
    stem, extension = posixpath.splitext(filename)
    fmt = SUPPORTED_EXTENSIONS.get(extension[1:].lower())
    if fmt is None:
        return None

    language = stem.lower()
    if not LANGUAGE_PATTERN.fullmatch(language):
        return None

    if parts[0] == "assets" and len(parts) >= 4 and parts[1]:
        # A file directly at assets/<modid>/en_us.json is not in one of the
        # candidate subdirectories; at least one directory level below the
        # namespace is required.
        path_type = "standard" if parts[2] == "lang" else "custom"
        return _Candidate(
            path=path,
            fmt=fmt,
            language=language,
            path_type=path_type,
            path_modid=parts[1],
            info=info,
        )

    if parts[0] == "data":
        # First version boundary: only data/<modid>/lang/ is scanned.  Every
        # other data subdirectory is deliberately ignored.
        if len(parts) >= 4 and parts[1] and parts[2] == "lang":
            return _Candidate(
                path=path,
                fmt=fmt,
                language=language,
                path_type="data_path",
                path_modid=parts[1],
                info=info,
            )
        return None

    if parts[0] in TOP_LEVEL_LANGUAGE_DIRS and len(parts) >= 2:
        return _Candidate(
            path=path,
            fmt=fmt,
            language=language,
            path_type="inferred_path",
            path_modid=None,
            info=info,
        )

    return None


def _normalise_entry_name(name: str) -> str:
    return name.replace("\\", "/")


def _find_entry(
    entries: Sequence[tuple[str, zipfile.ZipInfo]], target: str
) -> zipfile.ZipInfo | None:
    """Find a metadata entry, preferring the exact spelling."""

    target_lower = target.lower()
    matches = [
        (name, info) for name, info in entries if name.lower() == target_lower
    ]
    if not matches:
        return None
    for name, info in matches:
        if name == target:
            return info
    return matches[0][1]


def _read_metadata(
    archive: zipfile.ZipFile,
    entries: Sequence[tuple[str, zipfile.ZipInfo]],
) -> tuple[str | None, str | None]:
    """Read modid in the fixed priority order mods.toml -> fabric.mod.json."""

    mods_info = _find_entry(entries, "META-INF/mods.toml")
    if mods_info is not None:
        try:
            raw = archive.read(mods_info)
        except Exception:
            # Unreadable metadata is treated as "no readable metadata" so the
            # remaining priority sources can still be tried.
            raw = None
        if raw is not None:
            text = raw.decode("utf-8-sig", errors="replace")
            match = MODID_PATTERN.search(text)
            if match:
                return match.group(1), "mods.toml"

    fabric_info = _find_entry(entries, "fabric.mod.json")
    if fabric_info is not None:
        try:
            raw = archive.read(fabric_info)
        except Exception:
            raw = None
        if raw is not None:
            try:
                payload = json.loads(raw.decode("utf-8-sig"))
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                ValueError,
                RecursionError,
            ):
                payload = None
            if isinstance(payload, dict):
                modid = payload.get("id")
                if isinstance(modid, str) and modid.strip():
                    return modid, "fabric.mod.json"

    return None, None


def _jar_stem(jar_path: Path) -> str:
    name = jar_path.name
    if name.lower().endswith(".jar"):
        return name[:-4]
    return jar_path.stem


def _failed_jar_record(jar_path: str, error: str) -> dict[str, Any]:
    return {
        "path": jar_path,
        "modid": None,
        "modid_source": None,
        "status": "failed",
        "error": error,
    }


def _auto_fields_from_inspection(inspection: LocalInspection) -> dict[str, Any]:
    return {
        "modid": inspection.modid,
        "modid_source": inspection.source,
        "modid_candidates": [dict(item) for item in inspection.candidates],
        "modid_confidence": float(inspection.confidence),
        "modid_search_query": None,
        "modid_search_results": [],
        "modid_download_path": None,
        "nested_jars": [dict(item) for item in inspection.nested_jars],
        "modid_resolution_warnings": [dict(item) for item in inspection.warnings],
    }


def _auto_failure_fields(error: str) -> dict[str, Any]:
    return {
        "modid": None,
        "modid_source": "none",
        "modid_candidates": [],
        "modid_confidence": 0.0,
        "modid_search_query": None,
        "modid_search_results": [],
        "modid_download_path": None,
        "nested_jars": [],
        "modid_resolution_warnings": [
            {"code": "METADATA_READ_FAILED", "message": error}
        ],
    }


def _scan_jar_auto(
    absolute: Path,
    *,
    mc_version: str | None = None,
    resolution: ResolutionOutcome | None = None,
) -> tuple[dict[str, Any], list[ParsedLanguageFile]]:
    """Strict GUI-oriented JAR scan: no filename/path-derived modId."""

    jar_string = absolute.as_posix()
    if resolution is None:
        try:
            inspection = inspect_jar_metadata(absolute, mc_version=mc_version)
            fields = _auto_fields_from_inspection(inspection)
        except ModidResolutionError as exc:
            return (
                {
                    "path": jar_string,
                    "status": "failed",
                    "error": "invalid zip file" if "无效的 JAR" in str(exc) else str(exc),
                    **_auto_failure_fields(str(exc)),
                },
                [],
            )
    else:
        fields = resolution.report_fields()

    try:
        with zipfile.ZipFile(absolute, mode="r") as archive:
            entries: list[tuple[str, zipfile.ZipInfo]] = []
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = _normalise_entry_name(info.filename)
                if not name or name.endswith("/"):
                    continue
                entries.append((name, info))
            entries.sort(key=lambda pair: pair[0])

            main_modid = fields.get("modid")
            if main_modid is None:
                return (
                    {
                        "path": jar_string,
                        "status": "ok",
                        "error": None,
                        **fields,
                    },
                    [],
                )

            candidates: list[_Candidate] = []
            for name, info in entries:
                candidate = _classify_path(name, info)
                if candidate is not None:
                    candidates.append(candidate)

            parsed_files: list[ParsedLanguageFile] = []
            for candidate in candidates:
                # In strict GUI mode the confirmed/resolved modId is used for
                # every language file of this JAR, so language files, coverage,
                # translation and packing all agree after candidate selection.
                file_modid = main_modid
                data = archive.read(candidate.info)
                parsed_files.append(
                    parse_language_bytes(
                        data,
                        candidate.fmt,
                        jar=jar_string,
                        path=candidate.path,
                        modid=file_modid,
                        path_type=candidate.path_type,
                        language=candidate.language,
                    )
                )
            return (
                {
                    "path": jar_string,
                    "status": "ok",
                    "error": None,
                    **fields,
                },
                parsed_files,
            )
    except zipfile.BadZipFile:
        return (
            {
                "path": jar_string,
                "status": "failed",
                "error": "invalid zip file",
                **fields,
            },
            [],
        )
    except OSError as exc:
        return (
            {
                "path": jar_string,
                "status": "failed",
                "error": f"cannot read jar: {exc}",
                **fields,
            },
            [],
        )
    except Exception as exc:
        return (
            {
                "path": jar_string,
                "status": "failed",
                "error": f"cannot scan jar: {exc}",
                **fields,
            },
            [],
        )


def scan_jar(
    jar_path: str | os.PathLike[str],
    *,
    auto_modid: bool = False,
    mc_version: str | None = None,
    resolution: ResolutionOutcome | None = None,
) -> tuple[dict[str, Any], list[ParsedLanguageFile]]:
    """Scan one JAR read-only.

    A failure opening or reading the archive produces a failed JAR record and
    no language files.  Metadata or JSON syntax problems that do not prevent
    reading the archive do not fail the JAR.
    """

    absolute = Path(os.path.abspath(os.fspath(jar_path)))
    if auto_modid:
        return _scan_jar_auto(
            absolute, mc_version=mc_version, resolution=resolution
        )
    jar_string = absolute.as_posix()

    try:
        with zipfile.ZipFile(absolute, mode="r") as archive:
            entries: list[tuple[str, zipfile.ZipInfo]] = []
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = _normalise_entry_name(info.filename)
                if not name or name.endswith("/"):
                    continue
                entries.append((name, info))
            entries.sort(key=lambda pair: pair[0])

            metadata_modid, metadata_source = _read_metadata(archive, entries)

            candidates: list[_Candidate] = []
            for name, info in entries:
                candidate = _classify_path(name, info)
                if candidate is not None:
                    candidates.append(candidate)

            path_modids = sorted(
                {
                    candidate.path_modid
                    for candidate in candidates
                    if candidate.path_modid is not None
                }
            )

            if metadata_modid is not None:
                main_modid = metadata_modid
                modid_source = metadata_source
            elif len(path_modids) == 1:
                main_modid = path_modids[0]
                modid_source = "path"
            else:
                # Zero path modids means only top-level inferred files (or no
                # language files); multiple different path modids are
                # ambiguous.  Both cases fall back to the JAR filename.
                main_modid = _jar_stem(absolute)
                modid_source = "jar_filename"

            parsed_files: list[ParsedLanguageFile] = []
            for candidate in candidates:
                file_modid = (
                    candidate.path_modid
                    if candidate.path_modid is not None
                    else main_modid
                )
                data = archive.read(candidate.info)
                parsed_files.append(
                    parse_language_bytes(
                        data,
                        candidate.fmt,
                        jar=jar_string,
                        path=candidate.path,
                        modid=file_modid,
                        path_type=candidate.path_type,
                        language=candidate.language,
                    )
                )

            jar_record = {
                "path": jar_string,
                "modid": main_modid,
                "modid_source": modid_source,
                "status": "ok",
                "error": None,
            }
            return jar_record, parsed_files

    except zipfile.BadZipFile:
        return _failed_jar_record(jar_string, "invalid zip file"), []
    except OSError as exc:
        return _failed_jar_record(jar_string, f"cannot read jar: {exc}"), []
    except Exception as exc:  # corrupt archive internals must not abort the scan
        return _failed_jar_record(jar_string, f"cannot scan jar: {exc}"), []


def scan_paths(
    inputs: Iterable[str | os.PathLike[str]] | str | os.PathLike[str],
    max_depth: int = 5,
    *,
    warnings: list[str] | None = None,
    auto_modid: bool = False,
    mc_version: str | None = None,
    keep_modid_downloads: bool = False,
    download_dir: str | os.PathLike[str] | None = None,
    selection_path: str | os.PathLike[str] | None = None,
    modrinth_resolver: Any = None,
    modrinth_transport: Any = None,
    sleep_fn: Any = None,
    clock_fn: Any = None,
    cancel_event: Any = None,
    log_fn: Any = None,
    resolution_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Discover and scan all JARs, returning the fixed-schema report mapping.

    Skipped filesystem entries are not stored in the fixed JSON schema.  Pass
    a ``warnings`` list to collect them; the CLI also prints them to stderr and
    includes them in ``scan_summary.md``.
    """

    collected_warnings = warnings if warnings is not None else []
    jars, discovery_warnings = discover_jars(inputs, max_depth=max_depth)
    collected_warnings.extend(discovery_warnings)

    if auto_modid:
        import time as _time

        outcomes: dict[str, ResolutionOutcome] = {}
        status = None
        if jars:
            outcomes, status = resolve_all_modids(
                jars,
                mc_version=mc_version,
                keep_downloads=keep_modid_downloads,
                download_dir=download_dir,
                selection_path=selection_path,
                resolver=modrinth_resolver,
                transport=modrinth_transport,
                sleep_fn=sleep_fn or _time.sleep,
                clock_fn=clock_fn or _time.monotonic,
                cancel_event=cancel_event,
                log_fn=log_fn,
                download_root=(
                    Path(os.fspath(download_dir)).parent if download_dir else None
                ),
            )
        if resolution_status is not None:
            if status is None:
                resolution_status.update(
                    {
                        "needs_confirmation": False,
                        "errors": [],
                        "cancelled": False,
                    }
                )
            else:
                resolution_status.update(
                    {
                        "needs_confirmation": status.needs_confirmation,
                        "errors": list(status.errors),
                        "cancelled": status.cancelled,
                        "downloads_root": status.downloads_root,
                    }
                )

        jar_records: list[dict[str, Any]] = []
        parsed_files: list[ParsedLanguageFile] = []
        for jar in jars:
            jar_text = jar.as_posix()
            record, files = scan_jar(
                jar,
                auto_modid=True,
                mc_version=mc_version,
                resolution=outcomes.get(jar_text),
            )
            jar_records.append(record)
            parsed_files.extend(files)
        jar_records.sort(key=lambda record: record["path"])
        parsed_files.sort(key=lambda parsed: (parsed.record["jar"], parsed.record["path"]))
        analysis = analyze_language_files(parsed_files)
        return build_report(jar_records, parsed_files, analysis)

    jar_records: list[dict[str, Any]] = []
    parsed_files: list[ParsedLanguageFile] = []
    for jar in jars:
        record, files = scan_jar(jar)
        jar_records.append(record)
        parsed_files.extend(files)

    jar_records.sort(key=lambda record: record["path"])
    parsed_files.sort(key=lambda parsed: (parsed.record["jar"], parsed.record["path"]))

    analysis = analyze_language_files(parsed_files)
    return build_report(jar_records, parsed_files, analysis)
