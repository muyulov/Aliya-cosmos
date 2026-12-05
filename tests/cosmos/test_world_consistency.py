"""世界一致性账本与自适应前瞻。"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

import pytest

from agent.cosmos.contracts import (
    BeliefState,
    Hypothesis,
    OutcomeSignal,
    PresenceSignal,
    SelfState,
    TaskSignal,
    TaskSignals,
    TimeSignal,
    WorldInference,
    WorldInput,
)
from agent.cosmos.services.world_policy import WorldActionSelector
from agent.cosmos.transport import BusService
from agent.cosmos.world.ledger import WorldStateLedger
from core.config import Settings
from core.service import ClockService
from tests.cosmos.test_world import make_inference, make_service


def _payload(
    *,
    tasks: tuple[str, ...] = (),
    outcomes: tuple[OutcomeSignal, ...] = (),
    presence: PresenceSignal | None = None,
    state: SelfState | None = None,
) -> WorldInput:
    now = datetime.now(UTC)
    return WorldInput(
        generated_at=now,
        time=TimeSignal(now=now, timezone="UTC", period="night"),
        presence=presence,
        tasks=TaskSignals(
            running=[TaskSignal(label=label, agent_name="编辑台") for label in tasks],
            recent_outcomes=list(outcomes),
        ),
        self_state=state,
    )


def test_首轮只建立基线() -> None:
    ledger = WorldStateLedger()
    delta = ledger.observe(
        _payload(
            tasks=("修复登录",),
            presence=PresenceSignal(online_state="online"),
            state=SelfState(location="engine", activity="修阀门", since_minutes=30),
        )
    )
    assert delta.appeared
    assert delta.unexplained == ()
    assert delta.consistency == 1.0


def test_任务凭空消失记为不一致() -> None:
    ledger = WorldStateLedger()
    _ = ledger.observe(_payload(tasks=("修复登录",)))
    delta = ledger.observe(_payload())

    assert "task:修复登录" in delta.unexplained
    assert delta.consistency < 1.0
    assert delta.suspicious is True


def test_任务有结束结果时不算丢失() -> None:
    ledger = WorldStateLedger()
    _ = ledger.observe(_payload(tasks=("修复登录",)))
    delta = ledger.observe(
        _payload(outcomes=(OutcomeSignal(status="ok", label="修复登录", finished_minutes_ago=2),))
    )

    assert delta.unexplained == ()
    assert delta.consistency == 1.0


def test_别的任务完成不能解释本任务消失() -> None:
    ledger = WorldStateLedger()
    _ = ledger.observe(_payload(tasks=("修复登录",)))
    delta = ledger.observe(
        _payload(outcomes=(OutcomeSignal(status="ok", label="整理照片", finished_minutes_ago=2),))
    )

    assert "task:修复登录" in delta.unexplained
    assert delta.consistency < 1.0


def test_位置跳变缺少移动证据记为不一致() -> None:
    ledger = WorldStateLedger()
    _ = ledger.observe(_payload(state=SelfState(location="engine", since_minutes=60)))
    delta = ledger.observe(_payload(state=SelfState(location="galley", since_minutes=60)))

    assert "aliya.place" in delta.unexplained
    assert delta.consistency < 1.0


def test_刚移动过的位置变化是自洽的() -> None:
    ledger = WorldStateLedger()
    _ = ledger.observe(_payload(state=SelfState(location="engine", since_minutes=60)))
    delta = ledger.observe(_payload(state=SelfState(location="galley", since_minutes=1)))

    assert "aliya.place" not in delta.unexplained
    assert delta.consistency == 1.0


def test_活动结束不算世界不一致() -> None:
    ledger = WorldStateLedger()
    _ = ledger.observe(_payload(state=SelfState(location="engine", activity="修阀门")))
    delta = ledger.observe(_payload(state=SelfState(location="engine")))

    assert "aliya.activity" not in delta.unexplained
    assert delta.consistency == 1.0


def test_位置变化但没报时长不算瞬移() -> None:
    ledger = WorldStateLedger()
    _ = ledger.observe(_payload(state=SelfState(location="engine")))
    delta = ledger.observe(_payload(state=SelfState(location="galley")))

    assert "aliya.place" not in delta.unexplained
    assert delta.consistency == 1.0


def test_采集关闭不算世界不一致() -> None:
    ledger = WorldStateLedger()
    _ = ledger.observe(_payload(presence=PresenceSignal(online_state="online")))
    delta = ledger.observe(_payload(presence=None))

    assert "user.online" not in delta.unexplained
    assert delta.consistency == 1.0


def test_桥接层折价置信度并抬高不确定性(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    service = make_service(settings, clock, bus)
    # 先让账本记住一个任务，再构造「任务消失且没有结果」的输入
    _ = service._ledger.observe(_payload(tasks=("修复登录",)))

    result = service._enrich(make_inference(), _payload())

    assert result.state_consistency < 1.0
    assert "task:修复登录" in result.dropped_entities
    assert result.belief is not None
    assert result.belief.uncertainty > 0.0


def test_自适应前瞻按不确定性扩展(settings: Settings, clock: ClockService, bus: BusService) -> None:
    policy = settings.agent.cosmos.world.policy
    policy.horizon = 2
    policy.max_horizon = 3
    policy.adaptive = True
    service = make_service(settings, clock, bus)

    assert service._effective_horizon(BeliefState(uncertainty=0.1)) == 2
    assert service._effective_horizon(BeliefState(uncertainty=0.9)) == 3
    # 没有信念时按中性 0.5 处理，不额外扩展
    assert service._effective_horizon(None) == 2


def test_关闭自适应时保持固定深度(settings: Settings, clock: ClockService, bus: BusService) -> None:
    policy = settings.agent.cosmos.world.policy
    policy.horizon = 2
    policy.max_horizon = 3
    policy.adaptive = False
    service = make_service(settings, clock, bus)

    assert service._effective_horizon(BeliefState(uncertainty=1.0)) == 2


def _inference() -> WorldInference:
    return WorldInference(
        inference_id="inf_adaptive",
        generated_at=datetime.now(UTC),
        snapshot="x",
        hypotheses=[Hypothesis(statement="y", confidence=0.7, basis="z")],
        signals_used=["time"],
        confidence=0.7,
    )


def _presence(state: Literal["online", "away", "busy", "offline", "unknown"]) -> PresenceSignal:
    return PresenceSignal(online_state=state)


def test_选择器接受动态前瞻深度() -> None:
    selector = WorldActionSelector(horizon=2)
    shallow = selector.select(
        _inference(),
        BeliefState(readiness=0.7, uncertainty=0.8),
        _presence("online"),
        confidence=0.7,
        urgency=0.5,
        interruptibility=0.9,
        horizon=1,
    )
    deep = selector.select(
        _inference(),
        BeliefState(readiness=0.7, uncertainty=0.8),
        _presence("online"),
        confidence=0.7,
        urgency=0.5,
        interruptibility=0.9,
        horizon=3,
    )

    assert shallow.lookahead == pytest.approx(0.0)
    assert deep.lookahead > 0.0
