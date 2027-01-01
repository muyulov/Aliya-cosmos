"""路径解析与文本读取：相对路径按根解析，支持绝对路径与 ~，不再限制越界路径。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.agent import workspace
from core.agent.workspace import (
    PathError,
    aliya_workspace_root,
    read_text,
    resolve_path,
)


def test_根落在_Aliya_工作区(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(workspace, "ALIYA_WORKSPACE", Path("Aliya/workspace"))

    root = aliya_workspace_root()
    assert root == (tmp_path / "Aliya" / "workspace").resolve()
    assert root.is_dir()


def test_根目录不存在时自动创建(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(workspace, "ALIYA_WORKSPACE", Path("nested/ws"))

    assert aliya_workspace_root().is_dir()


def test_相对路径按工作区解析_越界与绝对路径也可用(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(workspace, "ALIYA_WORKSPACE", Path("ws"))
    root = aliya_workspace_root()

    assert resolve_path("notes/a.md", root=root) == root / "notes" / "a.md"
    assert resolve_path("../outside.md", root=root) == root.parent / "outside.md"
    absolute = tmp_path / "abs.txt"
    assert resolve_path(str(absolute), root=root) == absolute


def test_相对路径不回退到仓库根(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "Aliya" / "workspace"
    root.mkdir(parents=True)
    (tmp_path / "agent").mkdir()
    _ = (tmp_path / "agent" / "demo.py").write_text("pass\n", encoding="utf-8")

    assert resolve_path("agent/demo.py", root=root) == (root / "agent" / "demo.py").resolve()


def test_空路径报错() -> None:
    with pytest.raises(PathError):
        _ = resolve_path("", root=Path.cwd())


def test_波浪号展开为用户主目录(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    assert resolve_path("~/notes/a.md", root=tmp_path / "Aliya" / "workspace") == (
        home / "notes" / "a.md"
    ).resolve()


def test_读取文本超限截断(tmp_path: Path) -> None:
    path = tmp_path / "big.txt"
    _ = path.write_text("abcdef", encoding="utf-8")

    text, truncated = read_text(path, max_bytes=3)

    assert text == "abc"
    assert truncated is True
