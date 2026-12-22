"""Tiny task-result markers that keep demo and real translations separate.

These files contain only backend/timing metadata, never an API key or user
content.  They live under ``<translation_output>/.mc-lang-packer/`` next to
the existing source map.  The CLI uses the demo marker to refuse reusing a
mock placeholder as a real translation, and the GUI uses both markers to
choose a separate demo workspace when real results already exist.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .cache import now_iso

MARKER_DIRNAME = ".mc-lang-packer"
DEMO_MARKER_FILENAME = "demo_task.json"
REAL_MARKER_FILENAME = "real_task.json"
MARKER_VERSION = 1


def marker_dir(output_dir: str | os.PathLike[str]) -> Path:
    return Path(output_dir) / MARKER_DIRNAME


def demo_marker_path(output_dir: str | os.PathLike[str]) -> Path:
    return marker_dir(output_dir) / DEMO_MARKER_FILENAME


def real_marker_path(output_dir: str | os.PathLike[str]) -> Path:
    return marker_dir(output_dir) / REAL_MARKER_FILENAME


def _read_marker(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_marker(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def write_demo_marker(
    output_dir: str | os.PathLike[str],
    *,
    model_name: str = "",
    prompt_version: str = "",
    item_count: int = 0,
    when: str | None = None,
) -> Path:
    return _write_marker(
        demo_marker_path(output_dir),
        {
            "version": MARKER_VERSION,
            "backend": "mock",
            "created_at": when or now_iso(),
            "model_name": str(model_name or ""),
            "prompt_version": str(prompt_version or ""),
            "item_count": int(item_count or 0),
            "notice": "演示模式占位结果；不能当作真实翻译，也不能用于游戏。",
        },
    )


def write_real_marker(
    output_dir: str | os.PathLike[str],
    *,
    model_name: str = "",
    prompt_version: str = "",
    item_count: int = 0,
    when: str | None = None,
) -> Path:
    return _write_marker(
        real_marker_path(output_dir),
        {
            "version": MARKER_VERSION,
            "backend": "deepseek",
            "created_at": when or now_iso(),
            "model_name": str(model_name or ""),
            "prompt_version": str(prompt_version or ""),
            "item_count": int(item_count or 0),
        },
    )


def clear_demo_marker(output_dir: str | os.PathLike[str]) -> bool:
    try:
        demo_marker_path(output_dir).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def clear_real_marker(output_dir: str | os.PathLike[str]) -> bool:
    try:
        real_marker_path(output_dir).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def demo_marker_active(output_dir: str | os.PathLike[str]) -> bool:
    """True when the directory's last completed translation was a mock run."""

    path = demo_marker_path(output_dir)
    if not path.is_file():
        return False
    payload = _read_marker(path)
    if payload is None:
        # A broken marker must never let placeholders be mistaken for real
        # translation.  Treat it as active; a real run will replace it.
        return True
    return payload.get("backend") == "mock"


def real_marker_active(output_dir: str | os.PathLike[str]) -> bool:
    path = real_marker_path(output_dir)
    if not path.is_file():
        return False
    payload = _read_marker(path)
    if payload is None:
        return False
    return payload.get("backend") == "deepseek"


def read_demo_marker(output_dir: str | os.PathLike[str]) -> dict[str, Any] | None:
    return _read_marker(demo_marker_path(output_dir))


def read_real_marker(output_dir: str | os.PathLike[str]) -> dict[str, Any] | None:
    return _read_marker(real_marker_path(output_dir))


__all__ = [
    "DEMO_MARKER_FILENAME",
    "MARKER_DIRNAME",
    "REAL_MARKER_FILENAME",
    "clear_demo_marker",
    "clear_real_marker",
    "demo_marker_active",
    "demo_marker_path",
    "marker_dir",
    "read_demo_marker",
    "read_real_marker",
    "real_marker_active",
    "real_marker_path",
    "write_demo_marker",
    "write_real_marker",
]
