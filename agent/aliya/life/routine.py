"""船上的作息锚点：睡眠、三餐、洗漱与锻炼。

作息不是精确到分钟的固定时刻表：每天按日期生成一份略有浮动的日常节奏
（起床/入睡、三餐、洗漱与锻炼窗口都会前后漂移，锻炼也不是每天都排，失眠
只发生在部分夜晚），同一日期内保持稳定，跨进程/重启不漂移。参考 ISS 的
作息约束：约 8 小时睡眠、规律锻炼（NASA 宇航员平均每天约 2 小时，这里按
她的体力与船上条件压到 35 分钟）、三餐与洗漱分开；具体时长与地点由船图
约束，船图里没有对应舱室时直接跳过。
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from agent.aliya.life.models import ActivityState, PendingActivity
from agent.aliya.life.ship import ShipAdapter

#: 错过饭点后仍可补吃的宽限
_MEAL_GRACE = timedelta(minutes=45)
#: 距上次吃饭超过这个时长算饿；洗漱与锻炼同理
_MEAL_INTERVAL = timedelta(hours=4)
_HYGIENE_INTERVAL = timedelta(hours=16)
_EXERCISE_INTERVAL = timedelta(hours=20)
_MINUTES_PER_DAY = 24 * 60

SLEEP_PLACE = "cabin"
MEAL_PLACE = "galley"
HYGIENE_PLACE = "hygiene"
EXERCISE_PLACE = "gym"

#: 失眠时插的一件小事；用标题前缀去重，避免每个 tick 都「睡不着」
INSOMNIA_TITLE = "睡不着，翻会儿手册"


@dataclass(frozen=True, slots=True)
class DailyRhythm:
    """某一天的作息节奏；所有时间都是当天从 0 点起的分钟数。"""

    wake_minute: int
    sleep_minute: int
    breakfast_start: int
    breakfast_end: int
    lunch_start: int
    lunch_end: int
    dinner_start: int
    dinner_end: int
    morning_hygiene_end: int
    evening_hygiene_start: int
    exercise_start: int
    exercise_end: int
    #: 今天是否安排锻炼（大多数日子安排，偶尔跳过）
    exercise_day: bool
    #: 今晚是否容易失眠
    insomnia: bool


def rhythm_for(day: date) -> DailyRhythm:
    """按日期生成当天的作息；同一天永远相同，不同天略有浮动。"""
    seed = int.from_bytes(
        hashlib.blake2b(day.isoformat().encode("utf-8"), digest_size=8).digest(), "big"
    )
    rng = random.Random(seed)
    wake = 6 * 60 + 10 + rng.randint(0, 70)  # 06:10–07:20
    sleep = 22 * 60 + 40 + rng.randint(0, 60)  # 22:40–23:40
    breakfast = wake + 25 + rng.randint(0, 35)  # 起床后 25–60 分钟
    lunch = 11 * 60 + 45 + rng.randint(0, 45)  # 11:45–12:30
    dinner = 18 * 60 + rng.randint(0, 60)  # 18:00–19:00
    exercise_start = 15 * 60 + rng.randint(0, 60)  # 15:00–16:00
    return DailyRhythm(
        wake_minute=wake,
        sleep_minute=sleep,
        breakfast_start=breakfast,
        breakfast_end=breakfast + rng.randint(60, 90),
        lunch_start=lunch,
        lunch_end=lunch + rng.randint(60, 90),
        dinner_start=dinner,
        dinner_end=dinner + rng.randint(75, 105),
        morning_hygiene_end=wake + rng.randint(60, 90),
        evening_hygiene_start=sleep - rng.randint(60, 90),
        exercise_start=exercise_start,
        exercise_end=exercise_start + rng.randint(90, 120),
        exercise_day=rng.random() < 0.8,
        insomnia=rng.random() < 0.35,
    )


def describe_rhythm(now: datetime) -> str:
    """把当天作息压成一句话，供规划提示词使用。"""
    rhythm = rhythm_for(now.date())
    exercise = "今天安排了锻炼" if rhythm.exercise_day else "今天不排锻炼"
    return (
        f"起床约 {_clock(rhythm.wake_minute)}，入睡约 {_clock(rhythm.sleep_minute)}；"
        f"早饭约 {_clock(rhythm.breakfast_start)}，午饭约 {_clock(rhythm.lunch_start)}，"
        f"晚饭约 {_clock(rhythm.dinner_start)}；{exercise}"
    )


def in_sleep_window(now: datetime, rhythm: DailyRhythm | None = None) -> bool:
    """是否处在当天的夜间窗口内（入睡到次日起床）。"""
    rhythm = rhythm or rhythm_for(now.date())
    minute = _minute_of_day(now)
    return minute >= rhythm.sleep_minute or minute < rhythm.wake_minute


def hours_since(now: datetime, then: datetime | None) -> float | None:
    if then is None:
        return None
    return max(0.0, (now - then).total_seconds() / 3600)


def due_routine(
    now: datetime,
    state: ActivityState,
    adapter: ShipAdapter,
    recent: list[dict[str, object]] | None = None,
    rhythm: DailyRhythm | None = None,
) -> PendingActivity | None:
    """返回此刻该做的作息活动；没有到点的事返回 None。"""
    rhythm = rhythm or rhythm_for(now.date())
    if in_sleep_window(now, rhythm):
        return _sleep(now, state, adapter, recent or [], rhythm)
    hygiene = _hygiene(now, state, adapter, rhythm)
    if hygiene is not None:
        return hygiene
    meal = _meal(now, state, adapter, rhythm)
    if meal is not None:
        return meal
    return _exercise(now, state, adapter, rhythm)


def _sleep(
    now: datetime,
    state: ActivityState,
    adapter: ShipAdapter,
    recent: list[dict[str, object]],
    rhythm: DailyRhythm,
) -> PendingActivity | None:
    if adapter.place(SLEEP_PLACE) is None or not adapter.supports(SLEEP_PLACE, "rest"):
        return None
    # 凌晨时这一觉是昨晚开始的：失眠判断用昨晚的节奏，起床时间用今天的
    night = rhythm
    sleep_start = _day_start(now) + timedelta(minutes=rhythm.sleep_minute)
    if _minute_of_day(now) < rhythm.wake_minute:
        night = rhythm_for(now.date() - timedelta(days=1))
        sleep_start = _day_start(now) - timedelta(days=1) + timedelta(minutes=night.sleep_minute)
    just_lay_down = 0 <= (now - sleep_start).total_seconds() <= 3600
    if (
        just_lay_down
        and night.insomnia
        and state.energy >= 0.8
        and not any(str(item.get("title", "")).startswith(INSOMNIA_TITLE) for item in recent)
    ):
        return PendingActivity(
            title=INSOMNIA_TITLE,
            place=SLEEP_PLACE,
            kind="read",
            expected_minutes=25,
            interruptibility="high",
            output_hint="就着床头灯看两页，困了就把灯关掉",
        )
    title = "睡觉" if state.place == SLEEP_PLACE else "回寝室睡觉"
    return PendingActivity(
        title=title,
        place=SLEEP_PLACE,
        kind="rest",
        expected_minutes=_sleep_minutes(now, rhythm),
        interruptibility="low",
        output_hint="把灯调暗，睡到自然醒",
    )


def _sleep_minutes(now: datetime, rhythm: DailyRhythm) -> int:
    """按当前时刻算到下次起床的分钟数，限制在 1–10 小时。"""
    minute = _minute_of_day(now)
    if minute >= rhythm.sleep_minute:
        wake = rhythm.wake_minute + _MINUTES_PER_DAY
    else:
        wake = rhythm.wake_minute
    return max(60, min(600, wake - minute))


def _hygiene(
    now: datetime,
    state: ActivityState,
    adapter: ShipAdapter,
    rhythm: DailyRhythm,
) -> PendingActivity | None:
    if adapter.place(HYGIENE_PLACE) is None or not adapter.supports(HYGIENE_PLACE, "hygiene"):
        return None
    last = state.last_hygiene_at
    if last is not None and now - last < _HYGIENE_INTERVAL:
        return None
    minute = _minute_of_day(now)
    in_window = (
        rhythm.wake_minute <= minute < rhythm.morning_hygiene_end
        or rhythm.evening_hygiene_start <= minute < rhythm.sleep_minute
    )
    if not in_window:
        return None
    title = "洗漱" if state.place == HYGIENE_PLACE else "去洗漱间洗漱"
    return PendingActivity(
        title=title,
        place=HYGIENE_PLACE,
        kind="hygiene",
        expected_minutes=20,
        interruptibility="high",
        output_hint="洗漱、换身衣服；淋浴舱的水会回收，别浪费",
    )


def _meal(
    now: datetime,
    state: ActivityState,
    adapter: ShipAdapter,
    rhythm: DailyRhythm,
) -> PendingActivity | None:
    if adapter.place(MEAL_PLACE) is None or not adapter.supports(MEAL_PLACE, "meal"):
        return None
    name = _due_meal_name(now, state, rhythm)
    if name is None:
        return None
    title = f"去食堂吃{name}" if state.place != MEAL_PLACE else f"吃{name}"
    return PendingActivity(
        title=title,
        place=MEAL_PLACE,
        kind="meal",
        expected_minutes=30 if name == "早餐" else 25,
        interruptibility="high",
        output_hint="袋装食品注水加热，吃完顺手把台面擦干净",
    )


def _due_meal_name(now: datetime, state: ActivityState, rhythm: DailyRhythm) -> str | None:
    minute = _minute_of_day(now)
    windows = (
        ("早餐", rhythm.breakfast_start, rhythm.breakfast_end),
        ("午餐", rhythm.lunch_start, rhythm.lunch_end),
        ("晚餐", rhythm.dinner_start, rhythm.dinner_end),
    )
    for name, start, end in windows:
        if not (start <= minute < end + int(_MEAL_GRACE.total_seconds() // 60)):
            continue
        window_start = _day_start(now) + timedelta(minutes=start)
        last = state.last_meal_at
        # 这顿饭已经吃过了
        if last is not None and last >= window_start:
            continue
        # 刚吃过别的，还不饿
        if last is not None and now - last < _MEAL_INTERVAL:
            continue
        return name
    return None


def _exercise(
    now: datetime,
    state: ActivityState,
    adapter: ShipAdapter,
    rhythm: DailyRhythm,
) -> PendingActivity | None:
    if adapter.place(EXERCISE_PLACE) is None or not adapter.supports(EXERCISE_PLACE, "exercise"):
        return None
    if not rhythm.exercise_day:
        return None
    minute = _minute_of_day(now)
    if not rhythm.exercise_start <= minute < rhythm.exercise_end:
        return None
    if state.energy < 0.35:
        return None
    last = state.last_exercise_at
    if last is not None and now - last < _EXERCISE_INTERVAL:
        return None
    title = "活动一下" if state.place == EXERCISE_PLACE else "去健身室活动一下"
    return PendingActivity(
        title=title,
        place=EXERCISE_PLACE,
        kind="exercise",
        expected_minutes=35,
        interruptibility="medium",
        output_hint="阻力带和功率车都行，别练太猛，出一身汗就收",
    )


def _day_start(now: datetime) -> datetime:
    return datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)


def _minute_of_day(now: datetime) -> int:
    return now.hour * 60 + now.minute


def _clock(minute: int) -> str:
    minute %= _MINUTES_PER_DAY
    return f"{minute // 60:02d}:{minute % 60:02d}"
