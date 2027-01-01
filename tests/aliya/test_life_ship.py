"""Aliya 侧船图适配测试：邻接、可达活动与通信条件取值。"""

from __future__ import annotations

from datetime import UTC, datetime

from agent.aliya.life.models import Move
from agent.aliya.life.ship import ShipAdapter
from agent.cosmos.contracts.ship import ShipGraph

GRAPH = ShipGraph.model_validate(
    {
        "start": "cabin",
        "places": [
            {"id": "cabin", "name": "寝室", "signal": "weak", "activities": ["躺着"]},
            {"id": "engine", "name": "动力室", "signal": "none", "activities": ["修阀门"]},
            {"id": "galley", "name": "食堂", "signal": "strong", "activities": ["找点甜的"]},
        ],
        "edges": [
            {"a": "cabin", "b": "engine", "seconds": 110},
            {"a": "cabin", "b": "galley", "seconds": 50},
        ],
    }
)


def test_适配邻接与可达活动() -> None:
    adapter = ShipAdapter(GRAPH)
    assert set(adapter.neighbors("cabin")) == {"engine", "galley"}
    assert adapter.travel_seconds("cabin", "engine") == 110
    assert adapter.activities_at("engine") == ["修阀门"]
    assert adapter.name_of("galley") == "食堂"


def test_移动中取两端较差信号() -> None:
    adapter = ShipAdapter(GRAPH)
    now = datetime(2026, 11, 28, 14, 0, tzinfo=UTC)
    move = Move.model_validate(
        {"from": "engine", "to": "galley", "departed_at": now, "arrive_at": now}
    )
    assert adapter.comms_at("engine", moving=move) == "none"
    assert adapter.comms_at("galley", moving=None) == "strong"


def test_适配路径_最近信号与舱室功能() -> None:
    from agent.cosmos.contracts.ship import load_ship

    adapter = ShipAdapter(load_ship())
    route = adapter.route("engine", "galley")
    assert route is not None and route[0] == "engine" and route[-1] == "galley"
    assert adapter.travel_seconds("engine", "galley") == 110
    assert adapter.nearest_signal_place("engine") == ("incubator", 90)
    assert adapter.supports("galley", "meal") and not adapter.supports("engine", "meal")
    assert adapter.is_transit("corridor_b")
    nearby = [place.id for place, _ in adapter.nearby("engine")]
    assert "galley" in nearby and "corridor_b" not in nearby


def test_经过走廊时按所在舱室取信号() -> None:
    from agent.cosmos.contracts.ship import load_ship

    adapter = ShipAdapter(load_ship())
    now = datetime(2026, 11, 28, 14, 0, tzinfo=UTC)
    move = Move.model_validate(
        {
            "from": "engine",
            "to": "galley",
            "departed_at": now,
            "arrive_at": now,
            "route": ["engine", "corridor_b", "corridor_a", "galley"],
        }
    )
    assert adapter.comms_now("engine", moving=move) == "none"
    assert adapter.comms_now("corridor_b", moving=move) == "weak"
    assert adapter.comms_now("corridor_a", moving=move) == "strong"
    assert adapter.comms_now("galley", moving=move) == "strong"


def test_曲率航行时全船无信号() -> None:
    from agent.cosmos.contracts.ship import load_ship

    graph = load_ship()
    curved = graph.model_copy(
        update={"voyage": graph.voyage.model_copy(update={"status": "curvature"})}
    )
    adapter = ShipAdapter(curved)
    assert adapter.comms_now("bridge") == "none"
    assert adapter.comms_now("galley") == "none"
    assert adapter.nearest_signal_place("galley") is None
    assert adapter.voyage.status == "curvature"
