"""Aliya 控制飞船的航次逻辑测试：动作校验、状态流转与持久化。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.aliya.life.voyage import (
    ShipControlError,
    VoyageStore,
    apply_ship_action,
    describe_voyage,
)
from agent.cosmos.contracts.ship import ShipVoyage

BASE = ShipVoyage(
    status="cruise",
    destination="深空观测点",
    eta_hours=36.0,
    gravity=1.0,
    note="巡航中",
)


def test_改航向会进入巡航并更新目的地() -> None:
    voyage = apply_ship_action(BASE, "set_course", destination="ESTANU", eta_hours=12)
    assert voyage.status == "cruise"
    assert voyage.destination == "ESTANU"
    assert voyage.eta_hours == 12
    assert "ESTANU" in voyage.note


def test_没有目的地不能改航向也不能进曲率() -> None:
    with pytest.raises(ShipControlError, match="目的地"):
        _ = apply_ship_action(BASE, "set_course", destination="  ")
    no_destination = BASE.model_copy(update={"destination": ""})
    with pytest.raises(ShipControlError, match="没有目的地"):
        _ = apply_ship_action(no_destination, "engage_curvature")


def test_曲率航行进出与通信中断() -> None:
    curved = apply_ship_action(BASE, "engage_curvature")
    assert curved.status == "curvature"
    assert "通信中断" in curved.note
    with pytest.raises(ShipControlError, match="不能改航向"):
        _ = apply_ship_action(curved, "set_course", destination="别处")
    with pytest.raises(ShipControlError, match="不能悬停"):
        _ = apply_ship_action(curved, "hold")
    assert apply_ship_action(curved, "disengage_curvature").status == "cruise"


def test_重力范围与悬停() -> None:
    light = apply_ship_action(BASE, "set_gravity", gravity=0.0)
    assert light.gravity == 0.0
    with pytest.raises(ShipControlError, match="0 到 2g"):
        _ = apply_ship_action(BASE, "set_gravity", gravity=3)
    held = apply_ship_action(BASE, "hold")
    assert held.status == "orbit" and held.eta_hours is None


def test_未知动作被拒绝() -> None:
    with pytest.raises(ShipControlError, match="不认识"):
        _ = apply_ship_action(BASE, "open_airlock")


async def test_航次持久化与损坏回退(tmp_path: Path) -> None:
    store = VoyageStore(tmp_path)
    assert await store.load(BASE) == BASE
    curved = apply_ship_action(BASE, "engage_curvature")
    await store.save(curved)
    assert (await store.load(BASE)).status == "curvature"
    (tmp_path / "voyage.json").write_text("{broken", encoding="utf-8")
    assert await store.load(BASE) == BASE


def test_航次一句话描述() -> None:
    text = describe_voyage(BASE)
    assert "宇宙巡航" in text and "深空观测点" in text and "36 小时后到达" in text
