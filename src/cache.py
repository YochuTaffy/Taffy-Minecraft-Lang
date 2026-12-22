"""Local translation cache with deterministic keys and atomic writes.

The cache stores only translation metadata and text.  A structurally corrupt
cache or entry is never silently discarded: before the next cache write the
old file is renamed to a sibling ``*.corrupt-<timestamp>.json`` backup.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .translator import MODEL_NAME, PROMPT_VERSION


CACHE_VERSION = 1
CACHE_FILENAME = "translation_cache.json"
CACHE_KEY_SEPARATOR = "\x1f"
ENTRY_FIELDS = (
    "modid",
    "language_key",
    "source_text",
    "target_language",
    "model_name",
    "prompt_version",
    "translated_text",
    "status",
    "created_at",
)


def make_cache_key(
    modid: str,
    language_key: str,
    source_text: str,
    target_language: str,
    model_name: str = MODEL_NAME,
    prompt_version: str = PROMPT_VERSION,
    backend: str | None = None,
) -> str:
    """Build the SHA-256 cache key.

    With ``backend=None`` this is the exact legacy stage-2 six-field key used by
    Mock cache entries (and all existing stage-2 tests).  Supplying ``backend``
    prepends it, producing the stage-3 seven-field key.  The actual pipeline
    uses the legacy key only for ``backend == "mock"`` and the backend-inclusive
    key for DeepSeek, so stage-2 Mock caches remain readable while Mock and
    DeepSeek entries can never collide even with identical model/prompt names.
    """

    fields = [
        modid,
        language_key,
        source_text,
        target_language,
        model_name,
        prompt_version,
    ]
    if backend is not None:
        fields.insert(0, backend)
    payload = CACHE_KEY_SEPARATOR.join(fields)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def make_backend_cache_key(
    backend: str,
    modid: str,
    language_key: str,
    source_text: str,
    target_language: str,
    model_name: str = MODEL_NAME,
    prompt_version: str = PROMPT_VERSION,
) -> str:
    """Stage-3 key with backend first: sha256("\\x1f".join([backend, ...]))."""

    if not isinstance(backend, str) or not backend:
        raise ValueError("backend must be a non-empty string")
    return make_cache_key(
        modid,
        language_key,
        source_text,
        target_language,
        model_name,
        prompt_version,
        backend=backend,
    )


# Friendly alias used by some callers/tests.
build_cache_key = make_cache_key


def now_iso() -> str:
    """Return a timezone-aware ISO-8601 timestamp with second precision."""

    return datetime.now().astimezone().isoformat(timespec="seconds")


def _compact_timestamp() -> str:
    return datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")


def _corrupt_backup_path(path: Path) -> Path:
    stamp = _compact_timestamp()
    candidate = path.with_name(f"{path.stem}.corrupt-{stamp}{path.suffix}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(
            f"{path.stem}.corrupt-{stamp}-{counter}{path.suffix}"
        )
        counter += 1
    return candidate


def _entry_is_valid(entry: Any, model_name: str, prompt_version: str) -> bool:
    if not isinstance(entry, dict):
        return False
    if set(entry) != set(ENTRY_FIELDS):
        return False
    for field in ENTRY_FIELDS:
        if field not in entry or not isinstance(entry[field], str):
            return False
        try:
            entry[field].encode("utf-8")
        except UnicodeEncodeError:
            return False
    if entry["status"] != "success":
        return False
    if entry["model_name"] != model_name or entry["prompt_version"] != prompt_version:
        return False
    try:
        created = datetime.fromisoformat(entry["created_at"])
    except ValueError:
        return False
    if created.tzinfo is None:
        return False
    return True


class TranslationCache:
    """Read, merge, validate and atomically persist ``translation_cache.json``."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        model_name: str = MODEL_NAME,
        prompt_version: str = PROMPT_VERSION,
        backend: str = "mock",
    ) -> None:
        self.path = Path(path)
        self.model_name = model_name
        self.prompt_version = prompt_version
        self.backend = backend or "mock"
        # Mock retains the stage-2 legacy six-field namespace; every other
        # backend uses the stage-3 seven-field namespace including backend.
        self._key_backend: str | None = (
            None if self.backend == "mock" else self.backend
        )
        self.entries: dict[str, dict[str, Any]] = {}
        self.corrupt = False
        self.was_stale = False
        self.backup_path: Path | None = None
        self.load()

    def load(self) -> None:
        """Load and validate the existing cache if present."""

        self.entries = {}
        self.corrupt = False
        self.was_stale = False
        self.backup_path = None
        if not self.path.exists():
            return

        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            self.corrupt = True
            return

        if not isinstance(payload, dict):
            self.corrupt = True
            return

        version = payload.get("version")
        entries = payload.get("entries")
        header_model = payload.get("model_name")
        header_prompt = payload.get("prompt_version")
        header_backend = payload.get("backend")
        if (
            not isinstance(version, int)
            or isinstance(version, bool)
            or version != CACHE_VERSION
            or not isinstance(entries, dict)
            or not isinstance(header_model, str)
            or not isinstance(header_prompt, str)
        ):
            self.corrupt = True
            return

        # Backend namespace check.  Mock cache files predate the backend field
        # and are treated as legacy Mock; a DeepSeek cache must declare itself.
        if self.backend == "mock":
            if "backend" in payload and header_backend != "mock":
                self.was_stale = True
                return
        elif header_backend != self.backend:
            self.was_stale = True
            return

        # A different model/prompt header makes the old cache stale, not
        # corrupt.  No backup is needed; the next save replaces it.
        if (
            header_model != self.model_name
            or header_prompt != self.prompt_version
        ):
            self.was_stale = True
            return

        for cache_key, entry in entries.items():
            if not isinstance(cache_key, str) or not _entry_is_valid(
                entry, self.model_name, self.prompt_version
            ):
                self.corrupt = True
                continue
            expected_key = make_cache_key(
                entry["modid"],
                entry["language_key"],
                entry["source_text"],
                entry["target_language"],
                entry["model_name"],
                entry["prompt_version"],
                backend=self._key_backend,
            )
            if expected_key != cache_key:
                self.corrupt = True
                continue
            self.entries[cache_key] = entry

    def get_entry(
        self,
        modid: str,
        language_key: str,
        source_text: str,
        target_language: str,
    ) -> dict[str, Any] | None:
        """Return a success entry for the exact six-field key, else ``None``."""

        cache_key = self.cache_key_for(
            modid,
            language_key,
            source_text,
            target_language,
        )
        entry = self.entries.get(cache_key)
        if entry is None or entry.get("status") != "success":
            return None
        return entry

    # Convenient alias.
    get = get_entry

    def cache_key_for(
        self,
        modid: str,
        language_key: str,
        source_text: str,
        target_language: str,
    ) -> str:
        """Return this cache namespace's key for one work item's four fields."""

        return make_cache_key(
            modid,
            language_key,
            source_text,
            target_language,
            self.model_name,
            self.prompt_version,
            backend=self._key_backend,
        )

    def put(
        self,
        modid: str,
        language_key: str,
        source_text: str,
        target_language: str,
        translated_text: str,
        *,
        created_at: str | None = None,
    ) -> str:
        """Insert/replace one successful entry and return its cache key."""

        cache_key = self.cache_key_for(
            modid,
            language_key,
            source_text,
            target_language,
        )
        entry = {
            "modid": modid,
            "language_key": language_key,
            "source_text": source_text,
            "target_language": target_language,
            "model_name": self.model_name,
            "prompt_version": self.prompt_version,
            "translated_text": translated_text,
            "status": "success",
            "created_at": created_at or now_iso(),
        }
        self.entries[cache_key] = entry
        return cache_key

    def invalidate(
        self, cache_key: str, *, corrupt: bool = False
    ) -> None:
        """Drop an unusable entry; a corrupt hit triggers a whole-cache backup."""

        self.entries.pop(cache_key, None)
        if corrupt:
            self.corrupt = True

    def save(self) -> None:
        """Back up a corrupt old file (if any) and atomically replace the cache."""

        self.path.parent.mkdir(parents=True, exist_ok=True)

        if self.corrupt and self.path.exists():
            backup = _corrupt_backup_path(self.path)
            os.replace(self.path, backup)
            self.backup_path = backup
            self.corrupt = False

        payload: dict[str, Any] = {
            "version": CACHE_VERSION,
        }
        if self.backend != "mock":
            payload["backend"] = self.backend
        payload["model_name"] = self.model_name
        payload["prompt_version"] = self.prompt_version
        payload["entries"] = {
            cache_key: self.entries[cache_key]
            for cache_key in sorted(self.entries)
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            text = json.dumps(payload, ensure_ascii=True, indent=2) + "\n"

        fd, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        temp_path = Path(temporary)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
        except BaseException:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


__all__ = [
    "CACHE_FILENAME",
    "CACHE_KEY_SEPARATOR",
    "CACHE_VERSION",
    "ENTRY_FIELDS",
    "TranslationCache",
    "build_cache_key",
    "make_backend_cache_key",
    "make_cache_key",
    "now_iso",
]
