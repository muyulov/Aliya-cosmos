"""零 LLM 状态机：到点结束、移动经过/到达、取下一个活动；只负责时间感。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol

from loguru import logger

from agent.aliya.life.models import Activity, ActivityState, Move, PendingActivity
from agent.aliya.life.routine import SLEEP_PLACE, due_routine, hours_since
from agent.aliya.life.ship import ShipAdapter
from agent.aliya.life.store import ActivityStore


class PlannerPort(Protocol):
    """生活规划器只需要这一个方法；测试替身与真实实现都按结构匹配。"""

    async def plan(
        self,
        *,
        place: str,
        energy: float,
        now: datetime,
        recent: list[str],
        hours_since_meal: float | None = None,
        hours_since_hygiene: float | None = None,
        hours_since_exercise: float | None = None,
    ) -> list[PendingActivity]: ...


#: 每分钟精力消耗；修理与锻炼最费神，阅读最省
_ENERGY_PER_MINUTE: dict[str, float] = {
    "repair": 0.003,
    "observe": 0.0015,
    "wander": 0.002,
    "social": 0.0015,
    "organize": 0.0015,
    "read": 0.001,
    "hygiene": 0.001,
    "exercise": 0.004,
}
#: 休息与吃饭回升精力
_ENERGY_GAIN_PER_MINUTE: dict[str, float] = {
    "rest": 0.003,
    "meal": 0.0015,
}


@dataclass(slots=True)
class LifeDecision:
    kind: Literal["start", "move", "wait"]
    activity: PendingActivity | None = None
    destination: str | None = None
    reason: str = ""


class LifeLoop:
    """每次 tick 只推进一步：到点收尾、移动到站/经过、或开始下一件事。"""

    def __init__(
        self,
        store: ActivityStore,
        planner: PlannerPort,
        adapter: ShipAdapter,
        *,
        plan_minutes: int = 40,
    ) -> None:
        self._store: ActivityStore = store
        self._planner: PlannerPort = planner
        self._adapter: ShipAdapter = adapter
        self._plan_minutes: int = plan_minutes
        self._last_plan_at: datetime | None = None

    async def advance(
        self,
        now: datetime,
        *,
        suggested_next: str | None = None,
        preferred_target: str | None = None,
    ) -> LifeDecision:
        state = await self._store.load()

        if state.moving is not None:
            return await self._advance_move(state, now)

        if state.current is not None:
            elapsed = state.current.elapsed_seconds(now) / 60
            if elapsed < state.current.expected_minutes:
                return LifeDecision("wait", reason="活动未到期")
            finished = state.current
            finished_title = finished.title
            await self._store.append(
                state,
                ended_at=now,
                notes=finished.notes,
                turns=1 if finished.turn_done else 0,
            )
            state.current = None
            state.energy = _energy_after(finished, state.energy)
            _mark_need_done(state, finished.kind, now)
            # 结束后留一小段收尾/过渡，不立刻无缝跳进下一件事
            state.settle_until = now + timedelta(minutes=_settle_minutes(finished.kind))
            state.last_finished_title = finished_title
            state.last_finished_at = now
            await self._store.save(state)
            logger.info("活动结束", 活动=finished_title)
            # 收尾本身不触发新回合：本 tick 只负责把旧活动送进流水
            return LifeDecision("wait", reason="活动到期")

        if state.settle_until is not None:
            if now < state.settle_until:
                return LifeDecision("wait", reason="收尾中")
            state.settle_until = None
            await self._store.save(state)

        # 作息不是硬性时刻表：睡觉和三餐到点会替换还没开始的待办；
        # 洗漱、锻炼这类软锚点只在待办空档里补，不打断她已经排好的事。
        routine = due_routine(now, state, self._adapter, self._store.recent(10))
        # 睡觉（含睡前的失眠阅读）与三餐是硬锚点；洗漱、锻炼只在待办空档补
        hard_routine = routine is not None and (
            routine.kind in {"rest", "meal"} or routine.place == SLEEP_PLACE
        )
        if routine is not None and (hard_routine or not state.pending):
            if state.pending:
                logger.info(
                    "作息到点，替换待办",
                    活动=routine.title,
                    放弃=[item.title for item in state.pending],
                )
            state.pending = [routine]
            await self._store.save(state)
        elif not state.pending:
            # 世界推理给出方向时，插一条去目标舱室的活动；走廊不作为目的地
            if (
                preferred_target is not None
                and suggested_next != "stay"
                and preferred_target != state.place
                and self._adapter.travel_seconds(state.place, preferred_target) is not None
                and not self._adapter.is_transit(preferred_target)
            ):
                state.pending = [self._go_and_see(preferred_target)]
                await self._store.save(state)
            elif self._plan_due(now):
                state.pending = await self._planner.plan(
                    place=state.place,
                    energy=state.energy,
                    now=now,
                    recent=_recent_lines(self._store.recent(10)),
                    hours_since_meal=hours_since(now, state.last_meal_at),
                    hours_since_hygiene=hours_since(now, state.last_hygiene_at),
                    hours_since_exercise=hours_since(now, state.last_exercise_at),
                )
                self._last_plan_at = now
                await self._store.save(state)

        if not state.pending:
            return LifeDecision("wait", reason="没有可做的事")

        item = state.pending[0]
        seconds = self._adapter.travel_seconds(state.place, item.place)
        if seconds is None:
            logger.warning("活动地点不可达，丢弃", 地点=item.place)
            state.pending = state.pending[1:]
            await self._store.save(state)
            return LifeDecision("wait", reason="活动地点不可达")
        if not self._adapter.supports(item.place, item.kind):
            logger.warning("活动与舱室功能不符，丢弃", 地点=item.place, 类型=item.kind)
            state.pending = state.pending[1:]
            await self._store.save(state)
            return LifeDecision("wait", reason="活动与舱室不符")

        if item.place != state.place:
            route = self._adapter.route(state.place, item.place) or [state.place, item.place]
            state.moving = Move.model_validate(
                {
                    "from": state.place,
                    "to": item.place,
                    "departed_at": now,
                    "arrive_at": now + timedelta(seconds=seconds),
                    "route": route,
                }
            )
            await self._store.save(state)
            logger.info("开始移动", 起点=state.place, 终点=item.place, 秒=seconds)
            return LifeDecision("move", destination=item.place, reason="去活动地点")

        state.pending = state.pending[1:]
        state.current = Activity(
            id=f"act_{uuid.uuid4().hex[:8]}",
            title=item.title,
            place=item.place,
            kind=item.kind,
            started_at=now,
            expected_minutes=item.expected_minutes,
            interruptibility=item.interruptibility,
            output_hint=item.output_hint,
        )
        await self._store.save(state)
        logger.info("活动开始", 活动=item.title, 地点=item.place)
        return LifeDecision("start", activity=item, reason="开始下一个活动")

    async def _advance_move(self, state: ActivityState, now: datetime) -> LifeDecision:
        """按路线推进：经过走廊时更新当前位置，到终点才算到达。"""
        move = state.moving
        assert move is not None
        route = move.route or [move.from_, move.to]
        if now < move.arrive_at:
            index = route.index(state.place) if state.place in route else 0
            elapsed = (now - move.departed_at).total_seconds()
            reached = index
            travelled = 0.0
            for position in range(index + 1, len(route)):
                leg = self._adapter.travel_seconds(route[position - 1], route[position])
                if leg is None:
                    break
                travelled += leg
                if elapsed >= travelled:
                    reached = position
                else:
                    break
            if reached > index:
                state.place = route[reached]
                await self._store.save(state)
                logger.info("移动经过", 地点=state.place)
                return LifeDecision("move", destination=state.place, reason="经过")
            return LifeDecision("wait", reason="在路上")

        place = move.to
        state.moving = None
        state.current = None
        state.place = place
        await self._store.save(state)
        logger.info("移动已到达", 地点=place)
        return LifeDecision("move", destination=place, reason="到达")

    def _go_and_see(self, target: str) -> PendingActivity:
        """把世界推理给的去向折成一件具体的小事，地点功能决定活动类型。"""
        place = self._adapter.place(target)
        kind = "observe"
        if place is not None and place.supports and "observe" not in place.supports:
            kind = place.supports[0]
        return PendingActivity(
            title=f"去{self._adapter.name_of(target)}看看",
            place=target,
            kind=kind,
            expected_minutes=20,
            interruptibility="high",
        )

    def _plan_due(self, now: datetime) -> bool:
        """规划节流：没有活动时不必每个 tick 都问一次模型。"""
        if self._last_plan_at is None:
            return True
        return now - self._last_plan_at >= timedelta(minutes=self._plan_minutes)


def _recent_lines(entries: list[dict[str, object]]) -> list[str]:
    lines: list[str] = []
    for item in entries:
        title = str(item.get("title", "")).strip()
        notes = str(item.get("notes", "")).strip()
        if not title:
            continue
        lines.append(f"{title}：{notes}" if notes else title)
    return lines


def _settle_minutes(kind: str) -> int:
    """活动结束后的收尾时间：动手类的活要收拾工具，躺/走/聊不需要。"""
    return {
        "repair": 3,
        "organize": 2,
        "meal": 2,
        "exercise": 2,
        "observe": 1,
        "read": 1,
        "hygiene": 1,
    }.get(kind, 0)


def _mark_need_done(state: ActivityState, kind: str, now: datetime) -> None:
    """活动结束时记下对应需求的时间；只认已完成的活动，不认计划。"""
    if kind == "meal":
        state.last_meal_at = now
    elif kind == "hygiene":
        state.last_hygiene_at = now
    elif kind == "exercise":
        state.last_exercise_at = now


def _energy_after(activity: Activity, energy: float) -> float:
    """按活动类型与叙事时长结算精力；休息与吃饭回升，其余消耗。"""
    minutes = max(1, activity.expected_minutes)
    gain = _ENERGY_GAIN_PER_MINUTE.get(activity.kind)
    if gain is not None:
        return min(1.0, energy + gain * minutes)
    cost = _ENERGY_PER_MINUTE.get(activity.kind, 0.002) * minutes
    return max(0.0, energy - cost)
