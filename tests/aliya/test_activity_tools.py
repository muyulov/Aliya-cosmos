"""活动回合工具面测试：文件工具存在、可读写工作区内外的路径。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from agent.aliya.turn.tools import RuntimePort, build_tools


def _runtime() -> RuntimePort:
    class FakeRuntime:
        def now(self) -> datetime:
            return datetime(2026, 11, 28, 14, 0, tzinfo=UTC)

        async def send(self, _text: str) -> None:
            return None

    return cast("RuntimePort", cast("object", FakeRuntime()))


async def test_活动工具面包含文件工具但不派活(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    registry = build_tools(_runtime(), mode="activity")
    names = set(registry.names)
    assert {"read_file", "write_file", "list_files", "remember", "send_message"} <= names
    assert not ({"dispatch_task", "cancel_task", "retry_task"} & names)


async def test_写入与列举支持工作区外路径(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    tools = {item.name: item for item in build_tools(_runtime(), mode="activity").tools}
    write_func = tools["write_file"].func
    listing_func = tools["list_files"].func
    assert write_func is not None and listing_func is not None
    write = cast("Callable[[str, str], Awaitable[str]]", write_func)
    listing = cast("Callable[[str], Awaitable[str]]", listing_func)
    assert "写入成功" in await write("notes/today.md", "# 观测\n今天风很大")
    assert "today.md" in await listing("notes")
    assert "写入成功" in await write("../escape.md", "可以")
    assert (tmp_path / "Aliya/escape.md").exists()
    absolute = tmp_path / "abs.md"
    assert "写入成功" in await write(str(absolute), "也可以")
    assert absolute.read_text(encoding="utf-8") == "也可以"
    assert (tmp_path / "Aliya/workspace/notes/today.md").exists()


async def test_关闭工作区写入时不注册写文件工具(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    registry = build_tools(_runtime(), mode="activity", workspace_writes=False)
    assert "write_file" not in registry.names
    assert "list_files" not in registry.names
    assert "read_file" in registry.names
