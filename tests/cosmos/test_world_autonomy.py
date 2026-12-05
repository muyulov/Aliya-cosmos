"""世界模型的自主闭环：可验证预测、surprise、选择性前瞻与好奇心触发。"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agent.cosmos.contracts import (
    ActionChoice,
    BeliefState,
    Hypothesis,
    OutcomeSignal,
    PresenceSignal,
    TaskSignals,
    TimeSignal,
    WorldInference,
    WorldInput,
    WorldPrediction,
)
from agent.cosmos.services.world_policy import WorldActionSelector
from agent.cosmos.services.world_trigger import WorldTriggerPolicy
from agent.cosmos.transport import BusService
from core.config import Settings
from core.service import ClockService
from tests.cosmos.test_world import FakePort, make_service


def _input(
    now: datetime,
    *,
    presence: PresenceSignal | None = None,
    outcomes: list[OutcomeSignal] | None = None,
    since_last_user: int | None = None,
) -> WorldInput:
    return WorldInput(
        generated_at=now,
        time=TimeSignal(
            now=now,
            timezone="UTC",
            period="night",
            since_last_user_message_seconds=since_last_user,
        ),
        presence=presence,
        tasks=TaskSignals(recent_outcomes=outcomes or []),
    )


def _with_prediction(*, generated_at: datetime) -> WorldInference:
    return WorldInference(
        inference_id="inf_prev",
        generated_at=generated_at,
        snapshot="上一轮判断",
        hypotheses=[Hypothesis(statement="你在线", confidence=0.7, basis="presence")],
        signals_used=["presence", "time"],
        confidence=0.7,
        prediction=WorldPrediction(
            horizon_minutes=30,
            online_prob=0.9,
            reply_prob=0.8,
            task_done_prob=0.9,
            link_stable_prob=0.9,
            note="你应该还在线",
        ),
    )


def test_预测误差按多项观测加权计算(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    now = clock.now()
    service = make_service(settings, clock, bus)
    service._inference = _with_prediction(generated_at=now)

    payload = _input(
        now,
        presence=PresenceSignal(online_state="offline", messages_last_15m=0),
        # 结果必须在预测之后才结束，才归因给这一轮预测
        outcomes=[OutcomeSignal(status="failed", finished_minutes_ago=0)],
        # 上一条用户消息在预测之前（10 分钟前），预测之后没有新消息
        since_last_user=600,
    )
    score, breakdown = service._prediction_surprise(payload)

    # link 误差最低，可靠度加权后其权重相对上升，整体略低于等权结果
    assert score == pytest.approx(0.738, abs=0.01)
    assert breakdown == {
        "online": 0.9,
        "reply": 0.8,
        "task": 0.9,
        "link": 0.1,
    }


def test_预测过期后不再归因(settings: Settings, clock: ClockService, bus: BusService) -> None:
    now = clock.now()
    service = make_service(settings, clock, bus)
    service._inference = _with_prediction(generated_at=now - timedelta(hours=3))

    score, breakdown = service._prediction_surprise(
        _input(now, presence=PresenceSignal(online_state="online"))
    )
    assert score is None
    assert breakdown == {}


def test_低置信度侵入行动被降级为观察(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    service = make_service(settings, clock, bus)
    choice = ActionChoice(action="notify", window="马上", target="galley", total_efe=0.8)

    gated = service._gate_choice(choice, confidence=0.2)
    assert gated.action == "observe"
    assert gated.gated is True
    assert gated.target is None

    # 置信度足够时不干预模型给出的行动
    assert service._gate_choice(choice, confidence=0.9).action == "notify"


def test_低确定性不触发好奇心(settings: Settings) -> None:
    policy = WorldTriggerPolicy(settings.agent.cosmos.world)
    assert policy.score("curiosity", {"uncertainty": 0.1}) is None
    high = policy.score("curiosity", {"uncertainty": 0.9})
    assert high is not None and high.salience > 0.7


async def test_高不确定性时主动补推演(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    port = FakePort(inference=_with_prediction(generated_at=clock.now()))
    service.set_port(port)
    await service.start()
    try:
        service._belief = BeliefState(uncertainty=0.9)
        await service._check_curiosity()
        assert len(port.payloads) == 1
    finally:
        await service.stop()


async def test_低不确定性不主动推演(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    port = FakePort(inference=_with_prediction(generated_at=clock.now()))
    service.set_port(port)
    await service.start()
    try:
        service._belief = BeliefState(uncertainty=0.1)
        await service._check_curiosity()
        assert port.payloads == []
    finally:
        await service.stop()


def test_行动选择仍然只返回一个结果() -> None:
    """门控发生在桥接层，选择器本身不被改写，便于单独测试。"""
    selector = WorldActionSelector()
    choice = selector.select(
        WorldInference(
            inference_id="inf",
            generated_at=datetime.now(UTC),
            snapshot="x",
            hypotheses=[Hypothesis(statement="y", confidence=0.7, basis="z")],
            signals_used=["time"],
            confidence=0.7,
        ),
        BeliefState(uncertainty=0.8),
        PresenceSignal(online_state="online"),
        confidence=0.7,
        urgency=0.5,
        interruptibility=0.9,
    )
    assert choice.action in {"observe", "check_in", "wait"}
    assert choice.gated is False
