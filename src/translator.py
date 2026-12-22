"""Deterministic Mock translation backend for stage 2.

No network access, randomness or real model calls happen here.  The Mock
backend only prepends a target-language marker to an already validated,
non-empty source string, which intentionally keeps placeholders, colour codes,
line breaks and escape-significant characters untouched.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


MODEL_NAME = "mock-translator-v1"
PROMPT_VERSION = "stage2-mock-v1"
DEFAULT_TARGET_LANGUAGE = "zh_cn"


class TranslationInputError(ValueError):
    """Raised when a backend is handed a value it must not translate."""


def target_marker(target_language: str) -> str:
    """Return the fixed Mock marker including its trailing space."""

    return f"[{target_language.strip().upper()}] "


@dataclass
class TranslationItem:
    """One translatable key/value pair in the stage-2 job shape."""

    modid: str = ""
    source_language: str = "en_us"
    target_language: str = DEFAULT_TARGET_LANGUAGE
    jar: str = ""
    source_path: str = ""
    target_path: str = ""
    format: str = "json"
    key: str = ""
    source_text: str = ""
    source_type: str = "string"
    context: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return exactly the work-item fields required by translation_jobs.json."""

        return {
            "modid": self.modid,
            "source_language": self.source_language,
            "target_language": self.target_language,
            "jar": self.jar,
            "source_path": self.source_path,
            "target_path": self.target_path,
            "format": self.format,
            "key": self.key,
            "source_text": self.source_text,
            "source_type": self.source_type,
            "context": self.context,
        }


@dataclass(frozen=True)
class TranslationResult:
    """Result returned by a translation backend for one item."""

    translated_text: str
    model_name: str = MODEL_NAME
    prompt_version: str = PROMPT_VERSION

    @property
    def text(self) -> str:
        """Readable alias for callers that only care about the translated text."""

        return self.translated_text


@runtime_checkable
class TranslationBackend(Protocol):
    """Minimal backend interface; only MockTranslator is implemented in stage 2."""

    def translate(self, item: TranslationItem) -> TranslationResult:
        ...


class MockTranslator:
    """Deterministic prefixing translator used by stage 2.

    The output is always ``"[<TARGET>] " + source_text`` for valid string input.
    Prefixing the complete source text guarantees that every placeholder,
    Minecraft colour code, real line break, quote, backslash and tab remains
    present in the same order; JSON escaping is handled by the draft writer.
    """

    backend_name = "mock"
    supports_batching = False

    def __init__(
        self,
        *,
        model_name: str = MODEL_NAME,
        prompt_version: str = PROMPT_VERSION,
    ) -> None:
        self.model_name = model_name
        self.prompt_version = prompt_version

    def translate(self, item: TranslationItem) -> TranslationResult:
        if isinstance(item, Mapping):
            try:
                item = TranslationItem(
                    **{
                        key: item[key]
                        for key in TranslationItem.__dataclass_fields__
                        if key in item
                    }
                )
            except (TypeError, ValueError) as exc:
                raise TranslationInputError(
                    f"invalid translation item mapping: {exc}"
                ) from exc
        if not isinstance(item, TranslationItem):
            raise TranslationInputError("translate() expects a TranslationItem")

        if not isinstance(item.source_type, str) or item.source_type != "string":
            raise TranslationInputError(
                f"source_type must be 'string', got {item.source_type!r}"
            )
        if not isinstance(item.source_text, str):
            raise TranslationInputError(
                f"source_text must be a non-empty string, got {type(item.source_text).__name__}"
            )
        if not item.source_text.strip():
            raise TranslationInputError(
                "MockTranslator cannot translate an empty or whitespace-only string"
            )
        if not isinstance(item.target_language, str) or not item.target_language.strip():
            raise TranslationInputError("target_language must be a non-empty string")

        translated = target_marker(item.target_language) + item.source_text
        return TranslationResult(
            translated_text=translated,
            model_name=self.model_name,
            prompt_version=self.prompt_version,
        )


__all__ = [
    "DEFAULT_TARGET_LANGUAGE",
    "MODEL_NAME",
    "PROMPT_VERSION",
    "MockTranslator",
    "TranslationBackend",
    "TranslationInputError",
    "TranslationItem",
    "TranslationResult",
    "target_marker",
]
