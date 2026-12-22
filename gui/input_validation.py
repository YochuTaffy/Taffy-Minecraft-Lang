"""Player-facing import validation for drag/drop and file/folder pickers.

Rules:
- only individual JAR files, multiple JARs, or one flat JAR folder;
- ZIP files are never imported; a valid JAR in the same drop is retained;
- folders must not contain subdirectories; nested folders are rejected;
- non-JAR files directly inside a flat folder are ignored;
- nothing starts automatically after import.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence


ZIP_IGNORED_MESSAGE = "已忽略 {count} 个 ZIP 文件，仅导入 JAR 文件。"
ALL_INVALID_MESSAGE = "请拖入 JAR 文件，或直接存放 JAR 文件的文件夹。"
SUBFOLDER_MESSAGE = "请选择内部直接存放 JAR 文件的文件夹，不要包含子文件夹。"
EMPTY_FOLDER_MESSAGE = "该文件夹中没有找到 JAR 文件。"
MIXED_FOLDER_MESSAGE = "一次只能选择一个文件夹，或仅选择 JAR 文件。"


@dataclass
class InputImportResult:
    accepted: bool = False
    jar_paths: list[str] = field(default_factory=list)
    folder_path: str | None = None
    input_type: str = ""
    jar_count: int = 0
    total_size: int = 0
    ignored_zip_count: int = 0
    ignored_nonjar_count: int = 0
    message: str = ""
    ignored_names: list[str] = field(default_factory=list)
    notice_kind: str = "info"  # info | warning | error

    @property
    def inputs(self) -> list[str]:
        if self.folder_path:
            return [self.folder_path]
        return list(self.jar_paths)

    def summary_lines(self, max_names: int = 4) -> list[str]:
        if not self.accepted:
            return []
        lines = [
            f"输入类型：{self.input_type}",
            f"已选择 {self.jar_count} 个 JAR 文件 · 共 {format_size(self.total_size)}",
        ]
        names = [Path(item).name for item in (self.jar_paths or ([self.folder_path] if self.folder_path else []))]
        shown = names[:max_names]
        if shown:
            suffix = "" if len(names) <= max_names else f" 等 {len(names)} 个"
            lines.append("文件：" + "、".join(shown) + suffix)
        ignored_parts: list[str] = []
        if self.ignored_zip_count:
            ignored_parts.append(f"ZIP {self.ignored_zip_count} 个")
        if self.ignored_nonjar_count:
            ignored_parts.append(f"非 JAR 文件 {self.ignored_nonjar_count} 个")
        if ignored_parts:
            lines.append("已忽略：" + "、".join(ignored_parts))
        return lines


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _add_ignored(result: InputImportResult, path: Path, *, zip_file: bool) -> None:
    name = path.name or str(path)
    if name not in result.ignored_names:
        result.ignored_names.append(name)
    if zip_file:
        result.ignored_zip_count += 1
    else:
        result.ignored_nonjar_count += 1


def validate_import_paths(paths: Iterable[str | Path]) -> InputImportResult:
    """Validate exactly the player-facing set of dropped/selected paths."""

    raw_paths: list[str] = []
    for raw in paths:
        text = str(raw).strip().strip('"')
        if text and text not in raw_paths:
            raw_paths.append(text)
    result = InputImportResult()
    if not raw_paths:
        result.message = ALL_INVALID_MESSAGE
        result.notice_kind = "error"
        return result

    path_objs = [Path(item) for item in raw_paths]
    directories = [item for item in path_objs if item.is_dir()]
    files = [item for item in path_objs if item.is_file()]
    missing = [item for item in path_objs if not item.exists()]

    if directories:
        if len(path_objs) != 1 or len(directories) != 1:
            result.message = MIXED_FOLDER_MESSAGE
            result.notice_kind = "error"
            return result
        folder = directories[0]
        root_jars: list[Path] = []
        has_subfolder = False
        try:
            entries = sorted(folder.iterdir(), key=lambda item: item.name.casefold())
        except OSError:
            result.message = EMPTY_FOLDER_MESSAGE
            result.notice_kind = "error"
            return result
        for entry in entries:
            try:
                if entry.is_dir() or entry.is_symlink():
                    # Any subdirectory (including a symlink) breaks the flat
                    # folder contract and rejects the whole folder.
                    if entry.is_dir():
                        has_subfolder = True
                    else:
                        try:
                            has_subfolder = has_subfolder or entry.resolve().is_dir()
                        except OSError:
                            has_subfolder = True
                elif entry.is_file():
                    suffix = entry.suffix.lower()
                    if suffix == ".jar":
                        root_jars.append(entry)
                    elif suffix == ".zip":
                        _add_ignored(result, entry, zip_file=True)
                    else:
                        _add_ignored(result, entry, zip_file=False)
            except OSError:
                _add_ignored(result, entry, zip_file=False)
        if has_subfolder:
            result.accepted = False
            result.message = SUBFOLDER_MESSAGE
            result.notice_kind = "error"
            result.jar_paths = []
            result.jar_count = 0
            result.total_size = 0
            result.ignored_zip_count = 0
            result.ignored_nonjar_count = 0
            result.ignored_names = []
            return result
        if not root_jars:
            result.accepted = False
            result.message = EMPTY_FOLDER_MESSAGE
            result.notice_kind = "error"
            return result
        result.accepted = True
        result.folder_path = str(folder)
        result.input_type = "扁平 JAR 文件夹"
        result.jar_paths = [str(item) for item in root_jars]
        result.jar_count = len(root_jars)
        result.total_size = sum(item.stat().st_size for item in root_jars)
        if result.ignored_zip_count:
            result.message = ZIP_IGNORED_MESSAGE.format(count=result.ignored_zip_count)
            result.notice_kind = "warning"
        elif result.ignored_nonjar_count:
            result.message = f"已忽略 {result.ignored_nonjar_count} 个非 JAR 文件。"
            result.notice_kind = "info"
        return result

    # No directories: only JAR files are imported, ZIPs/other files ignored.
    valid_jars: list[Path] = []
    for item in files:
        suffix = item.suffix.lower()
        if suffix == ".jar":
            valid_jars.append(item)
        elif suffix == ".zip":
            _add_ignored(result, item, zip_file=True)
        else:
            _add_ignored(result, item, zip_file=False)
    for _item in missing:
        result.ignored_nonjar_count += 1
    if not valid_jars:
        result.accepted = False
        result.message = ALL_INVALID_MESSAGE
        result.notice_kind = "error"
        return result
    valid_jars.sort(key=lambda item: item.name.casefold())
    result.accepted = True
    result.jar_paths = [str(item) for item in valid_jars]
    result.jar_count = len(valid_jars)
    result.input_type = "单个 JAR 文件" if len(valid_jars) == 1 else "多个 JAR 文件"
    result.total_size = sum(item.stat().st_size for item in valid_jars)
    if result.ignored_zip_count:
        result.message = ZIP_IGNORED_MESSAGE.format(count=result.ignored_zip_count)
        result.notice_kind = "warning"
    elif result.ignored_nonjar_count:
        result.message = f"已忽略 {result.ignored_nonjar_count} 个非 JAR 文件，仅导入 JAR 文件。"
        result.notice_kind = "info"
    return result
