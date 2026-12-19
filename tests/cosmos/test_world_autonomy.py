"""世界模型的自主闭环：可验证预测、surprise、选择性前瞻与好奇心触发。"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agent.cosmos.contracts import (
    ActionChoice,
    BeliefState,
    Hypothesis,
    LinkSignal,
    OutcomeSignal,
    PresenceSignal,
    TaskSignals,
    TimeSignal,
    WorldInference,
    WorldInput,
    WorldOutcomeReport,
    WorldPrediction,
)
from agent.cosmos.services.world import _fingerprint
from agent.cosmos.services.world_policy import WorldActionSelector
from agent.cosmos.services.world_trigger import WorldTriggerPolicy
from agent.cosmos.transport import BusService
from core.config import Settings
from core.service import ClockService
from tests.cosmos.test_world import FakePort, make_inference, make_service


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
    service._inference = _with_prediction(generated_at=now - timedelta(minutes=30))
    # 预测窗口内确实发出过对外行动，reply_prob 才有条件核对。
    service._recent_sent.append(
        WorldOutcomeReport(
            inference_id="inf_prev",
            action="check_in",
            sent_at=now - timedelta(minutes=20),
        )
    )

    payload = _input(
        now,
        presence=PresenceSignal(online_state="offline", messages_last_15m=0),
        # 结果必须在预测之后才结束，才归因给这一轮预测
        outcomes=[OutcomeSignal(status="failed", finished_minutes_ago=0)],
        # 最后一条用户消息在预测时刻，晚于开口之前，因此没有形成回应
        since_last_user=1800,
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


def test_未到预测时域不核对(settings: Settings, clock: ClockService, bus: BusService) -> None:
    now = clock.now()
    service = make_service(settings, clock, bus)
    service._inference = _with_prediction(generated_at=now)

    early = _input(now + timedelta(minutes=10), presence=PresenceSignal(online_state="online"))
    score, breakdown = service._prediction_surprise(early)
    assert score is None and breakdown == {}
    # 未到时的预测留在队列里，等时域到达后再核对
    assert len(service._pending_predictions) == 1

    due = _input(now + timedelta(minutes=30), presence=PresenceSignal(online_state="online"))
    score, breakdown = service._prediction_surprise(due)
    assert score is not None
    assert "online" in breakdown and "link" in breakdown


def test_高频推演不丢失待核对预测(settings: Settings, clock: ClockService, bus: BusService) -> None:
    now = clock.now()
    service = make_service(settings, clock, bus)
    first = _with_prediction(generated_at=now).model_copy(update={"inference_id": "inf_a"})
    second = _with_prediction(generated_at=now + timedelta(minutes=5)).model_copy(
        update={"inference_id": "inf_b"}
    )
    service._remember_prediction(first)
    service._remember_prediction(second)
    service._inference = second

    score, breakdown = service._prediction_surprise(
        _input(now + timedelta(minutes=30), presence=PresenceSignal(online_state="online"))
    )

    assert score is not None
    assert "online" in breakdown
    assert service._last_verified_predictions == ("inf_a",)
    assert [item.inference_id for item in service._pending_predictions] == ["inf_b"]


def test_到期预测按到期时间排序(settings: Settings, clock: ClockService, bus: BusService) -> None:
    now = clock.now()
    service = make_service(settings, clock, bus)
    base = now - timedelta(minutes=65)
    long_prediction = _with_prediction(generated_at=base).model_copy(
        update={
            "inference_id": "inf_long",
            "prediction": WorldPrediction(
                horizon_minutes=60,
                online_prob=0.9,
                link_stable_prob=0.9,
            ),
        }
    )
    short_prediction = _with_prediction(generated_at=base + timedelta(minutes=35)).model_copy(
        update={
            "inference_id": "inf_short",
            "prediction": WorldPrediction(
                horizon_minutes=15,
                online_prob=0.9,
                link_stable_prob=0.9,
            ),
        }
    )
    service._remember_prediction(long_prediction)
    service._remember_prediction(short_prediction)

    score, _ = service._prediction_surprise(
        _input(now, presence=PresenceSignal(online_state="online"))
    )

    assert score is not None
    assert service._last_verified_predictions == ("inf_short",)
    assert [item.inference_id for item in service._pending_predictions] == ["inf_long"]


def test_长时域预测保留窗口内的发送记录(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    now = clock.now()
    base = now - timedelta(minutes=480)
    service = make_service(settings, clock, bus)
    prediction = _with_prediction(generated_at=base).model_copy(
        update={
            "inference_id": "inf_long",
            "prediction": WorldPrediction(
                horizon_minutes=240,
                online_prob=0.9,
                reply_prob=0.8,
                link_stable_prob=0.9,
            ),
        }
    )
    service._remember_prediction(prediction)
    service._recent_sent.append(
        WorldOutcomeReport(
            inference_id="inf_long",
            action="check_in",
            sent_at=base + timedelta(minutes=5),
        )
    )

    _, breakdown = service._prediction_surprise(
        _input(
            now,
            presence=PresenceSignal(online_state="online"),
            since_last_user=int((now - (base + timedelta(minutes=10))).total_seconds()),
        )
    )

    assert "reply" in breakdown


async def test_有到期预测时缓存命中也要核对(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    port = FakePort(inference=make_inference())
    service.set_port(port)
    cached = _with_prediction(generated_at=clock.now() - timedelta(minutes=30)).model_copy(
        update={"inference_id": "inf_cached"}
    )
    service._inference = cached
    service._remember_prediction(cached)
    payload = service._with_trend(service._assemble())
    service._cache_put(_fingerprint(payload), cached)

    _ = await service.refresh(force=True, reuse=True)

    assert len(port.payloads) == 1


async def test_重启后恢复待核对预测与发送记录(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    inference = _with_prediction(generated_at=clock.now()).model_copy(
        update={"inference_id": "inf_restore"}
    )
    service.set_port(FakePort(inference=inference))
    _ = await service.refresh(force=True)
    report = WorldOutcomeReport(
        inference_id="inf_restore",
        action="check_in",
        sent_at=clock.now(),
    )
    await service.record_outcome(report)

    restarted = make_service(settings, clock, bus)
    await restarted.start()
    try:
        assert [item.inference_id for item in restarted._pending_predictions] == ["inf_restore"]
        assert [item.inference_id for item in restarted._recent_sent] == ["inf_restore"]
    finally:
        await restarted.stop()


def test_没有开口记录不核对回话(settings: Settings, clock: ClockService, bus: BusService) -> None:
    now = clock.now()
    service = make_service(settings, clock, bus)
    service._inference = _with_prediction(generated_at=now - timedelta(minutes=30))

    score, breakdown = service._prediction_surprise(
        _input(
            now,
            presence=PresenceSignal(online_state="online"),
            since_last_user=60,
        )
    )

    assert score is not None
    assert "reply" not in breakdown
    assert "online" in breakdown


def test_窗口外的开口不算回应(settings: Settings, clock: ClockService, bus: BusService) -> None:
    now = clock.now()
    service = make_service(settings, clock, bus)
    service._inference = _with_prediction(generated_at=now - timedelta(minutes=30))
    service._recent_sent.append(
        WorldOutcomeReport(
            inference_id="inf_prev",
            action="notify",
            # 预测时域结束之后才开口，不属于这条预测的条件
            sent_at=now + timedelta(minutes=1),
        )
    )

    _, breakdown = service._prediction_surprise(
        _input(now, presence=PresenceSignal(online_state="online"), since_last_user=60)
    )

    assert "reply" not in breakdown


def test_在线与链路按二值观测(settings: Settings, clock: ClockService, bus: BusService) -> None:
    now = clock.now()
    service = make_service(settings, clock, bus)
    service._inference = _with_prediction(generated_at=now - timedelta(minutes=30))

    payload = _input(
        now,
        presence=PresenceSignal(online_state="away"),
    ).model_copy(update={"link": LinkSignal(state="unstable")})
    _, breakdown = service._prediction_surprise(payload)

    # away 不再按 0.5 软标签算，unstable 也不再按 0.5 算
    assert breakdown["online"] == pytest.approx(0.9)
    assert breakdown["link"] == pytest.approx(0.9)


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


def test_不确定性不再由假设置信度反推(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    service = make_service(settings, clock, bus)
    payload = _input(clock.now(), presence=PresenceSignal(online_state="online")).model_copy(
        update={"belief": BeliefState()}
    )
    low = make_inference().model_copy(
        update={"hypotheses": [Hypothesis(statement="可能在线", confidence=0.1, basis="状态")]}
    )
    high = make_inference().model_copy(
        update={"hypotheses": [Hypothesis(statement="可能在线", confidence=0.9, basis="状态")]}
    )

    first, _, _ = service._update_belief(low, payload, 0.6, 0.5, 1.0)
    second, _, _ = service._update_belief(high, payload, 0.6, 0.5, 1.0)

    assert first is not None and second is not None
    assert first.uncertainty == second.uncertainty


def test_证据缺失与预测不可靠抬高不确定性(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    service = make_service(settings, clock, bus)
    now = clock.now()
    rich_payload = _input(now, presence=PresenceSignal(online_state="online")).model_copy(
        update={"belief": BeliefState()}
    )
    sparse_payload = _input(now, presence=None).model_copy(update={"belief": BeliefState()})
    inference = make_inference()

    rich, _, _ = service._update_belief(inference, rich_payload, 0.6, 0.8, 1.0)
    sparse, _, _ = service._update_belief(inference, sparse_payload, 0.6, 0.3, 1.0)
    assert rich is not None and sparse is not None
    assert sparse.uncertainty > rich.uncertainty

    service._predictor.update({"online": 1.0, "reply": 1.0, "task": 1.0, "link": 1.0})
    unreliable, _, _ = service._update_belief(inference, rich_payload, 0.6, 0.8, 1.0)
    assert unreliable is not None
    assert unreliable.uncertainty > rich.uncertainty


def test_世界不一致直接抬高不确定性(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    service = make_service(settings, clock, bus)
    payload = _input(clock.now(), presence=PresenceSignal(online_state="online")).model_copy(
        update={"belief": BeliefState()}
    )
    inference = make_inference()

    consistent, _, _ = service._update_belief(inference, payload, 0.6, 0.5, 1.0)
    inconsistent, delta, _ = service._update_belief(inference, payload, 0.6, 0.5, 0.5)

    assert consistent is not None and inconsistent is not None
    assert inconsistent.uncertainty > consistent.uncertainty
    assert inconsistent.uncertainty - consistent.uncertainty == pytest.approx(0.15)
    # 变化量包含一致性带来的抬高，不再只看混合后的观测
    assert delta["uncertainty"] == pytest.approx(inconsistent.uncertainty - 0.5)


def test_趋势按状态变化累积(settings: Settings, clock: ClockService, bus: BusService) -> None:
    service = make_service(settings, clock, bus)
    now = clock.now()
    first = _input(now, presence=PresenceSignal(online_state="online", silence_minutes=1))
    second = _input(
        now + timedelta(minutes=1),
        presence=PresenceSignal(online_state="offline", silence_minutes=2),
    )

    payload1 = service._with_trend(first)
    payload2 = service._with_trend(second)
    assert len(payload1.trend) == 1
    assert len(payload2.trend) == 2
    assert payload2.trend[-1].online_state == "offline"

    # 同一状态再次观测：只更新时间戳，不新增点
    third = _input(
        now + timedelta(minutes=2),
        presence=PresenceSignal(online_state="offline", silence_minutes=2),
    )
    payload3 = service._with_trend(third)
    assert len(payload3.trend) == 2
    assert payload3.trend[-1].at == third.generated_at

    # 只保留最近 TREND_POINTS 条
    for index in range(10):
        payload3 = service._with_trend(
            _input(
                now + timedelta(minutes=3 + index),
                presence=PresenceSignal(
                    online_state="online" if index % 2 == 0 else "away",
                    silence_minutes=index,
                ),
            )
        )
    assert len(payload3.trend) == 8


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
