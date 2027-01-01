"""船图契约测试：解析、邻接、最短耗时与非法输入报错。"""

from __future__ import annotations

import json
from itertools import pairwise
from pathlib import Path

import pytest

from agent.cosmos.contracts.ship import ShipGraph, load_ship


def _valid() -> dict[str, object]:
    return {
        "version": 1,
        "ship": "海獭号",
        "start": "cabin",
        "places": [
            {"id": "bridge", "name": "驾驶舱", "signal": "strong", "activities": ["校对航向"]},
            {"id": "cabin", "name": "寝室", "signal": "weak", "activities": ["躺着"]},
            {"id": "engine", "name": "动力室", "signal": "none", "activities": ["修阀门"]},
        ],
        "edges": [
            {"a": "bridge", "b": "cabin", "seconds": 60},
            {"a": "cabin", "b": "engine", "seconds": 110},
        ],
    }


def test_解析船图并支持邻接与最短耗时() -> None:
    graph = ShipGraph.model_validate(_valid())
    assert graph.neighbors("cabin") == ["bridge", "engine"]
    assert graph.travel_seconds("bridge", "engine") == 170
    assert graph.travel_seconds("bridge", "unknown") is None
    assert graph.signal("engine") == "none"
    assert graph.activities_at("cabin") == ["躺着"]


def test_缺失或损坏时直接报错(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        _ = load_ship(tmp_path / "nope.json")

    bad = tmp_path / "ship.json"
    _ = bad.write_text("{broken", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        _ = load_ship(bad)

    _ = bad.write_text(
        '{"version":1,"start":"nowhere","places":[{"id":"cabin","name":"寝室"}]}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="起点不存在"):
        _ = load_ship(bad)


def test_仓库船图可加载() -> None:
    graph = load_ship()
    assert graph.ship == "海獭号"
    assert graph.place("engine") is not None
    assert graph.place("corridor_a") is not None and graph.is_transit("corridor_a")
    assert graph.travel_seconds("bridge", "hangar") is not None
    # 写实布局：食堂能吃饭，动力室不能吃饭；可达去向不含走廊
    assert graph.supports("galley", "meal")
    assert not graph.supports("engine", "meal")
    reachable = {place.id for place, _ in graph.nearby("engine", max_minutes=4)}
    assert "galley" in reachable and "corridor_b" not in reachable
    # 最近的强信号舱室不能是走廊；动力室里最近的是培育室
    assert graph.nearest_signal_place("engine") == ("incubator", 90)


def test_最短路径经过走廊并累计耗时() -> None:
    graph = load_ship()
    path = graph.route("engine", "galley")
    assert path is not None
    assert path[0] == "engine" and path[-1] == "galley"
    assert path[1] in {"corridor_b", "reactor", "hangar"}
    assert graph.travel_seconds("engine", "galley") == sum(
        graph.travel_seconds(a, b) or 0 for a, b in pairwise(path)
    )
    assert graph.travel_seconds("engine", "galley") == 110


def test_船图边必须指向存在的舱室() -> None:
    with pytest.raises(ValueError, match="不存在的舱室"):
        ShipGraph.model_validate(
            {
                "places": [{"id": "cabin", "name": "寝室"}],
                "edges": [{"a": "cabin", "b": "nowhere", "seconds": 10}],
            }
        )


def test_航次状态与曲率航行通信中断() -> None:
    graph = load_ship()
    assert graph.voyage.status == "cruise"
    assert graph.comms_signal("bridge") == "strong"
    assert graph.nearest_signal_place("engine") == ("incubator", 90)

    curved = graph.model_copy(
        update={"voyage": graph.voyage.model_copy(update={"status": "curvature"})}
    )
    assert curved.comms_signal("bridge") == "none"
    assert curved.nearest_signal_place("engine") is None
