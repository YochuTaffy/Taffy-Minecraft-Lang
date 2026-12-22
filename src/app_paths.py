"""Portable paths, data-root bootstrap, config seeding and legacy migration.

This module is pure Python (standard library only).  Both the CLI and the
PySide6 GUI import it; it must never import a GUI toolkit or a ``gui`` module.

Data-root precedence (read on *every* call, never cached at import time):

1. ``MC_LANG_PACKER_TEST_DATA_ROOT`` (test isolation only)
2. ``MC_LANG_PACKER_DATA_ROOT`` (set by the GUI for its CLI children)
3. the frozen executable's directory (or project root in source mode)

All user data lives under ``<app_root>/mc-lang-packer-data`` in portable mode.
If a frozen CLI is launched directly from a PyInstaller ``_MEI*`` extraction
directory without either environment variable, path resolution fails loudly
instead of writing into the temporary extraction directory, the cwd or a
system user directory.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


TEST_DATA_ROOT_ENV = "MC_LANG_PACKER_TEST_DATA_ROOT"
DATA_ROOT_ENV = "MC_LANG_PACKER_DATA_ROOT"
DATA_DIR_NAME = "mc-lang-packer-data"
DATA_SUBDIRS = ("config", "cache", "logs", "translations", "output", "temp")
CONFIG_FILENAME = "config.json"
CONFIG_TEMPLATE_FILENAME = "config.example.json"
UI_STATE_FILENAME = "ui_state.json"
UI_STATE_ALLOWED_KEYS = ("qa_auto_open",)
STARTUP_LOG_FILENAME = "mc-lang-packer-gui-startup.log"
CLI_RUN_FROM_TEMP_MESSAGE = (
    "CLI 被错误地从 PyInstaller 临时解压目录直接调用，"
    "请通过 GUI 启动，或显式设置 MC_LANG_PACKER_DATA_ROOT。"
)
DATA_DIR_CREATE_ERROR = (
    "无法在 EXE 所在目录创建数据目录，请检查写入权限或杀毒软件拦截"
)
CONFIG_TEMPLATE_MISSING_MESSAGE = (
    "内置默认配置模板 config.example.json 缺失，无法初始化用户配置；"
    "请重新获取完整的便携版程序。"
)
CONFIG_CREATE_ERROR = "无法创建用户配置文件 config.json"


class AppPathsError(RuntimeError):
    """A portable path/data-root error that must be shown to the user."""


class ConfigTemplateMissingError(AppPathsError):
    """The bundled read-only config.example.json template is missing."""


# ---------------------------------------------------------------------------
# Environment / dynamic roots
# ---------------------------------------------------------------------------


def _env_value(name: str) -> str | None:
    value = os.environ.get(name)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def data_root_source() -> str:
    """Return where :func:`data_root` would resolve from (for diagnostics)."""

    if _env_value(TEST_DATA_ROOT_ENV):
        return "test_env"
    if _env_value(DATA_ROOT_ENV):
        return "data_env"
    if is_running_from_bundle_temp():
        return "invalid_bundle_temp"
    return "frozen_exe" if is_frozen() else "source"


def is_frozen() -> bool:
    """Return a real bool indicating whether this process is PyInstaller-frozen."""

    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """Executable directory in frozen mode, project checkout root otherwise."""

    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child_resolved = child.resolve()
        parent_resolved = parent.resolve()
    except OSError:
        return False
    return child_resolved == parent_resolved or parent_resolved in child_resolved.parents


def is_running_from_bundle_temp() -> bool:
    """True when a frozen process/executable lives in PyInstaller temp files.

    Two cases matter on Windows:

    * a frozen process itself started from its own extracted ``_MEIPASS`` path;
    * the bundled one-file CLI (copied into the GUI's ``_MEI*`` directory) is
      launched directly: its own ``sys._MEIPASS`` is a *different* ``_MEI*``
      directory, while ``sys.executable`` still sits in the parent ``_MEI*``.
    """

    if not is_frozen():
        return False
    try:
        exe = Path(sys.executable).resolve()
    except OSError:
        exe = Path(sys.executable)
    mei = getattr(sys, "_MEIPASS", None)
    if isinstance(mei, str) and mei and _is_within(exe, Path(mei)):
        return True
    for parent in exe.parents:
        if parent.name.upper().startswith("_MEI"):
            return True
    return False


def data_root() -> Path:
    """Resolve the portable data root dynamically (never cached)."""

    test_root = _env_value(TEST_DATA_ROOT_ENV)
    if test_root:
        return Path(test_root).expanduser()
    explicit = _env_value(DATA_ROOT_ENV)
    if explicit:
        return Path(explicit).expanduser()
    if is_running_from_bundle_temp():
        raise AppPathsError(CLI_RUN_FROM_TEMP_MESSAGE)
    return app_root() / DATA_DIR_NAME


def config_dir() -> Path:
    return data_root() / "config"


def cache_dir() -> Path:
    return data_root() / "cache"


def demo_translations_dir() -> Path:
    """Separate translation workspace used for demo/mock results when real
    translations already exist.  It never shares files with the real
    ``translations`` directory."""

    return data_root() / "demo" / "translations"


def demo_output_dir() -> Path:
    """Resource-pack output workspace paired with the demo translations."""

    return data_root() / "demo" / "output"


def demo_cache_file() -> Path:
    """Dedicated mock cache path: demo entries never enter the real cache."""

    return data_root() / "demo" / "cache" / "translation_cache.json"


def logs_dir() -> Path:
    return data_root() / "logs"


def translations_dir() -> Path:
    return data_root() / "translations"


def output_dir() -> Path:
    return data_root() / "output"


def temp_dir() -> Path:
    return data_root() / "temp"


def config_file() -> Path:
    return config_dir() / CONFIG_FILENAME


def ui_state_path() -> Path:
    """Non-sensitive GUI preferences only (never API keys or credentials)."""

    return config_dir() / UI_STATE_FILENAME


def load_ui_state() -> dict[str, Any]:
    """Read safe UI preferences, defaulting to auto-opening the first-run Q&A."""

    default: dict[str, Any] = {"qa_auto_open": True}
    try:
        payload = json.loads(ui_state_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return default
    if not isinstance(payload, dict):
        return default
    result: dict[str, Any] = {}
    for key in UI_STATE_ALLOWED_KEYS:
        if isinstance(payload.get(key), bool):
            result[key] = payload[key]
    default.update(result)
    return default


def save_ui_state(update: Mapping[str, Any]) -> Path:
    """Atomically save whitelisted, non-sensitive UI preferences.

    Any key/credential/token field passed by mistake is ignored: only
    ``qa_auto_open`` (boolean) is ever persisted in ``ui_state.json``.
    """

    current = load_ui_state()
    for key in UI_STATE_ALLOWED_KEYS:
        if key in update and isinstance(update.get(key), bool):
            current[key] = bool(update[key])
    path = ui_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(current, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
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


def config_template_path() -> Path:
    """Path of the read-only bundled template (never user visible config)."""

    if is_frozen():
        base = Path(getattr(sys, "_MEIPASS", "") or app_root())
        return base / CONFIG_TEMPLATE_FILENAME
    return app_root() / CONFIG_TEMPLATE_FILENAME


def bundled_cli_path() -> Path:
    """Locate the CLI executable used by the GUI's subprocess runner."""

    if is_frozen():
        base = Path(getattr(sys, "_MEIPASS", "") or app_root())
        return base / "mc-lang-packer.exe"
    return app_root() / "dist" / "mc-lang-packer.exe"


def resource_path(rel: str | os.PathLike[str]) -> Path:
    """Resolve a read-only bundled resource path (source vs frozen mode).

    Source mode: relative to the project root.
    Frozen mode: relative to PyInstaller's ``sys._MEIPASS`` extraction directory,
    falling back to ``app_root()`` only if ``_MEIPASS`` is unavailable.
    """

    relative = Path(rel)
    if is_frozen():
        base = Path(getattr(sys, "_MEIPASS", "") or app_root())
        return base / relative
    return app_root() / relative


def startup_log_path() -> Path:
    """Early startup log location (``%TEMP%``), used before data dirs exist."""

    return Path(tempfile.gettempdir()) / STARTUP_LOG_FILENAME


# ---------------------------------------------------------------------------
# Personal-path redaction (logs must not leak user profile names)
# ---------------------------------------------------------------------------


def _home_candidates() -> list[str]:
    candidates: set[str] = set()
    for name in ("USERPROFILE", "HOME"):
        value = os.environ.get(name)
        if isinstance(value, str) and value.strip():
            candidates.add(value.strip().rstrip("\\/"))
    try:
        home = str(Path.home())
        if home:
            candidates.add(home.rstrip("\\/"))
    except (OSError, RuntimeError):
        pass
    return sorted((item for item in candidates if len(item) >= 3), key=len, reverse=True)


def redact_personal_paths(text: str, *, homes: Iterable[str] | None = None) -> str:
    """Replace the user's home directory prefix with ``%USERPROFILE%``."""

    if not isinstance(text, str) or not text:
        return "" if text is None else str(text)
    result = text
    candidates = list(homes) if homes is not None else _home_candidates()
    for raw_home in sorted(candidates, key=len, reverse=True):
        home = str(raw_home).rstrip("\\/")
        if len(home) < 3:
            continue
        variants = {
            home,
            home.replace("\\", "/"),
            home.replace("/", "\\"),
            home.replace("\\", "\\\\"),
        }
        for variant in sorted(variants, key=len, reverse=True):
            result = re.sub(re.escape(variant), "%USERPROFILE%", result, flags=re.IGNORECASE)
    return result


_LOG_AUTH_RE = re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)([^\s,;]+)")
_LOG_API_KEY_RE = re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)([^\s,;]+)")
_LOG_SK_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{8,}")


def redact_log_text(text: str) -> str:
    """Redact personal home prefixes and obvious credential text for logs."""

    result = redact_personal_paths(text or "")
    result = _LOG_AUTH_RE.sub(r"\1***", result)
    result = _LOG_API_KEY_RE.sub(r"\1***", result)
    result = _LOG_SK_RE.sub("sk-***", result)
    return result


# ---------------------------------------------------------------------------
# Directory creation
# ---------------------------------------------------------------------------


def _creation_error(root: Path, exc: BaseException | None = None) -> AppPathsError:
    detail = f"（{redact_personal_paths(str(root))}）"
    if exc is not None:
        detail += f"：{exc}"
    message = f"{DATA_DIR_CREATE_ERROR}{detail}。请将程序移动到可写目录后重试。"
    return AppPathsError(message)


def ensure_data_dirs(root: str | os.PathLike[str] | None = None) -> dict[str, Path]:
    """Create data_root and all six portable data directories on demand."""

    base = Path(root) if root is not None else data_root()
    try:
        if base.exists() and not base.is_dir():
            raise NotADirectoryError(f"数据根路径不是文件夹：{redact_personal_paths(str(base))}")
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _creation_error(base, exc) from exc
    created: dict[str, Path] = {}
    for name in DATA_SUBDIRS:
        target = base / name
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _creation_error(base, exc) from exc
        if not target.is_dir():
            raise _creation_error(base, NotADirectoryError(target.name))
        created[name] = target
    return created


# ---------------------------------------------------------------------------
# Atomic first-run config seeding
# ---------------------------------------------------------------------------


def _write_exclusive(path: Path, data: bytes) -> None:
    """Create a new file with O_EXCL and write data (never overwrite)."""

    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def initialize_user_config(
    template_path: str | os.PathLike[str] | None = None,
    *,
    target_path: str | os.PathLike[str] | None = None,
    when: str | None = None,
) -> dict[str, Any]:
    """Seed ``config/config.json`` once; never overwrite an existing config.

    Writes a uniquely named temp file in the config directory, flushes it and
    atomically hard-links it into place (``os.link`` fails with
    ``FileExistsError`` if another process already created the target).  If
    hard links are unsupported (e.g. some removable filesystems), falls back to
    ``os.open(..., O_CREAT | O_EXCL)``.  ``os.replace`` is never used here.
    """

    template = (
        Path(template_path) if template_path is not None else config_template_path()
    )
    target = Path(target_path) if target_path is not None else config_file()
    stamp = when or datetime.now().astimezone().isoformat(timespec="seconds")
    if target.exists():
        if not target.is_file():
            raise AppPathsError(
                f"用户配置路径已存在但不是文件：{redact_personal_paths(str(target))}。"
            )
        return {
            "path": str(target),
            "created": False,
            "conflict": True,
            "existed_before": True,
            "template": str(template),
            "bytes": target.stat().st_size,
            "when": stamp,
        }
    if not template.is_file():
        raise ConfigTemplateMissingError(CONFIG_TEMPLATE_MISSING_MESSAGE)
    try:
        data = template.read_bytes()
    except OSError as exc:
        raise ConfigTemplateMissingError(
            f"{CONFIG_TEMPLATE_MISSING_MESSAGE}（{exc}）"
        ) from exc
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AppPathsError(f"{CONFIG_CREATE_ERROR}：{exc}") from exc

    temp_name = target.parent / f"{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
    try:
        try:
            with temp_name.open("xb") as handle:
                handle.write(data)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
        except OSError as exc:
            raise AppPathsError(f"{CONFIG_CREATE_ERROR}：{exc}") from exc

        created = False
        conflict = False
        try:
            os.link(temp_name, target)
            created = True
        except FileExistsError:
            conflict = True
        except OSError:
            # Hard links may be unavailable on some filesystems/volumes.
            # O_EXCL gives the same never-overwrite guarantee.
            try:
                _write_exclusive(target, data)
                created = True
            except FileExistsError:
                conflict = True
            except OSError as exc:
                raise AppPathsError(f"{CONFIG_CREATE_ERROR}：{exc}") from exc
    finally:
        try:
            temp_name.unlink(missing_ok=True)
        except OSError:
            pass
    return {
        "path": str(target),
        "created": created,
        "conflict": conflict,
        "existed_before": False,
        "template": str(template),
        "bytes": len(data),
        "when": stamp,
    }


# ---------------------------------------------------------------------------
# Legacy standard-directory migration (copy only, never delete)
# ---------------------------------------------------------------------------


def _first_env(*names: str) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def legacy_data_roots(
    *,
    home: str | os.PathLike[str] | None = None,
    appdata: str | os.PathLike[str] | None = None,
    localappdata: str | os.PathLike[str] | None = None,
) -> list[tuple[str, Path]]:
    """Return *only* the three confirmed standard legacy locations that exist.

    Project directories, cwd, smoke outputs, screenshots and build artifacts are
    never considered migration sources.
    """

    explicit_home = Path(home) if home is not None else None
    home_path = explicit_home or Path(
        _first_env("USERPROFILE", "HOME") or str(Path.home())
    )
    appdata_path = (
        Path(appdata)
        if appdata is not None
        else Path(
            _first_env("APPDATA")
            or str(home_path / "AppData" / "Roaming")
        )
    )
    local_path = (
        Path(localappdata)
        if localappdata is not None
        else Path(
            _first_env("LOCALAPPDATA")
            or str(home_path / "AppData" / "Local")
        )
    )
    candidates = (
        ("%APPDATA%/mc-lang-packer", appdata_path / "mc-lang-packer"),
        ("%LOCALAPPDATA%/mc-lang-packer", local_path / "mc-lang-packer"),
        ("~/.mc-lang-packer", home_path / ".mc-lang-packer"),
    )
    result: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for label, path in candidates:
        try:
            if not path.is_dir():
                continue
            resolved = str(path.resolve()).casefold()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append((label, path))
    return result


def _append_text_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _log_safe(text: str) -> str:
    return redact_log_text(text or "")


def migrate_legacy_data(
    *,
    target_root: str | os.PathLike[str] | None = None,
    home: str | os.PathLike[str] | None = None,
    appdata: str | os.PathLike[str] | None = None,
    localappdata: str | os.PathLike[str] | None = None,
    when: str | None = None,
) -> dict[str, Any]:
    """Copy legacy standard data into an empty portable root (never overwrite).

    - Sources are copied, never moved/deleted.
    - Existing portable data wins: no merge/overwrite; a notice is logged.
    - Only the three standard legacy locations are inspected; project folders
      and cwd are excluded by construction.
    - Logs contain labels/relative names/counts only, never file contents or
      API keys.
    """

    root = Path(target_root) if target_root is not None else data_root()
    stamp = when or datetime.now().astimezone().isoformat(timespec="seconds")
    legacy = [
        (label, path)
        for label, path in legacy_data_roots(
            home=home, appdata=appdata, localappdata=localappdata
        )
        if not _is_within(root, path) and not _is_within(path, root)
    ]
    base_result: dict[str, Any] = {
        "status": "none",
        "sources": [label for label, _path in legacy],
        "copied_files": 0,
        "skipped_existing": 0,
        "errors": [],
        "notices": [],
        "log": None,
        "target": str(root),
    }
    if not legacy:
        return base_result
    if root.exists() and not root.is_dir():
        raise AppPathsError(
            f"数据根路径已存在但不是文件夹：{_log_safe(str(root))}。"
        )
    root_nonempty = False
    if root.is_dir():
        try:
            root_nonempty = any(root.iterdir())
        except OSError as exc:
            raise _creation_error(root, exc) from exc
    if root_nonempty:
        # Never overwrite existing portable data.  Log a notice for manual work.
        ensure_data_dirs(root)
        log_path = root / "logs" / "migration.log"
        try:
            _append_text_file(
                log_path,
                f"[{stamp}] 检测到旧数据目录，当前便携数据目录已有内容，未自动迁移；"
                f"仅记录，不覆盖。旧来源：{', '.join(base_result['sources'])}。目标：{DATA_DIR_NAME}。\n",
            )
        except OSError:
            log_path = None
        notice = (
            "检测到旧标准数据目录（"
            + "、".join(base_result["sources"])
            + "），但当前便携数据目录已有数据；为避免覆盖，未自动迁移，请手动复制所需文件。"
        )
        base_result.update(
            {"status": "conflict", "notices": [notice], "log": "logs/migration.log" if log_path else None}
        )
        return base_result

    ensure_data_dirs(root)
    log_path = root / "logs" / "migration.log"
    # Migration log is written BEFORE copying begins (never contains contents).
    try:
        _append_text_file(
            log_path,
            f"[{stamp}] 开始迁移旧标准数据目录（只复制，不删除源数据）。"
            f"来源：{', '.join(base_result['sources'])} → 便携数据目录 {DATA_DIR_NAME}。\n",
        )
    except OSError as exc:
        raise AppPathsError(f"无法写入迁移日志：{exc}") from exc

    copied = 0
    skipped = 0
    errors: list[str] = []
    for label, source in legacy:
        plan_line = f"[{stamp}] 来源 {label}：仅复制文件，不删除源数据。\n"
        try:
            _append_text_file(log_path, plan_line)
        except OSError:
            pass
        for current, dirnames, filenames in os.walk(source, topdown=True, followlinks=False):
            current_path = Path(current)
            kept_dirs = []
            for name in dirnames:
                candidate = current_path / name
                if candidate.is_symlink():
                    skipped += 1
                    continue
                kept_dirs.append(name)
            dirnames[:] = kept_dirs
            for filename in filenames:
                source_file = current_path / filename
                if source_file.is_symlink():
                    skipped += 1
                    continue
                try:
                    relative = source_file.relative_to(source)
                except ValueError:
                    continue
                target = root / relative
                if target.exists():
                    skipped += 1
                    continue
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source_file, target)
                    copied += 1
                except OSError as exc:
                    errors.append(f"{relative.as_posix()}: {exc.__class__.__name__}")
    summary_line = (
        f"[{stamp}] 迁移完成：复制 {copied} 个文件；跳过已存在/链接 {skipped} 个；"
        f"错误 {len(errors)} 个。源数据未删除。\n"
    )
    try:
        _append_text_file(log_path, summary_line)
    except OSError:
        pass
    notices: list[str] = []
    if copied:
        notices.append(
            f"已从旧标准数据目录复制 {copied} 个文件到便携数据目录（源数据保留）："
            + "、".join(base_result["sources"])
        )
    if skipped:
        notices.append(f"迁移时跳过 {skipped} 个已存在文件或链接（未覆盖）。")
    if errors:
        notices.append(f"迁移时有 {len(errors)} 个文件复制失败；源数据未删除，详见 logs/migration.log。")
    base_result.update(
        {
            "status": "migrated" if copied else "no_files",
            "copied_files": copied,
            "skipped_existing": skipped,
            "errors": errors,
            "notices": notices,
            "log": "logs/migration.log",
        }
    )
    return base_result


# ---------------------------------------------------------------------------
# Startup log helpers (%TEMP% / logs)
# ---------------------------------------------------------------------------


def write_startup_log(text: str, *, overwrite: bool = False) -> Path:
    """Write the early GUI startup log; failures are intentionally silent.

    Callers pass only exception type/message/stack and a small environment
    summary.  API keys, full environment maps and Authorization headers must
    never be passed.  Personal home prefixes are redacted here as a last guard.
    """

    path = startup_log_path()
    content = _log_safe(text)
    if overwrite:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
            return path
        except OSError:
            pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    except OSError:
        pass
    return path


def append_startup_log(text: str) -> Path:
    return write_startup_log(text, overwrite=False)


def append_data_log(
    name: str, text: str, *, root: str | os.PathLike[str] | None = None
) -> Path | None:
    """Append a redacted log line to ``<data_root>/logs/<name>`` (best effort)."""

    base = Path(root) if root is not None else data_root()
    path = base / "logs" / name
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(_log_safe(text))
        return path
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Combined bootstrap
# ---------------------------------------------------------------------------


def validate_cli_data_environment() -> None:
    """Guard direct CLI invocation from a PyInstaller extraction directory."""

    if is_running_from_bundle_temp() and not (
        _env_value(TEST_DATA_ROOT_ENV) or _env_value(DATA_ROOT_ENV)
    ):
        raise AppPathsError(CLI_RUN_FROM_TEMP_MESSAGE)


def initialize_cli_environment(
    *,
    template_path: str | os.PathLike[str] | None = None,
    when: str | None = None,
) -> dict[str, Any]:
    """CLI startup: validate the data-root context, create dirs and seed config."""

    validate_cli_data_environment()
    root = data_root()
    ensure_data_dirs(root)
    config = initialize_user_config(template_path=template_path, when=when)
    return {
        "data_root": str(root),
        "config_path": str(root / "config" / CONFIG_FILENAME),
        "config_created": bool(config.get("created")),
        "directories": list(DATA_SUBDIRS),
    }


def initialize_portable_environment(
    *,
    template_path: str | os.PathLike[str] | None = None,
    migrate: bool = True,
    home: str | os.PathLike[str] | None = None,
    appdata: str | os.PathLike[str] | None = None,
    localappdata: str | os.PathLike[str] | None = None,
    when: str | None = None,
    root: str | os.PathLike[str] | None = None,
    write_log: bool = True,
) -> dict[str, Any]:
    """GUI startup: migrate if safe, create six data dirs, seed config, log.

    Returns a dictionary with absolute paths for the application to display and
    with migration notices for the GUI log.  Raises :class:`AppPathsError` with
    a user-understandable Chinese message on creation/template failure; callers
    must show ``QMessageBox.critical`` and exit 1 rather than continuing.
    """

    target = Path(root) if root is not None else data_root()
    stamp = when or datetime.now().astimezone().isoformat(timespec="seconds")
    migration: dict[str, Any]
    if migrate:
        migration = migrate_legacy_data(
            target_root=target,
            home=home,
            appdata=appdata,
            localappdata=localappdata,
            when=stamp,
        )
    else:
        migration = {
            "status": "disabled",
            "sources": [],
            "copied_files": 0,
            "skipped_existing": 0,
            "errors": [],
            "notices": [],
            "log": None,
            "target": str(target),
        }
    ensure_data_dirs(target)
    config = initialize_user_config(
        template_path=template_path,
        target_path=target / "config" / CONFIG_FILENAME,
        when=stamp,
    )
    notices = [str(item) for item in migration.get("notices", [])]
    log_file = target / "logs" / "startup.log"
    log_path: str | None = None
    if write_log:
        lines = [
            f"[{stamp}] 便携数据目录初始化",
            f"data_root={_log_safe(str(target))}",
            f"config_created={bool(config.get('created'))}",
            f"migration_status={migration.get('status')} copied={migration.get('copied_files', 0)}",
            f"data_subdirs={','.join(DATA_SUBDIRS)}",
        ]
        for notice in migration.get("notices", []):
            lines.append("notice=" + str(notice))
        try:
            _append_text_file(log_file, "\n".join(lines) + "\n")
            log_path = str(log_file)
        except OSError:
            log_path = None
    return {
        "data_root": str(target),
        "app_root": str(app_root()),
        "config_path": str(target / "config" / CONFIG_FILENAME),
        "config_created": bool(config.get("created")),
        "config_conflict": bool(config.get("conflict")),
        "template_path": str(config.get("template") or ""),
        "migration": migration,
        "notices": notices,
        "directories": list(DATA_SUBDIRS),
        "log_path": log_path,
        "when": stamp,
        "data_root_source": data_root_source(),
    }


__all__ = [
    "AppPathsError",
    "ConfigTemplateMissingError",
    "TEST_DATA_ROOT_ENV",
    "DATA_ROOT_ENV",
    "DATA_DIR_NAME",
    "DATA_SUBDIRS",
    "CONFIG_FILENAME",
    "CONFIG_TEMPLATE_FILENAME",
    "UI_STATE_FILENAME",
    "STARTUP_LOG_FILENAME",
    "CLI_RUN_FROM_TEMP_MESSAGE",
    "DATA_DIR_CREATE_ERROR",
    "is_frozen",
    "app_root",
    "data_root",
    "data_root_source",
    "is_running_from_bundle_temp",
    "config_dir",
    "cache_dir",
    "demo_translations_dir",
    "demo_output_dir",
    "demo_cache_file",
    "logs_dir",
    "translations_dir",
    "output_dir",
    "temp_dir",
    "config_file",
    "ui_state_path",
    "load_ui_state",
    "save_ui_state",
    "config_template_path",
    "bundled_cli_path",
    "resource_path",
    "startup_log_path",
    "redact_personal_paths",
    "redact_log_text",
    "ensure_data_dirs",
    "initialize_user_config",
    "legacy_data_roots",
    "migrate_legacy_data",
    "write_startup_log",
    "append_startup_log",
    "append_data_log",
    "validate_cli_data_environment",
    "initialize_cli_environment",
    "initialize_portable_environment",
]
