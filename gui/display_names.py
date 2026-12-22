"""Display-name resolution and player-readable filename helpers.

This module is deliberately conservative: a Chinese display name is only used
when it is explicitly present in trusted local metadata, explicitly supplied by
an official/Modrinth data source, or extracted from a well-known translated
mod-name key.  The model is never asked to invent a Chinese mod name.
"""

from __future__ import annotations

import json
import re
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.jar_scanner import LANGUAGE_PATTERN
from src.modid_resolver import valid_modid


DISPLAY_NAME_SOURCE_PRIORITY = (
    "user_override",
    "local_metadata",
    "modrinth",
    "extracted_from_lang",
    "filename_hint",
    "fallback_english",
)
DISPLAY_NAME_SOURCES = DISPLAY_NAME_SOURCE_PRIORITY
DISPLAY_NAME_CONFIDENCE: dict[str, float | None] = {
    "local_metadata": 1.0,
    "modrinth": 0.95,
    "extracted_from_lang": 0.8,
    "filename_hint": 0.55,
    "user_override": 1.0,
    "fallback_english": None,
}
LEGACY_DISPLAY_NAME_SOURCE_ALIASES: dict[str, str] = {
    "mods.toml": "local_metadata",
    "fabric.mod.json": "local_metadata",
    "mcmod.info": "local_metadata",
    "MANIFEST.MF": "local_metadata",
}
MAX_READABLE_FILENAME_LENGTH = 180
FILENAME_NAME_MAX_LENGTH = 40

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_WINDOWS_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*]')
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")
_BRACKET_PAIR_RE = re.compile(r"[\[【]([^\[\]【】]*)[\]】]")
_FILENAME_VERSION_RE = re.compile(
    r"(?<![A-Za-z0-9])[vV]?\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9]+)*"
)
_FILENAME_VERSION_PLAIN_RE = re.compile(
    r"(?<![A-Za-z0-9])[vV]?\d+(?:\.\d+){1,3}"
)
_FILENAME_TASK_LABELS = (
    "汉化",
    "测试",
    "备份",
    "旧版",
    "新版",
    "修复",
    "临时",
    "搬运",
    "转载",
)
_FILENAME_NOISE_CJK = (
    "版本",
    "正式版",
    "最新版",
    "完整版",
    "下载版",
    "中文",
    "中文版",
    "整合包",
    "懒人包",
    "下载站",
    "资源站",
    "百度网盘",
    "网盘",
    "蓝奏云",
    "夸克",
    "123云盘",
    "本站",
    "官网",
    "独家",
    "首发",
    "最新",
    "免费",
    "下载地址",
    "补丁",
    "修改版",
    "魔改版",
    "重制版",
    "重置版",
    "精简版",
    "增强版",
    "优化版",
    "百科",
    "下载",
    "资源",
    "备注",
    "说明",
    "推荐",
    "模组",
    "模块",
    "加载器",
    "客户端",
    "服务端",
    "整合",
    "通用",
    "必备",
    "前置",
    "依赖",
)
_FILENAME_LOADER_TOKENS = frozenset(
    {
        "forge",
        "fabric",
        "fabricmc",
        "neoforge",
        "neoforged",
        "quilt",
        "quiltmc",
        "liteloader",
        "rift",
        "mc",
        "minecraft",
        "mod",
        "mods",
        "backport",
        "port",
        "beta",
        "alpha",
        "release",
        "snapshot",
    }
)
_FILENAME_STRIP_CHARS = (
    " \t\r\n-—_–·•:：,，、|/\\'\"“”‘’<>《》「」『』()（）[]【】!！?？.。~～+＋=＝"
)
_RESERVED_WINDOWS_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_EXPLICIT_CHINESE_FIELDS = frozenset(
    {
        "cnname",
        "chinesename",
        "zhname",
        "namezh",
        "namecn",
        "displaynamezh",
        "zhcnname",
        "zhcnname",
        "displaynamecn",
        "displaynamechinese",
        "chinesedisplayname",
        "localizednamezh",
        "localisednamezh",
        "zhtitle",
        "cntitle",
        "chinesetitle",
        "zhcntitle",
        "localizedtitlezh",
    }
)
_GENERIC_NAME_FIELDS = (
    "displayName",
    "display_name",
    "displayname",
    "name",
    "title",
    "localizedName",
    "localized_name",
)
_MANIFEST_GENERIC_NAMES = (
    "Specification-Title",
    "Implementation-Title",
    "Bundle-Name",
    "Name",
)
_METADATA_SOURCE_PRIORITY = {
    "META-INF/mods.toml": 0,
    "META-INF/neoforge.mods.toml": 1,
    "fabric.mod.json": 2,
    "mcmod.info": 3,
    "META-INF/MANIFEST.MF": 4,
}


def has_cjk(text: Any) -> bool:
    return isinstance(text, str) and bool(_CJK_RE.search(text))


def normalize_display_text(value: Any) -> str:
    """Normalize display text without inventing/replacing meaningful words."""

    if value is None:
        return ""
    text = str(value)
    text = _CONTROL_RE.sub(" ", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def is_valid_language(language: Any) -> bool:
    return isinstance(language, str) and bool(LANGUAGE_PATTERN.fullmatch(language.strip().lower()))


def _normalized_field(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name).casefold())


def _is_explicit_chinese_field(name: str) -> bool:
    normalized = _normalized_field(name)
    if normalized in _EXPLICIT_CHINESE_FIELDS:
        return True
    return (
        ("chinese" in normalized and ("name" in normalized or "title" in normalized))
        or (normalized.endswith(("name", "title")) and ("zh" in normalized or "cn" in normalized))
    )


def _is_generic_name_field(name: str) -> bool:
    return _normalized_field(name) in {_normalized_field(item) for item in _GENERIC_NAME_FIELDS}


def _safe_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = normalize_display_text(value)
    return text or None


def _placeholder_version(value: Any) -> bool:
    if not isinstance(value, str):
        return True
    text = value.strip()
    return not text or "${" in text or text.startswith("$")


@dataclass
class LocalDisplayMetadata:
    mod_id: str
    english_name: str | None = None
    chinese_name: str | None = None
    metadata_file: str | None = None
    version: str | None = None
    metadata_file_for_english: str | None = None
    raw_names: list[dict[str, str]] = field(default_factory=list)


@dataclass
class _NameCandidates:
    chinese_explicit: list[str] = field(default_factory=list)
    chinese_generic: list[str] = field(default_factory=list)
    english: list[str] = field(default_factory=list)


def _collect_names(mapping: Mapping[str, Any], candidates: _NameCandidates) -> None:
    for key, value in mapping.items():
        if not isinstance(value, str):
            continue
        text = normalize_display_text(value)
        if not text:
            continue
        if _is_explicit_chinese_field(str(key)):
            candidates.chinese_explicit.append(text)
        elif _is_generic_name_field(str(key)):
            if has_cjk(text):
                candidates.chinese_generic.append(text)
            else:
                candidates.english.append(text)


def _decode_json_bytes(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _read_zip_entries(path: Path) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(path, "r") as archive:
            names = {
                item.filename.replace("\\", "/").lower(): item
                for item in archive.infolist()
                if not item.is_dir()
            }
            result: dict[str, bytes] = {}
            for key in (
                "meta-inf/mods.toml",
                "meta-inf/neoforge.mods.toml",
                "fabric.mod.json",
                "mcmod.info",
                "meta-inf/manifest.mf",
            ):
                info = names.get(key)
                if info is None:
                    continue
                try:
                    result[key] = archive.read(info)
                except Exception:
                    continue
            return result
    except (OSError, zipfile.BadZipFile):
        return {}


def _toml_mods_tables(raw: bytes) -> list[dict[str, Any]]:
    try:
        payload = tomllib.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError, TypeError):
        return []
    if isinstance(payload, dict) and isinstance(payload.get("mods"), list):
        return [item for item in payload["mods"] if isinstance(item, dict)]
    return []


def _manifest_fields(raw: bytes) -> list[tuple[str, str]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    fields: list[tuple[str, str]] = []
    current_name: str | None = None
    current_value: list[str] = []
    for line in text.splitlines():
        if line.startswith(" ") and current_name is not None:
            current_value.append(line[1:])
            continue
        if current_name is not None:
            fields.append((current_name, "".join(current_value).strip()))
            current_name = None
            current_value = []
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        current_name = name.strip()
        current_value = [value.strip()]
    if current_name is not None:
        fields.append((current_name, "".join(current_value).strip()))
    return fields


def read_local_display_metadata(
    jar_path: str | Path, modid: str
) -> LocalDisplayMetadata:
    """Extract explicit local display names/version for one modId from a JAR/ZIP."""

    result = LocalDisplayMetadata(mod_id=str(modid))
    path = Path(jar_path)
    entries = _read_zip_entries(path)
    if not entries:
        return result

    # Source entries in fixed priority order.  Each tuple is
    # (file label, list of mappings belonging to this modid).
    sources: list[tuple[str, list[Mapping[str, Any]]]] = []
    for key, label in (
        ("meta-inf/mods.toml", "META-INF/mods.toml"),
        ("meta-inf/neoforge.mods.toml", "META-INF/neoforge.mods.toml"),
    ):
        raw = entries.get(key)
        if raw is not None:
            modules = [
                module
                for module in _toml_mods_tables(raw)
                if str(module.get("modId") or "").strip() == str(modid)
            ]
            if modules:
                sources.append((label, modules))
    raw_fabric = entries.get("fabric.mod.json")
    if raw_fabric is not None:
        payload = _decode_json_bytes(raw_fabric)
        if isinstance(payload, dict) and payload.get("id") == modid:
            sources.append(("fabric.mod.json", [payload]))
    raw_mcmod = entries.get("mcmod.info")
    if raw_mcmod is not None:
        payload = _decode_json_bytes(raw_mcmod)
        if isinstance(payload, list):
            modules = [
                item
                for item in payload
                if isinstance(item, dict) and item.get("modid") == modid
            ]
            if modules:
                sources.append(("mcmod.info", modules))
    raw_manifest = entries.get("meta-inf/manifest.mf")
    manifest_versions: list[str] = []
    manifest_english: list[str] = []
    manifest_chinese: list[str] = []
    manifest_explicit_chinese: list[str] = []
    if raw_manifest is not None:
        fields = _manifest_fields(raw_manifest)
        manifest_mapping: dict[str, str] = {}
        for field_name, field_value in fields:
            text = normalize_display_text(field_value)
            if not text:
                continue
            if _is_explicit_chinese_field(field_name):
                manifest_explicit_chinese.append(text)
            elif _normalized_field(field_name) in {
                _normalized_field(item) for item in _MANIFEST_GENERIC_NAMES
            }:
                if has_cjk(text):
                    manifest_chinese.append(text)
                else:
                    manifest_english.append(text)
            if _normalized_field(field_name) in {"implementationversion", "specificationversion"}:
                if not _placeholder_version(text):
                    manifest_versions.append(text)
            manifest_mapping[field_name] = text
        if manifest_explicit_chinese or manifest_chinese or manifest_english:
            # A synthetic mapping lets the common collector handle manifest names.
            merged: dict[str, Any] = {}
            for index, value in enumerate(manifest_explicit_chinese):
                merged[f"Chinese-Name-{index}"] = value
            for index, value in enumerate(manifest_chinese):
                merged[f"Display-Name-Zh-{index}"] = value
            for index, value in enumerate(manifest_english):
                merged[f"Display-Name-En-{index}"] = value
            # Preserve generic field handling by adding standard keys.
            if manifest_english:
                merged["Specification-Title"] = manifest_english[0]
                merged["Implementation-Title"] = manifest_english[0]
            if manifest_chinese:
                merged["displayName"] = manifest_chinese[0]
            if manifest_explicit_chinese:
                merged["cn_name"] = manifest_explicit_chinese[0]
            sources.append(("META-INF/MANIFEST.MF", [merged]))

    per_source: list[
        tuple[str, _NameCandidates, list[str]]
    ] = []
    for label, mappings in sources:
        candidates = _NameCandidates()
        versions: list[str] = []
        for mapping in mappings:
            _collect_names(mapping, candidates)
            version = mapping.get("version")
            if isinstance(version, str) and not _placeholder_version(version):
                text = normalize_display_text(version)
                if text and text not in versions:
                    versions.append(text)
        per_source.append((label, candidates, versions))

    chosen_chinese: tuple[str, str] | None = None
    chosen_english: tuple[str, str] | None = None
    chosen_version: tuple[str, str] | None = None
    for label, candidates, versions in per_source:
        if candidates.chinese_explicit:
            chosen_chinese = (candidates.chinese_explicit[0], label)
            break
    if chosen_chinese is None:
        for label, candidates, versions in per_source:
            if candidates.chinese_generic:
                chosen_chinese = (candidates.chinese_generic[0], label)
                break
    for label, candidates, versions in per_source:
        if candidates.english:
            chosen_english = (candidates.english[0], label)
            break
    for label, candidates, versions in per_source:
        if versions:
            chosen_version = (versions[0], label)
            break
    if chosen_version is None and manifest_versions:
        chosen_version = (manifest_versions[0], "META-INF/MANIFEST.MF")
    if chosen_english is None and manifest_english:
        chosen_english = (manifest_english[0], "META-INF/MANIFEST.MF")
    if chosen_chinese is None and manifest_chinese:
        chosen_chinese = (manifest_chinese[0], "META-INF/MANIFEST.MF")

    result.chinese_name = chosen_chinese[0] if chosen_chinese else None
    result.english_name = chosen_english[0] if chosen_english else None
    result.version = chosen_version[0] if chosen_version else None
    if chosen_chinese:
        result.metadata_file = chosen_chinese[1]
    elif chosen_english:
        result.metadata_file = chosen_english[1]
    result.metadata_file_for_english = chosen_english[1] if chosen_english else None
    return result


def extract_display_name_from_lang(modid: str, lang: Mapping[str, Any] | None) -> str | None:
    """Extract a confirmed Chinese mod name from well-known translated keys."""

    if not valid_modid(modid) or not isinstance(lang, Mapping):
        return None
    candidate_keys = (
        f"itemGroup.{modid}",
        f"itemGroup.{modid}.name",
        f"{modid}.name",
        f"mod.name.{modid}",
    )
    for key in candidate_keys:
        value = lang.get(key)
        if isinstance(value, str):
            text = normalize_display_text(value)
            if text and has_cjk(text):
                return text
    return None


@dataclass
class FilenameHints:
    """Chinese display-name hint parsed from a PCL-style bracketed filename."""

    filename_name_candidate: str | None = None
    filename_name_raw: str | None = None
    filename_english_hint: str | None = None
    filename_version_hint: str | None = None
    source_filename: str | None = None


def clean_filename_name_candidate(value: Any) -> str:
    """Normalize a bracketed candidate without inventing or truncating words."""

    if value is None:
        return ""
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    # Remove repeated/inner bracket characters and surrounding decorations.
    text = re.sub(r"[\[\]【】]", " ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip(_FILENAME_STRIP_CHARS)
    text = re.sub(
        r"([\-—_–·•:：,，、|/\\!！?？.。~～+＋=＝])\1+", r"\1", text
    )
    text = text.strip(_FILENAME_STRIP_CHARS)
    return _WHITESPACE_RE.sub(" ", text).strip()


def _filename_candidate_residual(text: str) -> str:
    residual = _FILENAME_VERSION_RE.sub(" ", text)
    residual = re.sub(r"[A-Za-z]+|\d+", " ", residual)
    for token in sorted(_FILENAME_NOISE_CJK, key=len, reverse=True):
        residual = residual.replace(token, " ")
    residual = re.sub(
        r"[^\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+", " ", residual
    )
    return _WHITESPACE_RE.sub(" ", residual).strip()


def validate_filename_name_candidate(value: Any) -> bool:
    """Return whether a PCL bracket candidate is a usable Chinese mod name."""

    text = clean_filename_name_candidate(value)
    if not text or len(text) > FILENAME_NAME_MAX_LENGTH:
        return False
    if not has_cjk(text):
        return False
    if any(label in text for label in _FILENAME_TASK_LABELS):
        return False
    if not _filename_candidate_residual(text):
        return False
    return True


def _filename_english_hint(filename: str) -> str | None:
    name = str(filename or "").replace("\\", "/").split("/")[-1]
    stem = _filename_stem(name)
    stem = _BRACKET_PAIR_RE.sub(" ", stem)
    stem = re.sub(r"[\[\]【】]", " ", stem)
    kept: list[str] = []
    for part in re.split(r"[\s_\-–—.+]+", stem):
        if not part or has_cjk(part):
            continue
        low = part.casefold()
        if low in _FILENAME_LOADER_TOKENS:
            continue
        if re.fullmatch(r"[vV]?\d+(?:\.\d+)*", part):
            continue
        if not re.search(r"[A-Za-z]", part):
            continue
        kept.append(part)
    return " ".join(kept) or None


def _filename_version_hint(filename: str) -> str | None:
    name = str(filename or "").replace("\\", "/").split("/")[-1]
    stem = _filename_stem(name)
    stem = _BRACKET_PAIR_RE.sub(" ", stem)
    matches = _FILENAME_VERSION_PLAIN_RE.findall(stem)
    if not matches:
        return None
    return matches[-1].lstrip("vV") or None


def _filename_stem(name: str) -> str:
    """Remove only known archive extensions; keep versions like 1.0.5.1 intact."""

    lower = name.casefold()
    for extension in (".jar", ".zip", ".mrpack", ".mcaddon", ".mcpack"):
        if lower.endswith(extension):
            return name[: -len(extension)]
    return name


def extract_filename_hints(filename: str | Path | None) -> FilenameHints:
    """Extract the first valid PCL bracket name plus safe English hints.

    The bracket order is left-to-right; invalid labels such as ``[汉化]`` are
    skipped.  A candidate is never truncated to pass the 40-character limit.
    """

    if filename is None or not str(filename).strip():
        return FilenameHints()
    raw_name = str(filename).replace("\\", "/").split("/")[-1]
    candidate: str | None = None
    raw: str | None = None
    for match in _BRACKET_PAIR_RE.finditer(raw_name):
        cleaned = clean_filename_name_candidate(match.group(1))
        if validate_filename_name_candidate(cleaned):
            candidate = cleaned
            raw = match.group(0).strip()
            break
    return FilenameHints(
        filename_name_candidate=candidate,
        filename_name_raw=raw,
        filename_english_hint=_filename_english_hint(raw_name),
        filename_version_hint=_filename_version_hint(raw_name),
        source_filename=raw_name,
    )


def extract_filename_name_hint(filename: str | Path | None) -> dict[str, Any]:
    """Dict-shaped convenience wrapper around :func:`extract_filename_hints`."""

    hints = extract_filename_hints(filename)
    return {
        "filename_name_candidate": hints.filename_name_candidate,
        "filename_name_raw": hints.filename_name_raw,
        "filename_english_hint": hints.filename_english_hint,
        "filename_version_hint": hints.filename_version_hint,
        "source_filename": hints.source_filename,
    }


def extract_filename_name_candidate(
    filename: str | Path | None,
) -> tuple[str | None, str | None]:
    hints = extract_filename_hints(filename)
    return hints.filename_name_candidate, hints.filename_name_raw


def _modrinth_chinese_name(info: Mapping[str, Any] | None) -> str | None:
    if not isinstance(info, Mapping):
        return None
    for key, value in info.items():
        if isinstance(value, str) and _is_explicit_chinese_field(str(key)):
            text = normalize_display_text(value)
            if text:
                return text
    for key in ("display_name_zh", "title_zh", "localized_title", "chinese_name", "cn_name", "name_zh"):
        value = info.get(key)
        text = normalize_display_text(value)
        if text and has_cjk(text):
            return text
    translations = info.get("translations") or info.get("localized_names")
    if isinstance(translations, Mapping):
        for language, value in translations.items():
            if str(language).lower().replace("-", "_") in {"zh_cn", "zh", "zh_tw", "zh_hans"}:
                if isinstance(value, Mapping):
                    value = value.get("title") or value.get("name") or value.get("display_name")
                text = normalize_display_text(value)
                if text and has_cjk(text):
                    return text
    for key in ("title", "display_name", "name"):
        text = normalize_display_text(info.get(key))
        if text and has_cjk(text):
            return text
    return None


def _modrinth_english_name(info: Mapping[str, Any] | None) -> str | None:
    if not isinstance(info, Mapping):
        return None
    for key in ("english_name", "title", "display_name", "name"):
        text = normalize_display_text(info.get(key))
        if text and not has_cjk(text):
            return text
    return None


def resolve_display_name(
    modid: str,
    *,
    metadata: LocalDisplayMetadata | Mapping[str, Any] | None = None,
    modrinth: Mapping[str, Any] | None = None,
    lang: Mapping[str, Any] | None = None,
    lang_display_name: str | None = None,
    user_override: str | None = None,
    version: str | None = None,
    filename_hints: FilenameHints | Mapping[str, Any] | str | None = None,
    filename_name_candidate: str | None = None,
    filename_english_hint: str | None = None,
) -> dict[str, Any]:
    """Resolve the six display-name fields with the fixed confidence values.

    Precedence is by source position, never by comparing confidence numbers:
    user_override > local_metadata > modrinth > extracted_from_lang >
    filename_hint > fallback_english.
    """

    if isinstance(metadata, LocalDisplayMetadata):
        meta_chinese = _safe_text(metadata.chinese_name)
        meta_english = _safe_text(metadata.english_name)
        metadata_file = metadata.metadata_file
        meta_version = _safe_text(metadata.version)
    elif isinstance(metadata, Mapping):
        meta_chinese = _safe_text(metadata.get("chinese_name"))
        meta_english = _safe_text(metadata.get("english_name"))
        metadata_file = metadata.get("metadata_file") or metadata.get("metadata_file_for_english")
        meta_version = _safe_text(metadata.get("version"))
    else:
        meta_chinese = meta_english = meta_version = metadata_file = None

    hint_candidate: str | None = None
    hint_raw: str | None = None
    hint_english: str | None = None
    if isinstance(filename_hints, FilenameHints):
        hint_candidate = filename_hints.filename_name_candidate
        hint_raw = filename_hints.filename_name_raw
        hint_english = filename_hints.filename_english_hint
    elif isinstance(filename_hints, str):
        parsed = extract_filename_hints(filename_hints)
        hint_candidate = parsed.filename_name_candidate
        hint_raw = parsed.filename_name_raw
        hint_english = parsed.filename_english_hint
    elif isinstance(filename_hints, Mapping):
        raw_candidate = filename_hints.get("filename_name_candidate")
        if isinstance(raw_candidate, str) and validate_filename_name_candidate(raw_candidate):
            hint_candidate = clean_filename_name_candidate(raw_candidate)
        raw_raw = filename_hints.get("filename_name_raw")
        hint_raw = str(raw_raw) if isinstance(raw_raw, str) and raw_raw else None
        raw_english = filename_hints.get("filename_english_hint")
        if isinstance(raw_english, str) and raw_english.strip() and not has_cjk(raw_english):
            hint_english = normalize_display_text(raw_english)
    if filename_name_candidate is not None:
        if validate_filename_name_candidate(filename_name_candidate):
            hint_candidate = clean_filename_name_candidate(filename_name_candidate)
        else:
            hint_candidate = None
    if filename_english_hint is not None and not has_cjk(filename_english_hint):
        hint_english = normalize_display_text(filename_english_hint) or None

    modrinth_english = _modrinth_english_name(modrinth)
    if meta_english:
        english_name_source = "local_metadata"
    elif modrinth_english:
        english_name_source = "modrinth"
    elif hint_english:
        english_name_source = "filename_candidate"
    else:
        english_name_source = "modid_fallback"
    english_name = meta_english or modrinth_english or hint_english or str(modid)
    english_name = normalize_display_text(english_name) or str(modid)
    resolved_version = _safe_text(version) or meta_version or None

    override_text = normalize_display_text(user_override)
    if override_text:
        source = "user_override"
        display_name = override_text
    elif meta_chinese:
        source = "local_metadata"
        display_name = meta_chinese
    else:
        modrinth_chinese = _modrinth_chinese_name(modrinth)
        if modrinth_chinese:
            source = "modrinth"
            display_name = modrinth_chinese
        else:
            extracted = normalize_display_text(lang_display_name) if lang_display_name else ""
            if not extracted:
                extracted = extract_display_name_from_lang(modid, lang) or ""
            if extracted and has_cjk(extracted):
                source = "extracted_from_lang"
                display_name = extracted
            elif hint_candidate:
                source = "filename_hint"
                display_name = hint_candidate
            else:
                source = "fallback_english"
                display_name = english_name
    if source == "fallback_english":
        english_name = display_name
    confidence = DISPLAY_NAME_CONFIDENCE[source]
    return {
        "display_name": display_name,
        "english_name": english_name,
        "display_name_source": source,
        "display_name_confidence": confidence,
        "metadata_file": metadata_file if source != "modrinth" else (metadata_file or None),
        "version": resolved_version,
        "english_name_source": english_name_source,
        "filename_name_candidate": hint_candidate,
        "filename_name_raw": hint_raw,
    }


def sanitize_filename_part(text: Any) -> str:
    value = normalize_display_text(text)
    value = _WINDOWS_ILLEGAL_RE.sub("", value)
    value = _WHITESPACE_RE.sub(" ", value).strip(" .")
    return value


def build_readable_filename(
    display_name: str,
    modid: str,
    language: str,
    *,
    disambiguate: bool = False,
    index: int | None = None,
    max_length: int = MAX_READABLE_FILENAME_LENGTH,
) -> str:
    """Build ``<display> (<modid>?)__<language> (n?).json`` safely."""

    lang = str(language or "").strip().lower()
    if not is_valid_language(lang):
        raise ValueError(f"invalid language code: {language!r}")
    display = sanitize_filename_part(display_name)
    mod_part = sanitize_filename_part(modid)
    if not display:
        display = mod_part or "translation"
    marker = f" ({mod_part})" if disambiguate and mod_part else ""
    suffix = f"__{lang}"
    if index is not None and index > 1:
        suffix += f" ({index})"
    suffix += ".json"
    budget = max(16, int(max_length) - len(marker) - len(suffix))
    if len(display) > budget:
        display = display[:budget].rstrip(" .")
    if not display:
        display = (mod_part or "translation")[:budget].rstrip(" .") or "translation"
    filename = display + marker + suffix
    stem_head = display + marker
    if stem_head.split(".")[0].upper() in _RESERVED_WINDOWS_NAMES:
        # Keep the reserved word out of the leading position without changing
        # the display meaning; Windows rejects CON.json etc.
        filename = "_" + filename
    return filename
