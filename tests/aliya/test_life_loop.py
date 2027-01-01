"""生活状态机测试：到期结束、跨舱移动与到达后开工。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast

from agent.aliya.life.loop import LifeLoop, PlannerPort
from agent.aliya.life.models import Activity, ActivityState, Move, PendingActivity
from agent.aliya.life.routine import rhythm_for
from agent.aliya.life.ship import ShipAdapter
from agent.aliya.life.store import ActivityStore
from agent.cosmos.contracts.ship import ShipGraph

GRAPH = ShipGraph.model_validate(
    {
        "start": "cabin",
        "places": [
            {"id": "cabin", "name": "寝室", "signal": "weak", "activities": ["躺着"]},
            {"id": "engine", "name": "动力室", "signal": "none", "activities": ["修阀门"]},
        ],
        "edges": [{"a": "cabin", "b": "engine", "seconds": 110}],
    }
)
NOW = datetime(2026, 11, 28, 14, 0, tzinfo=UTC)


class StubPlanner:
    calls: int = 0

    def __init__(self) -> None:
        self.calls = 0

    async def plan(self, **_: object) -> list[PendingActivity]:
        self.calls += 1
        return [PendingActivity(title="修阀门", place="engine", kind="repair", expected_minutes=30)]


def build(tmp_path: Path) -> tuple[LifeLoop, StubPlanner, ActivityStore]:
    planner = StubPlanner()
    store = ActivityStore(tmp_path)
    loop = LifeLoop(store, cast("PlannerPort", planner), ShipAdapter(GRAPH), plan_minutes=40)
    return loop, planner, store


async def test_活动到期后落流水并清空(tmp_path: Path) -> None:
    loop, _, store = build(tmp_path)
    state = ActivityState(place="engine", updated_at=NOW)
    state.current = Activity(
        id="act_1",
        title="修阀门",
        place="engine",
        kind="repair",
        started_at=NOW,
        expected_minutes=30,
    )
    await store.save(state)
    decision = await loop.advance(NOW + timedelta(minutes=31))
    assert decision.kind == "wait"
    assert (await store.load()).current is None
    assert store.recent()[0]["id"] == "act_1"


async def test_跨舱室先移动后到达再开活动(tmp_path: Path) -> None:
    loop, _, store = build(tmp_path)
    await store.save(ActivityState(updated_at=NOW))
    moving = await loop.advance(NOW)
    assert moving.kind == "move" and moving.destination == "engine"
    state = await store.load()
    assert state.moving is not None and state.current is None
    assert state.moving.arrive_at - state.moving.departed_at == timedelta(seconds=110)

    waiting = await loop.advance(NOW + timedelta(seconds=10))
    assert waiting.kind == "wait"

    arrived = await loop.advance(NOW + timedelta(seconds=111))
    assert arrived.kind == "move"
    assert (await store.load()).place == "engine"

    started = await loop.advance(NOW + timedelta(seconds=112))
    assert started.kind == "start" and started.activity is not None
    assert started.activity.title == "修阀门"


async def test_移动中不接新活且到期前保持当前活动(tmp_path: Path) -> None:
    loop, _, store = build(tmp_path)
    state = ActivityState(updated_at=NOW)
    state.current = Activity(
        id="act_1",
        title="盯着培养皿",
        place="cabin",
        kind="observe",
        started_at=NOW,
        expected_minutes=30,
    )
    await store.save(state)
    assert (await loop.advance(NOW + timedelta(minutes=1))).kind == "wait"
    assert (await store.load()).current is not None


async def test_到达后上报新地点且可重新规划(tmp_path: Path) -> None:
    loop, _, store = build(tmp_path)
    state = ActivityState(updated_at=NOW)
    state.moving = Move.model_validate(
        {
            "from": "cabin",
            "to": "engine",
            "departed_at": NOW - timedelta(seconds=120),
            "arrive_at": NOW - timedelta(seconds=10),
        }
    )
    await store.save(state)
    decision = await loop.advance(NOW)
    assert decision.kind == "move" and decision.destination == "engine"
    assert (await store.load()).place == "engine"
    assert (await store.load()).moving is None


async def test_休息回升精力而修理消耗(tmp_path: Path) -> None:
    loop, _, store = build(tmp_path)
    state = ActivityState(place="cabin", energy=0.2, updated_at=NOW)
    state.current = Activity(
        id="act_rest", title="躺一会儿", place="cabin", kind="rest",
        started_at=NOW, expected_minutes=30,
    )
    await store.save(state)
    _ = await loop.advance(NOW + timedelta(minutes=31))
    assert (await store.load()).energy > 0.2

    state = ActivityState(place="cabin", energy=0.8, updated_at=NOW)
    state.current = Activity(
        id="act_fix", title="修阀门", place="cabin", kind="repair",
        started_at=NOW, expected_minutes=30,
    )
    await store.save(state)
    _ = await loop.advance(NOW + timedelta(minutes=31))
    assert (await store.load()).energy < 0.8


async def test_不可达地点被丢弃(tmp_path: Path) -> None:
    loop, _, store = build(tmp_path)
    state = ActivityState(updated_at=NOW)
    state.pending = [PendingActivity(title="去火星", place="mars", kind="wander")]
    await store.save(state)
    decision = await loop.advance(NOW)
    assert decision.kind == "wait"
    assert decision.reason == "活动地点不可达"
    assert (await store.load()).pending == []


async def test_规划按最小间隔节流(tmp_path: Path) -> None:
    class EmptyPlanner:
        calls: int = 0

        def __init__(self) -> None:
            self.calls = 0

        async def plan(self, **_: object) -> list[PendingActivity]:
            self.calls += 1
            return []

    planner = EmptyPlanner()
    store = ActivityStore(tmp_path)
    loop = LifeLoop(store, cast("PlannerPort", planner), ShipAdapter(GRAPH), plan_minutes=40)
    assert (await loop.advance(NOW)).reason == "没有可做的事"
    assert planner.calls == 1
    _ = await loop.advance(NOW + timedelta(minutes=1))
    assert planner.calls == 1
    _ = await loop.advance(NOW + timedelta(minutes=41))
    assert planner.calls == 2


ROUTE_GRAPH = ShipGraph.model_validate(
    {
        "start": "cabin",
        "places": [
            {"id": "cabin", "name": "寝室", "supports": ["rest", "read"]},
            {"id": "corridor", "name": "主走廊", "zone": "transit", "supports": ["wander"]},
            {"id": "galley", "name": "食堂", "supports": ["meal"]},
            {"id": "engine", "name": "动力室", "supports": ["repair"]},
        ],
        "edges": [
            {"a": "cabin", "b": "corridor", "seconds": 15},
            {"a": "corridor", "b": "galley", "seconds": 25},
            {"a": "corridor", "b": "engine", "seconds": 60},
        ],
    }
)


class MealPlanner:
    def __init__(self) -> None:
        self.calls = 0

    async def plan(self, **_: object) -> list[PendingActivity]:
        self.calls += 1
        return [
            PendingActivity(title="去食堂吃午饭", place="galley", kind="meal", expected_minutes=25)
        ]


async def test_跨舱移动按路线经过走廊再到达(tmp_path: Path) -> None:
    planner = MealPlanner()
    store = ActivityStore(tmp_path)
    loop = LifeLoop(store, cast("PlannerPort", planner), ShipAdapter(ROUTE_GRAPH))
    await store.save(ActivityState(updated_at=NOW, last_meal_at=NOW - timedelta(hours=1)))

    moving = await loop.advance(NOW)
    assert moving.kind == "move" and moving.destination == "galley"
    state = await store.load()
    assert state.moving is not None and state.moving.route == ["cabin", "corridor", "galley"]
    assert state.moving.arrive_at - state.moving.departed_at == timedelta(seconds=40)

    passing = await loop.advance(NOW + timedelta(seconds=16))
    assert passing.kind == "move" and passing.reason == "经过"
    assert (await store.load()).place == "corridor"

    arrived = await loop.advance(NOW + timedelta(seconds=41))
    assert arrived.kind == "move" and arrived.reason == "到达"
    assert (await store.load()).place == "galley"

    started = await loop.advance(NOW + timedelta(seconds=42))
    assert started.kind == "start" and started.activity is not None
    assert started.activity.kind == "meal"


async def test_饭点先按作息去食堂而不是问规划器(tmp_path: Path) -> None:
    rhythm = rhythm_for(date(2026, 11, 28))
    dinner = datetime(2026, 11, 28, 0, 0, tzinfo=UTC) + timedelta(
        minutes=rhythm.dinner_start + 5
    )
    planner = MealPlanner()
    store = ActivityStore(tmp_path)
    loop = LifeLoop(store, cast("PlannerPort", planner), ShipAdapter(ROUTE_GRAPH))
    await store.save(ActivityState(updated_at=dinner))

    decision = await loop.advance(dinner)
    assert decision.kind == "move" and decision.destination == "galley"
    assert planner.calls == 0


async def test_活动结束时记录吃饭时间并回升精力(tmp_path: Path) -> None:
    loop, _, store = build(tmp_path)
    state = ActivityState(place="cabin", energy=0.5, updated_at=NOW)
    state.current = Activity(
        id="act_meal", title="吃午饭", place="cabin", kind="meal",
        started_at=NOW - timedelta(minutes=26), expected_minutes=25,
    )
    await store.save(state)
    _ = await loop.advance(NOW)
    loaded = await store.load()
    assert loaded.last_meal_at == NOW
    assert loaded.energy > 0.5


async def test_舱室功能不符的活动被丢弃(tmp_path: Path) -> None:
    store = ActivityStore(tmp_path)
    loop = LifeLoop(store, cast("PlannerPort", MealPlanner()), ShipAdapter(ROUTE_GRAPH))
    state = ActivityState(
        place="engine",
        updated_at=NOW,
        last_meal_at=NOW - timedelta(hours=1),
        last_hygiene_at=NOW - timedelta(hours=1),
        last_exercise_at=NOW - timedelta(hours=1),
    )
    state.pending = [PendingActivity(title="在动力室吃饭", place="engine", kind="meal")]
    await store.save(state)
    decision = await loop.advance(NOW)
    assert decision.kind == "wait" and decision.reason == "活动与舱室不符"
    assert (await store.load()).pending == []


async def test_世界推理给的去向可跨多步并折成舱室支持的活动(tmp_path: Path) -> None:
    planner = MealPlanner()
    store = ActivityStore(tmp_path)
    loop = LifeLoop(store, cast("PlannerPort", planner), ShipAdapter(ROUTE_GRAPH))
    await store.save(ActivityState(updated_at=NOW, last_meal_at=NOW - timedelta(hours=1)))

    decision = await loop.advance(NOW, suggested_next="move", preferred_target="galley")
    assert decision.kind == "move" and decision.destination == "galley"
    state = await store.load()
    assert state.pending and state.pending[0].kind == "meal"
    assert state.moving is not None and state.moving.route == ["cabin", "corridor", "galley"]


async def test_作息到点会替换已排队的待办(tmp_path: Path) -> None:
    rhythm = rhythm_for(date(2026, 11, 28))
    dinner = datetime(2026, 11, 28, 0, 0, tzinfo=UTC) + timedelta(
        minutes=rhythm.dinner_start + 5
    )
    store = ActivityStore(tmp_path)
    loop = LifeLoop(store, cast("PlannerPort", MealPlanner()), ShipAdapter(ROUTE_GRAPH))
    state = ActivityState(place="cabin", updated_at=dinner)
    state.pending = [
        PendingActivity(title="再坐一会儿", place="cabin", kind="read", expected_minutes=30)
    ]
    await store.save(state)

    decision = await loop.advance(dinner)
    assert decision.kind == "move" and decision.destination == "galley"
    loaded = await store.load()
    assert [item.kind for item in loaded.pending] == ["meal"]


async def test_活动结束写入结果并留出收尾时间(tmp_path: Path) -> None:
    loop, _, store = build(tmp_path)
    state = ActivityState(place="engine", energy=0.8, updated_at=NOW)
    state.current = Activity(
        id="act_1",
        title="修阀门",
        place="engine",
        kind="repair",
        started_at=NOW,
        expected_minutes=30,
        notes="阀门拧紧了",
    )
    await store.save(state)

    ended = await loop.advance(NOW + timedelta(minutes=31))
    assert ended.reason == "活动到期"
    loaded = await store.load()
    assert loaded.current is None
    assert loaded.settle_until is not None
    assert loaded.last_finished_title == "修阀门"
    assert store.recent()[0]["notes"] == "阀门拧紧了"

    loaded.pending = [
        PendingActivity(title="再修一个", place="engine", kind="repair", expected_minutes=20)
    ]
    await store.save(loaded)
    settling = await loop.advance(NOW + timedelta(minutes=32))
    assert settling.reason == "收尾中"

    started = await loop.advance(NOW + timedelta(minutes=35))
    assert started.kind == "start" and started.activity is not None
    assert started.activity.title == "再修一个"


async def test_暂停中的活动不会到期(tmp_path: Path) -> None:
    loop, _, store = build(tmp_path)
    state = ActivityState(place="engine", energy=0.8, updated_at=NOW)
    activity = Activity(
        id="act_1", title="修阀门", place="engine", kind="repair",
        started_at=NOW, expected_minutes=30,
    )
    activity.pause(NOW + timedelta(minutes=10))
    state.current = activity
    await store.save(state)

    waiting = await loop.advance(NOW + timedelta(minutes=45))
    assert waiting.reason == "活动未到期"
    assert (await store.load()).current is not None


async def test_失眠阅读会压过还在排队的待办(tmp_path: Path) -> None:
    from datetime import date

    from agent.aliya.life.routine import INSOMNIA_TITLE

    rhythm = rhythm_for(date(2026, 11, 29))
    assert rhythm.insomnia
    tonight = datetime(2026, 11, 29, 0, 0, tzinfo=UTC) + timedelta(
        minutes=rhythm.sleep_minute + 5
    )
    store = ActivityStore(tmp_path)
    loop = LifeLoop(store, cast("PlannerPort", MealPlanner()), ShipAdapter(ROUTE_GRAPH))
    state = ActivityState(place="cabin", energy=0.95, updated_at=tonight)
    state.pending = [
        PendingActivity(title="再坐一会儿", place="cabin", kind="read", expected_minutes=30)
    ]
    await store.save(state)

    decision = await loop.advance(tonight)
    assert decision.kind == "start" and decision.activity is not None
    assert decision.activity.title == INSOMNIA_TITLE
