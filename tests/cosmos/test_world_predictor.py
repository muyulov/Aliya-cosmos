"""在线预测可靠度与证据规则。"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from agent.cosmos.contracts import PresenceSignal, TaskSignals, TimeSignal, WorldInput
from agent.cosmos.transport import BusService
from agent.cosmos.world.predictor import PredictionReliability
from agent.cosmos.world.reasoning import LLMWorldReasoningPort
from agent.cosmos.world.rules import (
    EvidenceRule,
    derive_rules,
    load_rules,
    rules_prompt,
    write_rules,
)
from agent.cosmos.world.trace import TraceRecord
from core.config import Settings
from core.llm.service import LLMService
from core.service import ClockService
from tests.cosmos.test_world import FakePort, make_service
from tests.cosmos.test_world_autonomy import _with_prediction
from tests.cosmos.test_world_reasoning import FakeLLM, _draft, _input


def _trace(breakdown: dict[str, float], *, confidence: dict[str, float]) -> TraceRecord:
    return TraceRecord(
        at=datetime.now(UTC),
        inference_id="inf_trace",
        confidence=0.6,
        raw={
            "prediction_breakdown": breakdown,
            "confidence_breakdown": confidence,
        },
    )


def test_冷启动不屏蔽维度() -> None:
    predictor = PredictionReliability()
    assert predictor.usable("online") is True
    assert predictor.count.get("online", 0) == 0


def test_高误差维度被屏蔽() -> None:
    predictor = PredictionReliability(min_samples=3, min_reliability=0.55)
    for _ in range(10):
        predictor.update({"online": 1.0})

    assert predictor.reliability("online") < 0.55
    assert predictor.usable("online") is False


def test_可靠度可持久化并容忍坏文件(tmp_path: Path) -> None:
    predictor = PredictionReliability()
    predictor.update({"link": 0.1})
    path = tmp_path / "predictor.json"
    predictor.save(path)

    loaded = PredictionReliability.from_path(path)
    assert loaded.error == predictor.error
    assert loaded.count == predictor.count

    broken = tmp_path / "broken.json"
    _ = broken.write_text("not json", encoding="utf-8")
    assert PredictionReliability.from_path(broken).error == {}


def test_条件误差显著偏高时生成规则() -> None:
    weak = [
        _trace(
            {"online": 0.8},
            confidence={"presence": 0.25, "tasks": 0.4, "history": 0.0},
        )
        for _ in range(6)
    ]
    normal = [
        _trace(
            {"online": 0.1},
            confidence={"presence": 0.9, "tasks": 0.8, "history": 0.5},
        )
        for _ in range(6)
    ]
    rules = derive_rules(weak + normal)

    assert any(rule.condition == "presence_weak" and rule.target == "online" for rule in rules)
    assert all(rule.support > rule.refute for rule in rules)


def test_反例多于支持的规则不注入(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    write_rules(
        path,
        [
            EvidenceRule("presence_weak", "online", 1, 5, 0.4, 0.3, "不可信规则"),
            EvidenceRule("presence_weak", "reply", 6, 1, 0.7, 0.3, "可信规则"),
        ],
    )
    rules = load_rules(path)

    assert [rule.text for rule in rules] == ["可信规则"]
    assert "可信规则" in rules_prompt(rules)
    assert rules_prompt([]) == ""


async def test_推理结果带预测可靠度(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    service.set_port(FakePort(inference=_with_prediction(generated_at=clock.now())))
    try:
        first = await service.refresh(force=True)
        assert first is not None
        # 到达预测时域后才核对；link 是唯一有观测的维度
        future = clock.now() + timedelta(minutes=31)
        payload = service._assemble().model_copy(update={"generated_at": future})
        score, breakdown = service._prediction_surprise(payload)
        assert score is not None
        assert "link" in breakdown
        assert "link" in service._predictor.snapshot()
    finally:
        await service.stop()


async def test_不可信维度退出_surprise(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    now = clock.now()
    service._inference = _with_prediction(generated_at=now - timedelta(minutes=31))
    for _ in range(10):
        service._predictor.update({"online": 1.0})

    payload = WorldInput(
        generated_at=now,
        time=TimeSignal(now=now, timezone="UTC", period="night"),
        presence=PresenceSignal(online_state="offline"),
        tasks=TaskSignals(),
    )
    score, breakdown = service._prediction_surprise(payload)

    assert "online" not in breakdown
    assert "link" in breakdown
    assert score is not None


async def test_规则进入提示词(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    write_rules(
        path,
        [
            EvidenceRule(
                "presence_weak",
                "online",
                6,
                1,
                0.8,
                0.4,
                "对方在线状态看不清时，对「对方是否在线」的判断经常落空",
            )
        ],
    )
    settings = Settings().agent.cosmos.world
    settings.calibration.rules_path = str(path)
    llm = FakeLLM(_draft())
    port = LLMWorldReasoningPort(cast(LLMService, cast(object, llm)), settings)

    _ = await port.infer(_input(PresenceSignal(online_state="online")))

    prompt = cast(str, llm.messages[0][0]["content"])
    assert "过往教训" in prompt
    assert "经常落空" in prompt


def test_坏置信度值不误判条件() -> None:
    record = TraceRecord(
        at=datetime.now(UTC),
        inference_id="inf_bad",
        raw={
            "prediction_breakdown": {"online": 0.8},
            "confidence_breakdown": {"presence": "bad", "tasks": None, "history": "0.0"},
        },
    )

    assert derive_rules([record] * 6) == []


def test_规则按净支持取最强的前几条(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    write_rules(
        path,
        [
            EvidenceRule("a", "online", 3, 1, 0.3, 0.2, "弱规则"),
            EvidenceRule("b", "reply", 9, 1, 0.8, 0.2, "强规则"),
        ],
    )

    rules = load_rules(path, limit=1)

    assert [rule.text for rule in rules] == ["强规则"]


def test_超长规则不注入(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    write_rules(
        path,
        [EvidenceRule("presence_weak", "online", 6, 1, 0.8, 0.4, "长" * 200)],
    )

    assert load_rules(path) == []


def test_规则文件损坏时不注入(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    _ = path.write_text(json.dumps({"rules": "not-a-list"}), encoding="utf-8")
    assert load_rules(path) == []
