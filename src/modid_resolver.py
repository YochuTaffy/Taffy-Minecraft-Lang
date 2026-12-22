"""Deterministic local metadata and Modrinth-backed modId resolution.

This module is used only by the GUI-oriented optional scan mode.  It never
uses the model, file-name guesses, or manual free-text modIds: a modId comes
either from explicit metadata inside the JAR or from a hash-verified Modrinth
download whose real metadata was parsed and cross-validated.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import quote, urlparse
import zipfile

import httpx


MODID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
MODID_SOURCES = (
    "META-INF/mods.toml",
    "META-INF/neoforge.mods.toml",
    "fabric.mod.json",
    "mcmod.info",
    "META-INF/MANIFEST.MF",
    "modrinth_download",
    "none",
)
STANDARD_SOURCES = frozenset(MODID_SOURCES[:4])
SOURCE_PRIORITY = {source: index for index, source in enumerate(MODID_SOURCES)}
MODRINTH_BASE_URL = "https://api.modrinth.com/v2"
MODRINTH_USER_AGENT = "mc-lang-packer/1.0"
DEFAULT_DOWNLOAD_ROOT = Path(tempfile.gettempdir()) / "mc-lang-packer-downloads"
DOWNLOAD_DIR_NAME = "mc-lang-packer-downloads"
MODID_CONFIRMATION_EXIT = 3
UNABLE_TO_CONFIRM_MESSAGE = (
    "无法确认模组 ID。请检查网络连接，或确认模组文件是否完整。"
)
NESTED_JAR_REASON = "nested_jar_not_expanded"
_HIGH_MATCH_THRESHOLD = 0.80
_GENERIC_MANIFEST_TITLE_FIELDS = frozenset(
    {
        "implementationtitle",
        "specificationtitle",
        "bundlename",
        "name",
        "title",
        "displayname",
    }
)


class ModidResolutionError(RuntimeError):
    """A candidate could not be verified; resolution must stop."""


class ModidResolutionCancelled(ModidResolutionError):
    """The user cancelled search/download/confirmation."""


@dataclass
class ModClues:
    file_name: str
    names: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    versions: list[str] = field(default_factory=list)
    descriptions: list[str] = field(default_factory=list)
    dependency_ids: list[str] = field(default_factory=list)
    loaders: list[str] = field(default_factory=list)
    language_files: list[str] = field(default_factory=list)
    config_files: list[str] = field(default_factory=list)


@dataclass
class LocalInspection:
    path: Path
    modid: str | None
    source: str
    confidence: float
    candidates: list[dict[str, Any]]
    warnings: list[dict[str, str]]
    nested_jars: list[dict[str, Any]]
    clues: ModClues
    needs_confirmation: bool = False

    @property
    def needs_modrinth(self) -> bool:
        return self.modid is None and not self.candidates and not self.needs_confirmation


@dataclass
class ResolutionOutcome:
    jar_path: str
    modid: str | None
    source: str
    confidence: float
    candidates: list[dict[str, Any]] = field(default_factory=list)
    nested_jars: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)
    search_query: str | None = None
    search_results: list[dict[str, Any]] = field(default_factory=list)
    download_path: str | None = None
    needs_confirmation: bool = False
    error: str | None = None
    clues: ModClues | None = None

    def report_fields(self) -> dict[str, Any]:
        return {
            "modid": self.modid,
            "modid_source": self.source,
            "modid_candidates": copy.deepcopy(self.candidates),
            "modid_confidence": float(self.confidence),
            "modid_search_query": self.search_query,
            "modid_search_results": copy.deepcopy(self.search_results),
            "modid_download_path": self.download_path,
            "nested_jars": copy.deepcopy(self.nested_jars),
            "modid_resolution_warnings": copy.deepcopy(self.warnings),
        }


@dataclass
class ResolutionStatus:
    needs_confirmation: bool = False
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False
    downloads_root: str | None = None


def valid_modid(value: Any) -> bool:
    return isinstance(value, str) and bool(MODID_PATTERN.fullmatch(value))


def _normalise_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _levenshtein(left: str, right: str) -> int:
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    previous = list(range(len(right) + 1))
    for i, char_left in enumerate(left, 1):
        current = [i]
        for j, char_right in enumerate(right, 1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[j] + 1,
                    previous[j - 1] + (char_left != char_right),
                )
            )
        previous = current
    return previous[-1]


def name_match_value(left: str, right: str) -> bool:
    """Return True for normalized exact or high-similarity names."""

    a = _normalise_name(left)
    b = _normalise_name(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if abs(len(a) - len(b)) <= 2 and _levenshtein(a, b) <= 2:
        return True
    bigrams_a = {a[i : i + 2] for i in range(max(0, len(a) - 1))}
    bigrams_b = {b[i : i + 2] for i in range(max(0, len(b) - 1))}
    if bigrams_a and bigrams_b:
        return len(bigrams_a & bigrams_b) / len(bigrams_a | bigrams_b) >= 0.8
    return False


def _add_unique(values: list[str], value: Any) -> None:
    if isinstance(value, str):
        text = value.strip()
        if text and text not in values:
            values.append(text)


def _versions_compatible(left: str, right: str) -> bool:
    a = _normalise_name(left)
    b = _normalise_name(right)
    if not a or not b:
        return False
    # Do not use fuzzy name matching here: "2.0.0" and "1.0.0" are only one
    # edit apart yet are completely different versions.
    return a == b or a in b or b in a


def _authors_compatible(user_authors: Sequence[str], parsed_authors: Sequence[str]) -> bool:
    """Missing author evidence is okay; two present, disjoint sets are not."""

    if not user_authors or not parsed_authors:
        return True
    for user in user_authors:
        user_norm = _normalise_name(user)
        if not user_norm:
            continue
        for parsed in parsed_authors:
            parsed_norm = _normalise_name(parsed)
            if not parsed_norm:
                continue
            if (
                user_norm == parsed_norm
                or user_norm in parsed_norm
                or parsed_norm in user_norm
                or name_match_value(user, parsed)
            ):
                return True
    return False


def _manifest_fields(text: str) -> list[tuple[str, str]]:
    fields: list[tuple[str, str]] = []
    current_name: str | None = None
    current_value: list[str] = []
    for raw_line in text.splitlines():
        if raw_line.startswith(" ") and current_name is not None:
            current_value.append(raw_line[1:])
            continue
        if current_name is not None:
            fields.append((current_name, "".join(current_value).strip()))
            current_name = None
            current_value = []
        if ":" not in raw_line:
            continue
        name, value = raw_line.split(":", 1)
        current_name = name.strip()
        current_value = [value.strip()]
    if current_name is not None:
        fields.append((current_name, "".join(current_value).strip()))
    return fields


def _decode_text(raw: bytes) -> str:
    return raw.decode("utf-8-sig", errors="replace")


def _find_entry(
    entries: Sequence[tuple[str, zipfile.ZipInfo]], target: str
) -> zipfile.ZipInfo | None:
    matches = [
        info for name, info in entries if name.lower() == target.lower()
    ]
    if not matches:
        return None
    for name, info in entries:
        if name == target:
            return info
    return matches[0]


def _safe_read(archive: zipfile.ZipFile, info: zipfile.ZipInfo | None) -> bytes | None:
    if info is None:
        return None
    try:
        return archive.read(info)
    except Exception:
        return None


def _clean_display(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _split_authors(value: Any) -> list[str]:
    authors: list[str] = []
    if isinstance(value, str):
        for part in re.split(r"[;,]", value):
            _add_unique(authors, part)
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str):
                _add_unique(authors, item)
            elif isinstance(item, dict):
                _add_unique(authors, item.get("name") or item.get("author"))
    return authors


def _parse_toml_mods(text: str) -> list[dict[str, Any]]:
    """Return top-level ``[[mods]]`` tables only (never dependencies)."""

    try:
        parsed = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("mods"), list):
        return [item for item in parsed["mods"] if isinstance(item, dict)]

    # Tolerant fallback for a malformed/partially valid mods.toml: only read
    # keys while inside a top-level [[mods]] section.
    modules: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_mods = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[[") and line.endswith("]]"):
            section = line[2:-2].strip()
            in_mods = section == "mods"
            if in_mods:
                current = {}
                modules.append(current)
            else:
                current = None
            continue
        if line.startswith("[") and line.endswith("]"):
            in_mods = False
            current = None
            continue
        if not in_mods or current is None or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        value_text = raw_value.strip()
        if value_text.startswith(('"', "'")):
            quote_char = value_text[0]
            end = value_text.find(quote_char, 1)
            value = value_text[1:end] if end >= 0 else value_text[1:]
        else:
            value = value_text
        current[key] = value
    return modules


def _toml_dependency_ids(text: str) -> list[str]:
    try:
        parsed = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, TypeError):
        return []
    deps = parsed.get("dependencies") if isinstance(parsed, dict) else None
    ids: list[str] = []
    if isinstance(deps, dict):
        for entries in deps.values():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict):
                    _add_unique(ids, entry.get("modId"))
    return ids


def _toml_loader(text: str, *, default: str | None = None) -> str | None:
    try:
        parsed = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, TypeError):
        parsed = None
    loader_value = ""
    if isinstance(parsed, dict):
        loader_value = str(parsed.get("modLoader", "")).lower()
    if "neoforge" in loader_value:
        return "neoforge"
    if "javafml" in loader_value or "forge" in loader_value:
        return "forge"
    return default


def _extract_loaders(entries: Sequence[tuple[str, zipfile.ZipInfo]], texts: Mapping[str, str | None]) -> list[str]:
    loaders: list[str] = []
    fabric = _find_entry(entries, "fabric.mod.json")
    if fabric is not None:
        _add_unique(loaders, "fabric")
    mods = _find_entry(entries, "META-INF/mods.toml")
    if mods is not None:
        _add_unique(loaders, _toml_loader(texts.get("mods.toml") or "", default="forge"))
    neoforge = _find_entry(entries, "META-INF/neoforge.mods.toml")
    if neoforge is not None:
        _add_unique(loaders, "neoforge")
    mcmod = _find_entry(entries, "mcmod.info")
    if mcmod is not None:
        _add_unique(loaders, "forge")
    return [loader for loader in loaders if loader]


def inspect_jar_metadata(
    jar_path: str | os.PathLike[str],
    *,
    mc_version: str | None = None,
) -> LocalInspection:
    """Inspect one JAR locally; never guesses from its filename or path."""

    path = Path(os.path.abspath(os.fspath(jar_path)))
    clues = ModClues(file_name=path.name)
    warnings: list[dict[str, str]] = []
    nested_jars: list[dict[str, Any]] = []
    candidates_by_id: dict[str, dict[str, Any]] = {}
    standard_ids: set[str] = set()

    def warn(code: str, message: str) -> None:
        item = {"code": code, "message": message}
        if item not in warnings:
            warnings.append(item)

    def add_candidate(modid: str, source: str, confidence: float, display: str | None) -> None:
        if not valid_modid(modid):
            warn(
                "INVALID_MODID_FORMAT",
                f"{source} 中的模组 ID 格式不合法，已忽略：{modid!r}",
            )
            return
        if modid in candidates_by_id:
            existing = candidates_by_id[modid]
            if SOURCE_PRIORITY.get(source, 99) < SOURCE_PRIORITY.get(
                existing["source"], 99
            ):
                existing.update(
                    {
                        "source": source,
                        "confidence": confidence,
                        "display_name": display or existing.get("display_name"),
                        "selected": False,
                    }
                )
            elif display and not existing.get("display_name"):
                existing["display_name"] = display
            return
        candidates_by_id[modid] = {
            "modid": modid,
            "source": source,
            "confidence": confidence,
            "display_name": display,
            "selected": False,
        }

    try:
        with zipfile.ZipFile(path, "r") as archive:
            entries: list[tuple[str, zipfile.ZipInfo]] = []
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/")
                if not name or name.endswith("/"):
                    continue
                entries.append((name, info))
            entries.sort(key=lambda pair: pair[0])

            for name, info in entries:
                if name.lower().endswith(".jar"):
                    nested_jars.append(
                        {
                            "entry_path": name,
                            "size": info.file_size,
                            "parsed": False,
                            "reason": NESTED_JAR_REASON,
                        }
                    )
                if "/lang/" in name or name.startswith(("assets/", "data/", "i18n/", "locale/", "locales/", "translations/")):
                    lower = name.lower()
                    if lower.endswith((".json", ".lang", ".properties")):
                        clues.language_files.append(name)
                if lower_basename := name.rsplit("/", 1)[-1].lower():
                    if lower_basename.startswith("config_") or "/config/" in f"/{name.lower()}":
                        clues.config_files.append(name)

            texts: dict[str, str | None] = {}
            mods_info = _find_entry(entries, "META-INF/mods.toml")
            neoforge_info = _find_entry(entries, "META-INF/neoforge.mods.toml")
            fabric_info = _find_entry(entries, "fabric.mod.json")
            mcmod_info = _find_entry(entries, "mcmod.info")
            manifest_info = _find_entry(entries, "META-INF/MANIFEST.MF")
            for key, info in (
                ("mods.toml", mods_info),
                ("neoforge.mods.toml", neoforge_info),
                ("fabric.mod.json", fabric_info),
                ("mcmod.info", mcmod_info),
                ("MANIFEST.MF", manifest_info),
            ):
                raw = _safe_read(archive, info)
                texts[key] = _decode_text(raw) if raw is not None else None

            # ---- META-INF/mods.toml and neoforge.mods.toml ----
            for key, source in (
                ("mods.toml", "META-INF/mods.toml"),
                ("neoforge.mods.toml", "META-INF/neoforge.mods.toml"),
            ):
                text = texts.get(key)
                if text is None:
                    continue
                modules = _parse_toml_mods(text)
                if not modules:
                    warn("MODS_TOML_NO_MODS", f"{source} 中没有可读取的 [[mods]] 段。")
                for module in modules:
                    modid = module.get("modId")
                    display = _clean_display(module.get("displayName"))
                    if isinstance(modid, str) and modid.strip():
                        add_candidate(modid.strip(), source, 1.0, display)
                        standard_ids.add(modid.strip())
                    else:
                        warn("MISSING_MODID", f"{source} 的 [[mods]] 段缺少 modId。")
                    _add_unique(clues.names, display)
                    clues.authors.extend(
                        author
                        for author in _split_authors(module.get("authors"))
                        if author not in clues.authors
                    )
                    _add_unique(clues.versions, module.get("version"))
                    _add_unique(clues.descriptions, module.get("description"))
                clues.dependency_ids.extend(
                    dep
                    for dep in _toml_dependency_ids(text)
                    if dep not in clues.dependency_ids
                )

            # ---- fabric.mod.json ----
            if texts.get("fabric.mod.json") is not None:
                try:
                    payload = json.loads(texts["fabric.mod.json"] or "")
                except (json.JSONDecodeError, ValueError, TypeError):
                    payload = None
                    warn("FABRIC_JSON_INVALID", "fabric.mod.json 不是合法 JSON，已忽略。")
                if isinstance(payload, dict):
                    modid = payload.get("id")
                    display = _clean_display(payload.get("name"))
                    if isinstance(modid, str) and modid.strip():
                        add_candidate(modid.strip(), "fabric.mod.json", 1.0, display)
                        standard_ids.add(modid.strip())
                    else:
                        warn("MISSING_MODID", "fabric.mod.json 缺少有效的 id 字段。")
                    _add_unique(clues.names, display)
                    clues.authors.extend(
                        author
                        for author in _split_authors(payload.get("authors"))
                        if author not in clues.authors
                    )
                    _add_unique(clues.versions, payload.get("version"))
                    _add_unique(clues.descriptions, payload.get("description"))
                    depends = payload.get("depends")
                    if isinstance(depends, dict):
                        for dep in depends:
                            _add_unique(clues.dependency_ids, dep)

            # ---- mcmod.info ----
            if texts.get("mcmod.info") is not None:
                try:
                    payload = json.loads(texts["mcmod.info"] or "")
                except (json.JSONDecodeError, ValueError, TypeError):
                    payload = None
                    warn("MCMOD_INFO_INVALID", "mcmod.info 不是合法 JSON，已忽略。")
                if isinstance(payload, list):
                    for item in payload:
                        if not isinstance(item, dict):
                            continue
                        modid = item.get("modid")
                        display = _clean_display(item.get("name"))
                        if isinstance(modid, str) and modid.strip():
                            add_candidate(modid.strip(), "mcmod.info", 1.0, display)
                            standard_ids.add(modid.strip())
                        _add_unique(clues.names, display)
                        clues.authors.extend(
                            author
                            for author in _split_authors(
                                item.get("authorList", item.get("author"))
                            )
                            if author not in clues.authors
                        )
                        _add_unique(clues.versions, item.get("version"))
                        _add_unique(clues.descriptions, item.get("description"))
                        deps = item.get("dependencies") or item.get("dependants")
                        if isinstance(deps, list):
                            for dep in deps:
                                if isinstance(dep, str):
                                    _add_unique(clues.dependency_ids, dep)
                elif payload is not None:
                    warn("MCMOD_INFO_NOT_ARRAY", "mcmod.info 顶层不是数组，已忽略。")

            # ---- MANIFEST.MF ----
            manifest_text = texts.get("MANIFEST.MF")
            manifest_values: list[tuple[str, str]] = []
            standard_names = list(clues.names)
            if manifest_text is not None:
                manifest_values = _manifest_fields(manifest_text)
                for field_name, field_value in manifest_values:
                    norm_field = _normalise_name(field_name)
                    if norm_field in _GENERIC_MANIFEST_TITLE_FIELDS:
                        _add_unique(clues.names, field_value)
                    if norm_field in {
                        "specificationvendor",
                        "implementationvendor",
                        "bundlevendor",
                    }:
                        clues.authors.extend(
                            author
                            for author in _split_authors(field_value)
                            if author not in clues.authors
                        )
                    if norm_field in {
                        "specificationversion",
                        "implementationversion",
                        "bundleversion",
                    }:
                        _add_unique(clues.versions, field_value)
                for field_name, field_value in manifest_values:
                    normalized = _normalise_name(field_name)
                    if "modid" in normalized:
                        if valid_modid(field_value):
                            add_candidate(
                                field_value,
                                "META-INF/MANIFEST.MF",
                                0.75,
                                _clean_display(field_value),
                            )
                        elif field_value:
                            warn(
                                "INVALID_MANIFEST_MODID",
                                f"META-INF/MANIFEST.MF 的 {field_name} 字段值不是合法的模组 ID，已忽略。",
                            )

                # Generic title fields are never silently treated as modIds.
                for field_name, field_value in manifest_values:
                    norm_field = _normalise_name(field_name)
                    if norm_field not in _GENERIC_MANIFEST_TITLE_FIELDS:
                        continue
                    if not standard_ids and valid_modid(field_value):
                        other_values = [
                            other_value
                            for other_name, other_value in manifest_values
                            if _normalise_name(other_name)
                            not in _GENERIC_MANIFEST_TITLE_FIELDS
                            and (other_name, other_value) != (field_name, field_value)
                        ] + [
                            clue
                            for clue in (
                                standard_names
                                + clues.authors
                                + clues.versions
                                + clues.dependency_ids
                            )
                            if clue != field_value
                        ]
                        consistent = any(
                            name_match_value(field_value, other)
                            or _normalise_name(field_value)
                            == _normalise_name(other)
                            for other in other_values
                        )
                        if consistent:
                            add_candidate(
                                field_value,
                                "META-INF/MANIFEST.MF",
                                0.75,
                                _clean_display(field_value),
                            )
                            continue
                    if field_value:
                        warn(
                            "MANIFEST_TITLE_NOT_MODID",
                            f"META-INF/MANIFEST.MF 中的 {field_name} 不是模组 ID，已忽略。",
                        )

            clues.loaders = _extract_loaders(entries, texts)
            clues.language_files = sorted(set(clues.language_files))
            clues.config_files = sorted(set(clues.config_files))

            candidates = list(candidates_by_id.values())
            # Preserve deterministic source/id ordering.
            candidates.sort(
                key=lambda item: (
                    SOURCE_PRIORITY.get(item["source"], 99),
                    item["modid"],
                )
            )
            if len(candidates) == 1:
                chosen = candidates[0]
                chosen["selected"] = True
                return LocalInspection(
                    path=path,
                    modid=chosen["modid"],
                    source=chosen["source"],
                    confidence=float(chosen["confidence"]),
                    candidates=candidates,
                    warnings=warnings,
                    nested_jars=nested_jars,
                    clues=clues,
                )
            if len(candidates) > 1:
                warn(
                    "MODID_CONFLICT",
                    "本地元数据中发现多个不同的候选模组 ID，需要用户确认，未自动选择。",
                )
                return LocalInspection(
                    path=path,
                    modid=None,
                    source="none",
                    confidence=0.0,
                    candidates=candidates,
                    warnings=warnings,
                    nested_jars=nested_jars,
                    clues=clues,
                    needs_confirmation=True,
                )
            return LocalInspection(
                path=path,
                modid=None,
                source="none",
                confidence=0.0,
                candidates=[],
                warnings=warnings,
                nested_jars=nested_jars,
                clues=clues,
            )
    except zipfile.BadZipFile as exc:
        raise ModidResolutionError("无效的 JAR 文件") from exc
    except OSError as exc:
        raise ModidResolutionError(f"无法读取模组文件：{exc}") from exc


def build_search_query(clues: ModClues, mc_version: str | None) -> str:
    name = clues.names[0] if clues.names else ""
    if not name:
        stem = clues.file_name
        name = re.sub(r"\.jar$", "", stem, flags=re.I)
        name = re.sub(r"^\[[^\]]*\]\s*", "", name)
    version = next(
        (
            value
            for value in clues.versions
            if value and "${" not in value and not value.startswith("$")
        ),
        "",
    )
    loader = clues.loaders[0] if clues.loaders else ""
    parts = [part for part in (name, version, mc_version or "", loader) if part]
    return " ".join(parts)


def _search_result_projection(
    hit: Mapping[str, Any], score: float
) -> dict[str, Any]:
    return {
        "project_id": str(hit.get("project_id") or hit.get("id") or ""),
        "slug": str(hit.get("slug") or ""),
        "title": str(hit.get("title") or ""),
        "description": str(hit.get("description") or ""),
        "loaders": list(hit.get("loaders") or []),
        "game_versions": list(hit.get("game_versions") or []),
        "downloaded_modid": None,
        "match_score": round(float(score), 4),
    }


def search_match_score(
    hit: Mapping[str, Any],
    clues: ModClues,
    mc_version: str | None,
) -> float:
    title = str(hit.get("title") or "")
    clue_names = list(clues.names)
    stem = re.sub(r"\.jar$", "", clues.file_name, flags=re.I)
    clue_names.append(stem)
    name_match = 1 if any(
        name_match_value(title, clue)
        for clue in clue_names
        if clue
    ) else 0
    project_loaders = {str(value).lower() for value in hit.get("loaders") or []}
    clue_loaders = {value.lower() for value in clues.loaders}
    loader_match = 1 if project_loaders & clue_loaders else 0
    versions = {str(value) for value in hit.get("game_versions") or []}
    version_match = 1 if mc_version and mc_version in versions else 0
    return round(name_match * 0.5 + loader_match * 0.3 + version_match * 0.2, 4)


def _is_auxiliary_file(file_info: Mapping[str, Any]) -> bool:
    name = str(file_info.get("filename") or "").lower()
    return any(
        token in name
        for token in ("-sources.jar", "-javadoc.jar", "-dev.jar", "-api.jar")
    )


def _file_selection_score(
    file_info: Mapping[str, Any], user_file_name: str
) -> int:
    score = 0
    if file_info.get("primary") is True:
        score += 10
    if _is_auxiliary_file(file_info):
        score -= 20
    filename = str(file_info.get("filename") or "")
    if filename:
        if filename.casefold() == user_file_name.casefold():
            score += 5
        elif name_match_value(filename, user_file_name):
            score += 2
    return score


class ModrinthResolver:
    """Serial Modrinth search -> version -> download -> hash -> metadata parser."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
        base_url: str = MODRINTH_BASE_URL,
        user_agent: str = MODRINTH_USER_AGENT,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_base: float = 0.25,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        cancel_event: threading.Event | None = None,
        download_root: str | os.PathLike[str] | None = None,
        download_dir: str | os.PathLike[str] | None = None,
        retain_downloads: bool = False,
        log_fn: Callable[[str], None] | None = None,
        max_search_results: int = 5,
        max_candidates: int = 5,
        low_remaining_threshold: int = 10,
        max_proactive_wait: float = 2.0,
    ) -> None:
        self.user_agent = user_agent
        self.base_url = base_url.rstrip("/")
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = max(0.0, float(backoff_base))
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.cancel_event = cancel_event
        self.retain_downloads = bool(retain_downloads)
        self.log_fn = log_fn or (lambda message: None)
        self.max_search_results = max(1, min(5, int(max_search_results)))
        self.max_candidates = max(1, int(max_candidates))
        self.low_remaining_threshold = max(0, int(low_remaining_threshold))
        self.max_proactive_wait = max(0.0, float(max_proactive_wait))
        self._owns_client = client is None
        if client is None:
            self.client = httpx.Client(
                base_url=self.base_url,
                headers={
                    "User-Agent": self.user_agent,
                    "Accept": "application/json",
                },
                timeout=timeout,
                transport=transport,
                follow_redirects=True,
            )
        else:
            self.client = client
        root = Path(download_root) if download_root is not None else DEFAULT_DOWNLOAD_ROOT
        if download_dir is not None:
            self.workspace = Path(download_dir).resolve()
            self.workspace.mkdir(parents=True, exist_ok=True)
        else:
            root.mkdir(parents=True, exist_ok=True)
            self.workspace = Path(tempfile.mkdtemp(prefix="job-", dir=root)).resolve()
        self.workspace_root = root
        self._rate_remaining: int | None = None
        self._rate_reset_at: float | None = None
        self._created_files: list[Path] = []
        self.sleep_calls: list[float] = []
        self.request_log: list[str] = []
        self.last_search_query: str | None = None
        self.last_search_results: list[dict[str, Any]] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> "ModrinthResolver":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _log(self, message: str) -> None:
        self.log_fn(message)

    def _check_cancel(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise ModidResolutionCancelled("Modrinth 模组 ID 识别已取消。")

    def _sleep(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        if delay <= 0:
            return
        self.sleep_calls.append(delay)
        self.sleep_fn(delay)
        self._check_cancel()

    def _reset_delay(self, value: Any) -> float | None:
        if value is None:
            return None
        try:
            parsed = float(str(value).strip())
        except (TypeError, ValueError):
            return None
        if parsed <= 0:
            return 0.0
        if parsed > 2_000_000_000:
            return max(0.0, parsed - time.time())
        return parsed

    def _update_rate_limits(self, response: httpx.Response) -> None:
        remaining_raw = response.headers.get("X-Ratelimit-Remaining")
        if remaining_raw is not None:
            try:
                self._rate_remaining = int(str(remaining_raw).strip())
            except (TypeError, ValueError):
                pass
        reset_delay = self._reset_delay(response.headers.get("X-Ratelimit-Reset"))
        if reset_delay is not None:
            self._rate_reset_at = self.clock_fn() + reset_delay

    def _maybe_throttle(self) -> None:
        if (
            self._rate_remaining is not None
            and self._rate_remaining <= self.low_remaining_threshold
            and self._rate_reset_at is not None
        ):
            remaining = self._rate_reset_at - self.clock_fn()
            if remaining > 0:
                self._log("Modrinth 请求余量较低，主动降低请求频率……")
                self._sleep(min(remaining, self.max_proactive_wait))

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        attempts = 0
        while True:
            self._check_cancel()
            self._maybe_throttle()
            try:
                response = self.client.request(method, path, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                attempts += 1
                if attempts > self.max_retries:
                    raise ModidResolutionError(
                        f"Modrinth 请求失败：{type(exc).__name__}"
                    ) from exc
                self._sleep(self.backoff_base * (2 ** (attempts - 1)))
                continue
            self._update_rate_limits(response)
            if response.status_code == 429:
                attempts += 1
                if attempts > self.max_retries:
                    raise ModidResolutionError("Modrinth 请求被限流，重试次数已用尽。")
                if self._rate_reset_at is not None:
                    delay = max(0.0, self._rate_reset_at - self.clock_fn()) + 0.05
                else:
                    delay = self.backoff_base * (2 ** (attempts - 1))
                self._log("Modrinth 返回 429，等待限流窗口重置后重试……")
                self._sleep(max(delay, 0.05))
                continue
            if response.status_code >= 500:
                attempts += 1
                if attempts > self.max_retries:
                    raise ModidResolutionError(
                        f"Modrinth 服务暂时不可用（HTTP {response.status_code}）。"
                    )
                self._sleep(self.backoff_base * (2 ** (attempts - 1)))
                continue
            if response.status_code >= 400:
                raise ModidResolutionError(
                    f"Modrinth 请求失败（HTTP {response.status_code}）。"
                )
            return response

    def search(self, query: str) -> list[dict[str, Any]]:
        self._check_cancel()
        self.request_log.append("search")
        response = self._request(
            "GET",
            "/search",
            params={"query": query, "limit": self.max_search_results},
        )
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise ModidResolutionError("Modrinth 搜索返回了无法解析的 JSON。") from exc
        hits = payload.get("hits") if isinstance(payload, dict) else None
        if not isinstance(hits, list):
            raise ModidResolutionError("Modrinth 搜索响应缺少 hits 列表。")
        results: list[dict[str, Any]] = []
        for hit in hits[: self.max_search_results]:
            if isinstance(hit, dict):
                results.append(dict(hit))
        return results

    def versions(self, project_id: str) -> list[dict[str, Any]]:
        self._check_cancel()
        self.request_log.append(f"versions:{project_id}")
        response = self._request(
            "GET",
            f"/project/{quote(str(project_id), safe='')}/version",
        )
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise ModidResolutionError("Modrinth 版本列表返回了无法解析的 JSON。") from exc
        if not isinstance(payload, list):
            raise ModidResolutionError("Modrinth 版本列表响应不是数组。")
        return [item for item in payload if isinstance(item, dict)]

    def _version_file_options(
        self,
        versions: Sequence[Mapping[str, Any]],
        clues: ModClues,
        mc_version: str | None,
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        clue_loaders = {loader.lower() for loader in clues.loaders}
        options: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for raw_version in versions:
            version = dict(raw_version)
            game_versions = [str(item) for item in version.get("game_versions") or []]
            loaders = [str(item).lower() for item in version.get("loaders") or []]
            if mc_version and mc_version not in game_versions:
                continue
            if clue_loaders and not (clue_loaders & set(loaders)):
                continue
            files = [item for item in version.get("files") or [] if isinstance(item, dict)]
            if not files:
                continue
            files.sort(
                key=lambda item: (_file_selection_score(item, clues.file_name), item.get("filename") or ""),
                reverse=True,
            )
            options.append((version, files[0]))
        if len(options) > self.max_candidates:
            options = options[: self.max_candidates]
        return options

    def _download_verified(
        self, file_info: Mapping[str, Any]
    ) -> tuple[Path, bytes]:
        url = str(file_info.get("url") or "")
        if not url:
            raise ModidResolutionError("Modrinth 版本文件缺少下载 URL。")
        hashes = file_info.get("hashes")
        if not isinstance(hashes, dict):
            raise ModidResolutionError("Modrinth 版本文件缺少哈希信息。")
        sha1 = hashes.get("sha1")
        sha512 = hashes.get("sha512")
        if not sha1 and not sha512:
            raise ModidResolutionError("Modrinth 版本文件没有可用的哈希。")
        filename = Path(str(file_info.get("filename") or "candidate.jar")).name
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "candidate.jar"
        target = self.workspace / f"candidate-{len(self._created_files) + 1}-{safe_name}"
        attempts = 0
        while True:
            self._check_cancel()
            self._log("正在下载候选版本文件以确认模组 ID……")
            self.request_log.append("download")
            try:
                response = self._request("GET", url)
                content = response.content
            except ModidResolutionError:
                attempts += 1
                if attempts > self.max_retries:
                    raise
                self._sleep(self.backoff_base * (2 ** (attempts - 1)))
                continue
            self._check_cancel()
            actual_sha1 = hashlib.sha1(content).hexdigest()
            actual_sha512 = hashlib.sha512(content).hexdigest()
            hash_ok = (
                (sha1 and actual_sha1 == str(sha1).lower())
                or (sha512 and actual_sha512 == str(sha512).lower())
            )
            if not hash_ok:
                attempts += 1
                self._log("候选文件哈希校验未通过，准备有限重试……")
                if attempts > self.max_retries:
                    raise ModidResolutionError("候选文件哈希校验失败。")
                self._sleep(self.backoff_base * (2 ** (attempts - 1)))
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            self._created_files.append(target)
            return target, content

    def _delete_workspace_files(self) -> None:
        for path in list(self._created_files):
            try:
                path.unlink()
            except OSError:
                pass
        self._created_files.clear()
        self._remove_empty_workspace()

    def _remove_empty_workspace(self) -> None:
        try:
            if self.workspace.is_dir() and not any(self.workspace.iterdir()):
                self.workspace.rmdir()
        except OSError:
            pass

    def cleanup_downloads(self) -> None:
        self._delete_workspace_files()

    def resolve_local_fallback(
        self,
        jar_path: str | os.PathLike[str],
        clues: ModClues,
        mc_version: str | None = None,
    ) -> ResolutionOutcome:
        """Search/download/hash/parse/validate without trusting slug/project_id."""

        jar_path_text = Path(os.path.abspath(os.fspath(jar_path))).as_posix()
        self._check_cancel()
        query = build_search_query(clues, mc_version)
        self._log("本地未找到模组 ID，正在通过 Modrinth 查询……")
        try:
            hits = self.search(query)
            scored: list[tuple[dict[str, Any], float]] = []
            for hit in hits:
                scored.append((hit, search_match_score(hit, clues, mc_version)))
            scored.sort(key=lambda pair: (-pair[1], str(pair[0].get("project_id") or "")))
            search_results = [
                _search_result_projection(hit, score) for hit, score in scored
            ]
            self.last_search_query = query
            self.last_search_results = search_results
            high = [
                (hit, score)
                for hit, score in scored
                if score >= _HIGH_MATCH_THRESHOLD
            ]
            if not high:
                raise ModidResolutionError(UNABLE_TO_CONFIRM_MESSAGE)
            evaluated_projects = high[: self.max_candidates]
            candidates: list[dict[str, Any]] = []
            failures: list[str] = []
            result_by_project = {
                str(item.get("project_id") or ""): item for item in search_results
            }
            for hit, hit_score in evaluated_projects:
                self._check_cancel()
                project_id = str(hit.get("project_id") or hit.get("id") or "")
                slug = str(hit.get("slug") or "")
                title = str(hit.get("title") or "")
                if not project_id:
                    failures.append("Modrinth 候选项目缺少 project_id。")
                    continue
                try:
                    versions = self.versions(project_id)
                except ModidResolutionError as exc:
                    failures.append(str(exc))
                    continue
                options = self._version_file_options(versions, clues, mc_version)
                if not options:
                    failures.append("候选项目没有匹配当前游戏版本和加载器的版本文件。")
                    continue
                for version, file_info in options:
                    self._check_cancel()
                    parsed_id: str | None = None
                    local_download: LocalInspection | None = None
                    download_path: Path | None = None
                    try:
                        download_path, _content = self._download_verified(file_info)
                        self._check_cancel()
                        local_download = inspect_jar_metadata(download_path, mc_version=mc_version)
                        self._check_cancel()
                        parsed_id = local_download.modid if valid_modid(local_download.modid) else None
                        if parsed_id is None:
                            failures.append("下载文件无法解析出真实模组 ID。")
                            continue
                        result = result_by_project.get(project_id)
                        if result is not None:
                            # The file was downloaded and parsed; record the
                            # real parsed id even if later cross-validation
                            # rejects it for automatic adoption.
                            result["downloaded_modid"] = parsed_id
                        # The real id must be cross-validated, never derived from
                        # the Modrinth slug/project_id.
                        user_stem = re.sub(r"\.jar$", "", clues.file_name, flags=re.I)
                        parsed_names = list(local_download.clues.names)
                        title_norm = _normalise_name(title)
                        title_ok = any(
                            name_match_value(title, name)
                            for name in parsed_names
                            if name
                        )
                        if not title_ok and title_norm:
                            title_ok = (
                                title_norm in _normalise_name(user_stem)
                                or title_norm
                                in _normalise_name(local_download.clues.file_name)
                                or any(
                                    name_match_value(title, name)
                                    for name in clues.names
                                    if name
                                )
                            )
                        parsed_loaders = {
                            item.lower() for item in local_download.clues.loaders
                        }
                        version_loaders = {
                            str(item).lower() for item in version.get("loaders") or []
                        }
                        loader_ok = bool(parsed_loaders & version_loaders) if parsed_loaders else True
                        clue_loader_ok = bool(
                            {item.lower() for item in clues.loaders} & version_loaders
                        ) if clues.loaders else True
                        authors_ok = _authors_compatible(
                            clues.authors, local_download.clues.authors
                        )
                        version_number = str(version.get("version_number") or "")
                        parsed_versions = [
                            item
                            for item in local_download.clues.versions
                            if item and "${" not in item and not item.startswith("$")
                        ]
                        version_ok = bool(mc_version) and mc_version in [
                            str(item) for item in version.get("game_versions") or []
                        ]
                        user_versions = [
                            item
                            for item in clues.versions
                            if item
                            and "${" not in item
                            and not item.startswith("$")
                        ]
                        if user_versions:
                            version_ok = version_ok and bool(version_number) and any(
                                _versions_compatible(version_number, item)
                                for item in user_versions
                            )
                        elif parsed_versions:
                            version_ok = version_ok and bool(version_number) and any(
                                _versions_compatible(version_number, item)
                                for item in parsed_versions
                            )
                        else:
                            version_ok = version_ok and bool(version_number) and (
                                _normalise_name(version_number)
                                in _normalise_name(
                                    user_stem
                                    + " "
                                    + str(file_info.get("filename") or "")
                                )
                            )
                        if not (
                            title_ok
                            and authors_ok
                            and loader_ok
                            and clue_loader_ok
                            and version_ok
                        ):
                            failures.append("Modrinth 项目线索与下载文件元数据不一致，已拒绝自动采用。")
                            continue
                        candidate = {
                            "modid": parsed_id,
                            "source": "modrinth_download",
                            "confidence": 0.95,
                            "display_name": title or (local_download.clues.names or [parsed_id])[0],
                            "selected": False,
                            "project_id": project_id,
                            "slug": slug,
                            "title": title,
                            "match_score": round(float(hit_score), 4),
                            "loaders": list(version.get("loaders") or hit.get("loaders") or []),
                            "game_versions": list(
                                version.get("game_versions")
                                or hit.get("game_versions")
                                or []
                            ),
                            "file_version": version_number,
                            "file_name": str(file_info.get("filename") or ""),
                            "version_id": str(version.get("id") or ""),
                            "project_url": f"https://modrinth.com/mod/{slug or project_id}",
                            "download_path": str(download_path),
                        }
                        # Preserve explicitly localized fields if the data
                        # source supplied them; never auto-translate an English
                        # title into a Chinese display name.
                        for extra_key in (
                            "display_name_zh",
                            "title_zh",
                            "localized_title",
                            "chinese_name",
                            "cn_name",
                            "name_zh",
                            "translations",
                        ):
                            if extra_key in candidate:
                                continue
                            for source_obj in (hit, version):
                                if isinstance(source_obj, Mapping) and extra_key in source_obj:
                                    candidate[extra_key] = copy.deepcopy(source_obj[extra_key])
                                    break
                        candidates.append(candidate)
                    except ModidResolutionCancelled:
                        raise
                    except ModidResolutionError as exc:
                        failures.append(str(exc))
                        continue
                    if len(candidates) > self.max_candidates:
                        break

            if not candidates:
                message = UNABLE_TO_CONFIRM_MESSAGE
                if failures:
                    message += " " + failures[-1]
                raise ModidResolutionError(message)

            auto_ok = (
                len(evaluated_projects) == 1
                and len(options) == 1
                and len(candidates) == 1
                and not failures
            )
            if auto_ok:
                self._check_cancel()
                chosen = candidates[0]
                chosen["selected"] = True
                download_path_text = None
                if self.retain_downloads and chosen.get("download_path"):
                    download_path_text = chosen["download_path"]
                else:
                    self.cleanup_downloads()
                for candidate in candidates:
                    candidate.pop("download_path", None)
                self._log(f"已确认模组 ID：{chosen['modid']}")
                return ResolutionOutcome(
                    jar_path=jar_path_text,
                    modid=chosen["modid"],
                    source="modrinth_download",
                    confidence=0.95,
                    candidates=candidates,
                    nested_jars=local_download.nested_jars if local_download else [],
                    warnings=list(local_download.warnings) if local_download else [],
                    search_query=query,
                    search_results=search_results,
                    download_path=download_path_text,
                    clues=local_download.clues if local_download else clues,
                )

            # Ambiguity or partial validation failures: never auto-adopt.
            self.cleanup_downloads()
            for candidate in candidates:
                candidate.pop("download_path", None)
            if not failures:
                self._log("发现多个候选模组 ID，需要用户确认，未自动选择。")
                return ResolutionOutcome(
                    jar_path=jar_path_text,
                    modid=None,
                    source="none",
                    confidence=0.0,
                    candidates=candidates,
                    nested_jars=local_download.nested_jars if local_download else [],
                    warnings=list(local_download.warnings) if local_download else [],
                    search_query=query,
                    search_results=search_results,
                    needs_confirmation=True,
                    clues=local_download.clues if local_download else clues,
                )
            if len(candidates) > 1 or len(evaluated_projects) > 1 or failures:
                raise ModidResolutionError(
                    UNABLE_TO_CONFIRM_MESSAGE
                    if not candidates
                    else "Modrinth 存在多个候选项目/版本/模组 ID，需要用户确认，未自动选择。"
                )
            raise ModidResolutionError(UNABLE_TO_CONFIRM_MESSAGE)
        except ModidResolutionCancelled:
            self.cleanup_downloads()
            raise
        except ModidResolutionError:
            self.cleanup_downloads()
            raise
        except Exception:
            self.cleanup_downloads()
            raise


def _candidate_matches(chosen: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
    if str(chosen.get("modid") or "") != str(candidate.get("modid") or ""):
        return False
    chosen_source = chosen.get("source")
    if chosen_source and candidate.get("source") != chosen_source:
        return False
    for key in ("project_id", "file_name", "file_version", "version_id", "slug"):
        value = chosen.get(key)
        if value is not None and candidate.get(key) not in (None, value):
            return False
    return True


def load_modid_selection(path: str | os.PathLike[str]) -> dict[str, dict[str, Any]]:
    raw_path = Path(path)
    try:
        payload = json.loads(raw_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModidResolutionError(f"无法读取模组 ID 选择文件：{exc}") from exc
    selections = payload.get("selections") if isinstance(payload, dict) else None
    if not isinstance(selections, list):
        raise ModidResolutionError("模组 ID 选择文件格式不正确。")
    result: dict[str, dict[str, Any]] = {}
    for item in selections:
        if isinstance(item, dict) and isinstance(item.get("jar"), str):
            result[item["jar"]] = item
    return result


def _apply_selection(
    inspection: LocalInspection,
    selection: Mapping[str, Any],
) -> ResolutionOutcome:
    jar_text = inspection.path.as_posix()
    chosen = selection.get("chosen")
    if not isinstance(chosen, Mapping):
        raise ModidResolutionError("模组 ID 选择缺少选中候选。")
    modid = chosen.get("modid")
    source = chosen.get("source")
    if not valid_modid(modid) or source not in MODID_SOURCES or source == "none":
        raise ModidResolutionError("选中的模组 ID 或来源不合法。")
    raw_candidates = selection.get("candidates")
    if not isinstance(raw_candidates, list) or not raw_candidates:
        raw_candidates = inspection.candidates
    candidates = [copy.deepcopy(item) for item in raw_candidates if isinstance(item, dict)]
    for candidate in candidates:
        candidate["selected"] = _candidate_matches(chosen, candidate)
    if not any(item.get("selected") for item in candidates):
        candidates.append(
            {
                **dict(chosen),
                "selected": True,
            }
        )
        for candidate in candidates[:-1]:
            candidate["selected"] = False
    warnings = selection.get("modid_resolution_warnings")
    if not isinstance(warnings, list):
        warnings = inspection.warnings
    nested = selection.get("nested_jars")
    if not isinstance(nested, list):
        nested = inspection.nested_jars
    confidence = chosen.get("confidence")
    try:
        confidence_value = float(confidence)
    except (TypeError, ValueError):
        confidence_value = 0.95 if source == "modrinth_download" else 0.75
    download_path = selection.get("modid_download_path")
    if source != "modrinth_download":
        download_path = None
    elif not (isinstance(download_path, str) and Path(download_path).is_file()):
        download_path = None
    return ResolutionOutcome(
        jar_path=jar_text,
        modid=str(modid),
        source=str(source),
        confidence=confidence_value,
        candidates=candidates,
        nested_jars=copy.deepcopy(nested),
        warnings=copy.deepcopy(warnings),
        search_query=selection.get("modid_search_query"),
        search_results=copy.deepcopy(selection.get("modid_search_results") or []),
        download_path=download_path,
        clues=inspection.clues,
    )


def _local_outcome(inspection: LocalInspection) -> ResolutionOutcome:
    return ResolutionOutcome(
        jar_path=inspection.path.as_posix(),
        modid=inspection.modid,
        source=inspection.source if inspection.source in MODID_SOURCES else "none",
        confidence=inspection.confidence,
        candidates=copy.deepcopy(inspection.candidates),
        nested_jars=copy.deepcopy(inspection.nested_jars),
        warnings=copy.deepcopy(inspection.warnings),
        needs_confirmation=inspection.needs_confirmation,
        clues=inspection.clues,
    )


def resolve_all_modids(
    jars: Sequence[str | os.PathLike[str]],
    *,
    mc_version: str | None = None,
    keep_downloads: bool = False,
    download_dir: str | os.PathLike[str] | None = None,
    selection_path: str | os.PathLike[str] | None = None,
    resolver: ModrinthResolver | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    cancel_event: threading.Event | None = None,
    log_fn: Callable[[str], None] | None = None,
    max_retries: int = 3,
    backoff_base: float = 0.25,
    download_root: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, ResolutionOutcome], ResolutionStatus]:
    """Resolve every JAR serially; Modrinth is always one request at a time."""

    log = log_fn or (lambda message: None)
    selections = load_modid_selection(selection_path) if selection_path else {}
    status = ResolutionStatus()
    outcomes: dict[str, ResolutionOutcome] = {}
    jar_paths = [Path(os.path.abspath(os.fspath(jar))) for jar in jars]
    network_resolver = resolver
    owns_resolver = False
    max_network_candidates = 5
    try:
        log("正在读取模组元数据……")
        for jar_path in jar_paths:
            if cancel_event is not None and cancel_event.is_set():
                status.cancelled = True
                break
            jar_text = jar_path.as_posix()
            try:
                inspection = inspect_jar_metadata(jar_path, mc_version=mc_version)
            except ModidResolutionError as exc:
                outcomes[jar_text] = ResolutionOutcome(
                    jar_path=jar_text,
                    modid=None,
                    source="none",
                    confidence=0.0,
                    warnings=[{"code": "METADATA_READ_FAILED", "message": str(exc)}],
                    error=str(exc),
                )
                status.errors.append(str(exc))
                log(str(exc))
                continue
            selection = selections.get(jar_text)
            if selection is not None:
                try:
                    outcome = _apply_selection(inspection, selection)
                except ModidResolutionError as exc:
                    outcome = _local_outcome(inspection)
                    outcome.modid = None
                    outcome.source = "none"
                    outcome.confidence = 0.0
                    outcome.error = str(exc)
                    status.errors.append(str(exc))
                outcomes[jar_text] = outcome
                if outcome.needs_confirmation:
                    status.needs_confirmation = True
                if outcome.modid:
                    if outcome.source == "modrinth_download":
                        log(f"已确认模组 ID：{outcome.modid}")
                    else:
                        log(f"已从 {outcome.source} 识别模组 ID：{outcome.modid}")
                continue

            if inspection.modid is not None:
                outcome = _local_outcome(inspection)
                outcomes[jar_text] = outcome
                log(f"已从 {outcome.source} 识别模组 ID：{outcome.modid}")
                continue
            if inspection.needs_confirmation:
                outcome = _local_outcome(inspection)
                outcomes[jar_text] = outcome
                status.needs_confirmation = True
                log("发现多个候选模组 ID，需要用户确认，未自动选择。")
                continue

            # Local metadata did not yield an ID: only Modrinth may be used.
            if network_resolver is None:
                # Each jar remains independent, but the resolver is shared so
                # rate-limit state and the serial queue are shared.
                network_resolver = ModrinthResolver(
                    transport=transport,
                    download_root=download_root,
                    download_dir=download_dir,
                    retain_downloads=keep_downloads,
                    sleep_fn=sleep_fn,
                    clock_fn=clock_fn,
                    cancel_event=cancel_event,
                    log_fn=log,
                    max_retries=max_retries,
                    backoff_base=backoff_base,
                )
                owns_resolver = True
            try:
                outcome = network_resolver.resolve_local_fallback(
                    jar_path, inspection.clues, mc_version
                )
                # Preserve non-network warnings/nested data from the user JAR.
                if not outcome.nested_jars:
                    outcome.nested_jars = copy.deepcopy(inspection.nested_jars)
                outcomes[jar_text] = outcome
                if outcome.needs_confirmation:
                    status.needs_confirmation = True
                status.downloads_root = str(network_resolver.workspace_root)
            except ModidResolutionCancelled:
                status.cancelled = True
                outcomes[jar_text] = ResolutionOutcome(
                    jar_path=jar_text,
                    modid=None,
                    source="none",
                    confidence=0.0,
                    warnings=[],
                    error="任务已取消，未写入最终模组 ID。",
                )
                break
            except ModidResolutionError as exc:
                search_results = (
                    copy.deepcopy(network_resolver.last_search_results)
                    if network_resolver is not None
                    else []
                )
                search_query = (
                    network_resolver.last_search_query
                    if network_resolver is not None
                    else None
                ) or build_search_query(inspection.clues, mc_version)
                outcome = ResolutionOutcome(
                    jar_path=jar_text,
                    modid=None,
                    source="none",
                    confidence=0.0,
                    warnings=[{"code": "MODRINTH_RESOLUTION_FAILED", "message": str(exc)}],
                    search_query=search_query,
                    search_results=search_results,
                    error=str(exc),
                )
                outcomes[jar_text] = outcome
                status.errors.append(str(exc))
                log(str(exc))

        if status.cancelled or status.needs_confirmation or status.errors:
            # Retention is only valid for a fully successful resolution.  Delete
            # any downloaded files and make the report path null.
            if network_resolver is not None:
                network_resolver.cleanup_downloads()
            for outcome in outcomes.values():
                if outcome.download_path:
                    try:
                        Path(outcome.download_path).unlink(missing_ok=True)
                    except OSError:
                        pass
                outcome.download_path = None
                for candidate in outcome.candidates:
                    candidate.pop("download_path", None)
            status.needs_confirmation = any(o.needs_confirmation for o in outcomes.values())
        elif not keep_downloads and network_resolver is not None:
            network_resolver.cleanup_downloads()
        return outcomes, status
    finally:
        if owns_resolver and network_resolver is not None:
            network_resolver.close()
