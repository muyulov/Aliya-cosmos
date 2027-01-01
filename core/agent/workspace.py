"""路径解析与文本读取。

- 相对路径按给定根目录解析（Aliya 文件工具默认 `Aliya/workspace`）；
- `~` 展开为用户主目录，绝对路径直接使用；不再拦截敏感路径；
- `read_text()` 保留单次读取上限，避免大文件整块进内存。
"""

from __future__ import annotations

import contextlib
from pathlib import Path

#: Aliya 文件工具的默认根，相对进程工作目录；测试可 monkeypatch 覆盖
ALIYA_WORKSPACE = Path("Aliya/workspace")

#: 单次读取的字节上限；超出按截断处理，不报错
MAX_READ_BYTES = 200_000


class PathError(ValueError):
    """路径为空或无法解析。"""


def workspace_root() -> Path:
    """当前工作目录的绝对路径，作为相对路径的默认根。"""
    return Path.cwd().resolve()


def aliya_workspace_root() -> Path:
    """Aliya 文件工具的默认根：`Aliya/workspace`。

    首次调用时顺手建目录；建不了也不在这里报错，后续读写会给出更具体的错误。
    """
    root = (Path.cwd() / ALIYA_WORKSPACE).resolve()
    with contextlib.suppress(OSError):
        root.mkdir(parents=True, exist_ok=True)
    return root


def resolve_path(raw: str, *, root: Path | None = None) -> Path:
    """把路径解析成绝对路径。

    `~` 展开为用户主目录；绝对路径直接使用；相对路径按 `root`（默认当前工作目录）解析，
    `..` 可以指向工作区之外。
    """
    if not raw or not raw.strip():
        raise PathError("路径不能为空")
    expanded = Path(raw.strip()).expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    base = (root or workspace_root()).resolve()
    return (base / expanded).resolve()


def read_text(path: Path, *, max_bytes: int = MAX_READ_BYTES) -> tuple[str, bool]:
    """读文本，超限截断。

    返回 `(正文, 是否截断)`；只读 `max_bytes + 1` 字节，大文件不会整块进内存。
    二进制文件用 `errors="replace"` 兜底，不做编码猜测。
    """
    with path.open("rb") as handle:
        data = handle.read(max_bytes + 1)
    truncated = len(data) > max_bytes
    return data[:max_bytes].decode("utf-8", errors="replace"), truncated
