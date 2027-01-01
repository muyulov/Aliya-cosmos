"""作息锚点测试：睡眠、三餐、洗漱与锻炼按当天节奏触发。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime

from agent.aliya.life.models import ActivityState
from agent.aliya.life.routine import (
    EXERCISE_PLACE,
    HYGIENE_PLACE,
    INSOMNIA_TITLE,
    MEAL_PLACE,
    SLEEP_PLACE,
    DailyRhythm,
    describe_rhythm,
    due_routine,
    in_sleep_window,
    rhythm_for,
)
from agent.aliya.life.ship import ShipAdapter
from agent.cosmos.contracts.ship import ShipGraph

GRAPH = ShipGraph.model_validate(
    {
        "start": "cabin",
        "places": [
            {"id": "cabin", "name": "寝室", "zone": "habitation", "supports": ["rest", "read"]},
            {"id": "galley", "name": "食堂", "zone": "habitation", "supports": ["meal"]},
            {"id": "hygiene", "name": "洗漱间", "zone": "habitation", "supports": ["hygiene"]},
            {"id": "gym", "name": "健身室", "zone": "habitation", "supports": ["exercise"]},
            {"id": "corridor", "name": "走廊", "zone": "transit", "supports": ["wander"]},
        ],
        "edges": [
            {"a": "cabin", "b": "corridor", "seconds": 10},
            {"a": "corridor", "b": "galley", "seconds": 20},
            {"a": "corridor", "b": "hygiene", "seconds": 20},
            {"a": "corridor", "b": "gym", "seconds": 20},
        ],
    }
)
ADAPTER = ShipAdapter(GRAPH)

#: 固定节奏用于断言精确分钟数；真实节奏由 rhythm_for(日期) 生成
FIXED = DailyRhythm(
    wake_minute=6 * 60 + 30,
    sleep_minute=23 * 60,
    breakfast_start=7 * 60,
    breakfast_end=8 * 60 + 30,
    lunch_start=12 * 60,
    lunch_end=13 * 60,
    dinner_start=18 * 60,
    dinner_end=19 * 60 + 30,
    morning_hygiene_end=8 * 60,
    evening_hygiene_start=21 * 60 + 30,
    exercise_start=15 * 60 + 30,
    exercise_end=18 * 60,
    exercise_day=True,
    insomnia=True,
)


def _at(hour: int, minute: int = 0, day: int = 28) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def test_作息按日期浮动但同日稳定() -> None:
    first = rhythm_for(date(2026, 11, 28))
    again = rhythm_for(date(2026, 11, 28))
    other = rhythm_for(date(2026, 11, 29))
    assert first == again
    assert (first.wake_minute, first.sleep_minute) != (other.wake_minute, other.sleep_minute)
    assert 6 * 60 + 10 <= first.wake_minute <= 6 * 60 + 80
    assert 22 * 60 + 40 <= first.sleep_minute <= 23 * 60 + 40
    assert first.exercise_start >= 15 * 60 and first.exercise_end <= 19 * 60


def test_作息一句话描述带当天时间() -> None:
    text = describe_rhythm(_at(14, 0))
    assert "起床约" in text and "入睡约" in text and "晚饭约" in text
    assert "今天安排了锻炼" in text or "今天不排锻炼" in text


def test_夜间窗口跟随当天入睡与起床时间() -> None:
    assert in_sleep_window(_at(23, 0), FIXED)
    assert in_sleep_window(_at(2, 0), FIXED)
    assert in_sleep_window(_at(6, 29), FIXED)
    assert not in_sleep_window(_at(6, 30), FIXED)
    assert not in_sleep_window(_at(22, 59), FIXED)
    late = replace(FIXED, sleep_minute=23 * 60 + 40)
    assert not in_sleep_window(_at(23, 0), late)
    assert in_sleep_window(_at(23, 45), late)


def test_深夜从动力舱回寝室睡觉() -> None:
    state = ActivityState(place="engine", energy=0.6, updated_at=_at(23, 0))
    item = due_routine(_at(23, 0), state, ADAPTER, rhythm=FIXED)
    assert item is not None
    assert item.kind == "rest" and item.place == SLEEP_PLACE
    assert item.title == "回寝室睡觉"
    assert item.expected_minutes == 450
    assert item.interruptibility == "low"


def test_已在寝室时直接睡觉且剩余时长按当天起床时间计算() -> None:
    state = ActivityState(place="cabin", energy=0.6, updated_at=_at(2, 0))
    item = due_routine(_at(2, 0), state, ADAPTER, rhythm=FIXED)
    assert item is not None and item.title == "睡觉"
    assert item.expected_minutes == 270


def test_失眠只在容易失眠的夜晚出现且只插一次() -> None:
    state = ActivityState(place="cabin", energy=0.95, updated_at=_at(23, 0))
    first = due_routine(_at(23, 0), state, ADAPTER, rhythm=FIXED)
    assert first is not None and first.title == INSOMNIA_TITLE and first.kind == "read"
    again = due_routine(
        _at(23, 30),
        state,
        ADAPTER,
        [{"title": INSOMNIA_TITLE, "at": "2026-11-28T23:25:00"}],
        rhythm=FIXED,
    )
    assert again is not None and again.kind == "rest"
    calm = replace(FIXED, insomnia=False)
    assert due_routine(_at(23, 0), state, ADAPTER, rhythm=calm).kind == "rest"


def test_早上先洗漱再吃早餐() -> None:
    state = ActivityState(
        place="cabin",
        last_meal_at=_at(19, 0, day=27),
        last_hygiene_at=_at(20, 0, day=26),
        updated_at=_at(7, 0),
    )
    first = due_routine(_at(7, 0), state, ADAPTER, rhythm=FIXED)
    assert first is not None and first.kind == "hygiene" and first.place == HYGIENE_PLACE
    state.last_hygiene_at = _at(7, 20)
    second = due_routine(_at(7, 20), state, ADAPTER, rhythm=FIXED)
    assert second is not None and second.kind == "meal" and second.place == MEAL_PLACE
    assert second.title == "去食堂吃早餐"


def test_饭点错过仍可补吃但吃过就不再吃() -> None:
    state = ActivityState(place="cabin", last_meal_at=_at(7, 30), updated_at=_at(13, 30))
    item = due_routine(_at(13, 30), state, ADAPTER, rhythm=FIXED)
    assert item is not None and item.kind == "meal" and "午餐" in item.title
    state.last_meal_at = _at(13, 40)
    assert due_routine(_at(13, 40), state, ADAPTER, rhythm=FIXED) is None


def test_下午到点锻炼且精力太低不练() -> None:
    state = ActivityState(
        place="cabin",
        energy=0.8,
        last_exercise_at=_at(16, 0, day=27),
        last_meal_at=_at(12, 30),
        last_hygiene_at=_at(7, 0),
        updated_at=_at(16, 0),
    )
    item = due_routine(_at(16, 0), state, ADAPTER, rhythm=FIXED)
    assert item is not None and item.kind == "exercise" and item.place == EXERCISE_PLACE
    state.energy = 0.2
    assert due_routine(_at(16, 0), state, ADAPTER, rhythm=FIXED) is None
    rest_day = replace(FIXED, exercise_day=False)
    state.energy = 0.8
    assert due_routine(_at(16, 0), state, ADAPTER, rhythm=rest_day) is None


def test_白天没有到点的作息就不插手() -> None:
    state = ActivityState(
        place="cabin",
        last_meal_at=_at(12, 30),
        last_hygiene_at=_at(7, 0),
        last_exercise_at=_at(16, 0, day=27),
        updated_at=_at(14, 0),
    )
    assert due_routine(_at(14, 0), state, ADAPTER, rhythm=FIXED) is None


def test_船图缺少对应舱室时跳过锚点() -> None:
    graph = ShipGraph.model_validate(
        {"places": [{"id": "cabin", "name": "寝室", "supports": ["rest"]}]}
    )
    state = ActivityState(place="cabin", energy=0.6, updated_at=_at(23, 0))
    # 睡觉不需要额外舱室，仍会触发；吃饭需要 galley，缺失就跳过
    assert due_routine(_at(23, 0), state, ShipAdapter(graph), rhythm=FIXED) is not None
    assert due_routine(_at(12, 30), state, ShipAdapter(graph), rhythm=FIXED) is None
