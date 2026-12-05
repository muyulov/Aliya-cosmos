"""世界状态一致性账本。

世界模型最常见的失效不是「预测错了」，而是「忘了」：任务凭空消失、
她瞬移到另一个舱室、在线信号整段丢失。这里只对比相邻两轮里**可观测
实体**的存在与取值，输出不一致项与一致度分数，交给桥接层折价置信度。

设计边界：

- 只做事实对比，不做语义猜测；解释不了的消失就记为不一致。
- 采集关闭（presence 缺失/unknown）不算世界不一致，那是「看不见」。
- 任务消失只有在没有足够结束结果时才算不一致；有结果就是正常收尾。
- 位置跳变需要「刚换过处境」的证据（`since_minutes` 很小），否则视为瞬移。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from agent.cosmos.contracts import OutcomeSignal, WorldInput

#: 任务结束结果在多长时间内仍能解释「任务消失」（分钟）
TASK_FINISH_WINDOW_MINUTES = 10

#: `since_minutes` 不超过该值时，位置变化视为刚移动过（分钟）
MOVE_WINDOW_MINUTES = 5

#: 一致度下限：即使本轮流失严重，也保留一部分权重，避免单轮抖动把结论清零
MIN_CONSISTENCY = 0.4


@dataclass(frozen=True, slots=True)
class StateDelta:
    """一轮状态对比的结果。"""

    appeared: tuple[str, ...] = ()
    vanished: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    #: 消失/跳变但找不到合理证据的实体
    unexplained: tuple[str, ...] = ()
    #: 1.0 表示与上一轮自洽；越低越可疑
    consistency: float = 1.0

    @property
    def suspicious(self) -> bool:
        return bool(self.unexplained)


@dataclass(slots=True)
class WorldStateLedger:
    """跨轮记忆「世界里有谁」；只保留当前一轮的实体集合。"""

    _entities: dict[str, str] = field(default_factory=dict)

    def observe(self, payload: WorldInput) -> StateDelta:
        """记录本轮实体并返回与上一轮的差异。"""
        current = _extract(payload)
        previous = self._entities
        appeared = tuple(sorted(set(current) - set(previous)))
        vanished = tuple(sorted(set(previous) - set(current)))
        changed = tuple(
            sorted(key for key in set(current) & set(previous) if current[key] != previous[key])
        )
        explained = _explained(vanished, payload)
        unexplained = [key for key in vanished if key not in explained]
        # 位置是「同 key 不同值」，不会出现在 vanished 里；单独判断是否有移动证据。
        if "aliya.place" in changed and not _recent_move(payload):
            unexplained.append("aliya.place")

        total = max(1, len(previous))
        consistency = max(MIN_CONSISTENCY, 1.0 - len(unexplained) / total)
        self._entities = current
        return StateDelta(
            appeared=appeared,
            vanished=vanished,
            changed=changed,
            unexplained=tuple(unexplained),
            consistency=round(consistency, 3),
        )


def _extract(payload: WorldInput) -> dict[str, str]:
    """把输入里可跨轮追踪的实体压成 `key -> 当前取值`。"""
    entities: dict[str, str] = {"link.state": payload.link.state}
    presence = payload.presence
    if presence is not None and presence.online_state != "unknown":
        entities["user.online"] = presence.online_state
    for task in payload.tasks.running:
        # 同一标签的并发任务合并成一条：参谋只需要知道「这件事还在跑」。
        entities[f"task:{task.label}"] = "running"
    state = payload.self_state
    if state is not None:
        if state.location:
            entities["aliya.place"] = state.location
        if state.activity:
            entities["aliya.activity"] = state.activity
    return entities


def _explained(vanished: tuple[str, ...], payload: WorldInput) -> set[str]:
    """给「消失」找证据；找不到的会留在 unexplained 里。"""
    explained: set[str] = set()
    # 按标签配对：任务 A 消失、任务 B 完成不能证明 A 正常收尾。
    # 没有标签的结果不解释任何具体任务——宁可记不一致，也不制造假阴性。
    finished = {
        outcome.label for outcome in _recent_outcomes(payload) if outcome.label
    }
    for key in vanished:
        if key.startswith("task:") and key.removeprefix("task:") in finished:
            explained.add(key)
    if "user.online" in vanished and (
        payload.presence is None or payload.presence.online_state == "unknown"
    ):
        # 采集不到不等于用户状态改变，不应算作世界不一致。
        explained.add("user.online")
    if "aliya.activity" in vanished:
        # 活动结束是正常生命周期（她可能只是闲下来了），不作为世界不一致。
        explained.add("aliya.activity")
    state = payload.self_state
    if "aliya.place" in vanished and (state is None or not state.location):
        # 位置没上报只是「看不见」，不是瞬移；与 presence 缺失同构处理。
        explained.add("aliya.place")
    return explained


def _recent_outcomes(payload: WorldInput) -> tuple[OutcomeSignal, ...]:
    return tuple(
        outcome
        for outcome in payload.tasks.recent_outcomes
        if outcome.finished_minutes_ago <= TASK_FINISH_WINDOW_MINUTES
    )


def _recent_move(payload: WorldInput) -> bool:
    state = payload.self_state
    if state is None or state.since_minutes is None:
        # 没报时长 = 看不见移动证据，不能据此判「瞬移」。
        return True
    return state.since_minutes <= MOVE_WINDOW_MINUTES


__all__ = [
    "MIN_CONSISTENCY",
    "MOVE_WINDOW_MINUTES",
    "TASK_FINISH_WINDOW_MINUTES",
    "StateDelta",
    "WorldStateLedger",
]
