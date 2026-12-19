"""代码审查回归：时间基准、采集缺失与学习标签。"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from agent.cosmos.contracts import (
    BeliefState,
    OutcomeSignal,
    PresenceSignal,
    SelfState,
    WorldOutcomeReport,
)
from agent.cosmos.transport import BusService
from agent.cosmos.world.calibration import calibrate
from agent.cosmos.world.ledger import WorldStateLedger
from agent.cosmos.world.outcomes import (
    derive_action_utility,
    summarize_outcomes,
    write_action_weights,
)
from core.config import Settings
from core.service import ClockService
from tests.cosmos.test_world import FakePort, make_service
from tests.cosmos.test_world_autonomy import _input, _with_prediction
from tests.cosmos.test_world_consistency import _payload
from tests.cosmos.test_world_outcomes import _judged


def test_位置采集缺失不算世界不一致() -> None:
    ledger = WorldStateLedger()
    _ = ledger.observe(_payload(state=_state("engine")))
    delta = ledger.observe(_payload(state=_state(None)))

    assert "aliya.place" not in delta.unexplained
    assert delta.consistency == 1.0


def test_预测前结束的任务不归因(settings: Settings, clock: ClockService, bus: BusService) -> None:
    service = make_service(settings, clock, bus)
    now = clock.now()
    service._inference = _with_prediction(generated_at=now - timedelta(minutes=30))

    payload = _input(
        now,
        outcomes=[OutcomeSignal(status="failed", finished_minutes_ago=50)],
        since_last_user=600,
    )
    _, breakdown = service._prediction_surprise(payload)

    assert "task" not in breakdown


def test_预测前的消息不算回应(settings: Settings, clock: ClockService, bus: BusService) -> None:
    service = make_service(settings, clock, bus)
    now = clock.now()
    service._inference = _with_prediction(generated_at=now - timedelta(minutes=30))
    service._recent_sent.append(
        WorldOutcomeReport(
            inference_id="inf_prev",
            action="check_in",
            sent_at=now - timedelta(minutes=20),
        )
    )

    payload = _input(
        now,
        presence=PresenceSignal(online_state="online", messages_last_15m=3),
        # 最后一条用户消息在预测时刻，早于这次开口
        since_last_user=1800,
    )
    _, breakdown = service._prediction_surprise(payload)

    # reply_prob=0.8，开口后没有新消息 → 观测 0，误差 0.8
    assert breakdown["reply"] == pytest.approx(0.8)


def test_预测后的消息算回应(settings: Settings, clock: ClockService, bus: BusService) -> None:
    service = make_service(settings, clock, bus)
    now = clock.now()
    service._inference = _with_prediction(generated_at=now - timedelta(minutes=30))
    service._recent_sent.append(
        WorldOutcomeReport(
            inference_id="inf_prev",
            action="check_in",
            sent_at=now - timedelta(minutes=20),
        )
    )

    payload = _input(
        now,
        presence=PresenceSignal(online_state="online", messages_last_15m=1),
        # 最后一条用户消息在开口之后 10 分钟
        since_last_user=600,
    )
    _, breakdown = service._prediction_surprise(payload)

    assert breakdown["reply"] == pytest.approx(0.2)


async def test_信号不可用时不造假标签(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    now = clock.now()
    await service.record_outcome(
        WorldOutcomeReport(
            inference_id="inf_lost",
            action="check_in",
            origin="proactive",
            sent_at=now - timedelta(hours=3),
        )
    )

    judged, settled = service._judge_outcomes(_input(now, since_last_user=None))

    assert judged[0]["replied"] is None
    assert judged[0]["reason"] == "signal_unavailable"
    assert len(settled) == 1


def test_权重文件只写样本足够的行动(tmp_path: Path) -> None:
    summary = summarize_outcomes([_judged("notify", True) for _ in range(4)])
    utilities = derive_action_utility(summary)
    path = tmp_path / "weights.json"

    write_action_weights(path, summary, utilities, min_samples=3)
    data = cast("dict[str, object]", json.loads(path.read_text(encoding="utf-8")))
    stored = cast("dict[str, object]", data["utilities"])

    assert set(stored) == {"notify"}


def test_只有链路维度的轨迹不参与校准(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    now = datetime.now(UTC)
    lines = [
        {
            "at": (now - timedelta(minutes=10)).isoformat(),
            "inference_id": "a",
            "prediction_error": 0.1,
            "prediction_breakdown": {"link": 0.1},
        },
        {
            "at": now.isoformat(),
            "inference_id": "b",
            "prediction_error": 0.1,
            "prediction_breakdown": {"link": 0.1},
        },
    ]
    _ = path.write_text(
        "\n".join(json.dumps(line, ensure_ascii=False) for line in lines),
        encoding="utf-8",
    )

    report = calibrate(path, min_samples=1, now=now)

    assert report.labeled == 0
    assert report.label_source == "none"


async def test_重启后恢复待判定行动(
    settings: Settings, clock: ClockService, bus: BusService, tmp_path: Path
) -> None:
    path = tmp_path / "outcome.jsonl"
    settings.agent.cosmos.world.enabled = True
    settings.agent.cosmos.world.outcome.path = str(path)
    now = clock.now()
    records = [
        {
            "schema_version": 1,
            "kind": "sent",
            "inference_id": "inf_a",
            "action": "check_in",
            "origin": "proactive",
            "at": (now - timedelta(minutes=10)).isoformat(),
        },
        {
            "schema_version": 1,
            "kind": "sent",
            "inference_id": "inf_b",
            "action": "notify",
            "origin": "proactive",
            "at": (now - timedelta(minutes=20)).isoformat(),
        },
        {
            "schema_version": 1,
            "kind": "judged",
            "inference_id": "inf_b",
            "action": "notify",
            "origin": "proactive",
            "replied": True,
            "at": (now - timedelta(minutes=5)).isoformat(),
        },
    ]
    _ = path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in records),
        encoding="utf-8",
    )

    service = make_service(settings, clock, bus)
    service._restore_pending_outcomes()

    assert [item.inference_id for item in service._pending_outcomes] == ["inf_a"]


async def test_预测核对状态损坏不阻断启动(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    path = Path(settings.agent.cosmos.contract.state_dir) / "world_predictions.json"
    _ = path.write_text("not json", encoding="utf-8")
    service = make_service(settings, clock, bus)

    await service.start()
    try:
        assert list(service._pending_predictions) == []
        assert list(service._recent_sent) == []
    finally:
        await service.stop()


async def test_重启后从轮转文件恢复待判定行动(
    settings: Settings, clock: ClockService, bus: BusService, tmp_path: Path
) -> None:
    path = tmp_path / "outcome.jsonl"
    rotated = tmp_path / "outcome.jsonl.1"
    settings.agent.cosmos.world.enabled = True
    settings.agent.cosmos.world.outcome.path = str(path)
    now = clock.now()
    _ = rotated.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "sent",
                "inference_id": "inf_rotated",
                "action": "check_in",
                "origin": "proactive",
                "at": (now - timedelta(minutes=5)).isoformat(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = make_service(settings, clock, bus)
    service._restore_pending_outcomes()

    assert [item.inference_id for item in service._pending_outcomes] == ["inf_rotated"]


def test_校准报告不把阈值降到下限以下(
    settings: Settings, clock: ClockService, bus: BusService, tmp_path: Path
) -> None:
    path = tmp_path / "calibration.json"
    _ = path.write_text(
        json.dumps(
            {
                "temperature": 1.5,
                "min_salience": 0.01,
                "labeled": 20,
                "label_source": "verified_prediction",
            }
        ),
        encoding="utf-8",
    )
    settings.agent.cosmos.world.calibration.report_path = str(path)
    service = make_service(settings, clock, bus)

    service._apply_calibration_report()

    assert settings.agent.cosmos.world.triggers.min_salience == 0.35


def test_校准报告样本不足不回填(
    settings: Settings, clock: ClockService, bus: BusService, tmp_path: Path
) -> None:
    path = tmp_path / "calibration.json"
    _ = path.write_text(
        json.dumps(
            {
                "temperature": 1.8,
                "min_salience": 0.5,
                "labeled": 5,
                "label_source": "verified_prediction",
            }
        ),
        encoding="utf-8",
    )
    settings.agent.cosmos.world.calibration.report_path = str(path)
    service = make_service(settings, clock, bus)

    service._apply_calibration_report()

    assert settings.agent.cosmos.world.calibration.temperature == 1.5
    assert settings.agent.cosmos.world.triggers.min_salience == 0.35


def test_非可信来源的校准报告不回填(
    settings: Settings, clock: ClockService, bus: BusService, tmp_path: Path
) -> None:
    path = tmp_path / "calibration.json"
    _ = path.write_text(
        json.dumps(
            {
                "temperature": 1.8,
                "min_salience": 0.5,
                "labeled": 20,
                "label_source": "self_error",
            }
        ),
        encoding="utf-8",
    )
    settings.agent.cosmos.world.calibration.report_path = str(path)
    service = make_service(settings, clock, bus)

    service._apply_calibration_report()

    assert settings.agent.cosmos.world.calibration.temperature == 1.5
    assert settings.agent.cosmos.world.triggers.min_salience == 0.35


def test_旧轨迹相邻回退来源不回填(
    settings: Settings, clock: ClockService, bus: BusService, tmp_path: Path
) -> None:
    path = tmp_path / "calibration.json"
    _ = path.write_text(
        json.dumps(
            {
                "temperature": 1.8,
                "min_salience": 0.5,
                "labeled": 20,
                "label_source": "adjacent_fallback",
            }
        ),
        encoding="utf-8",
    )
    settings.agent.cosmos.world.calibration.report_path = str(path)
    service = make_service(settings, clock, bus)

    service._apply_calibration_report()

    assert settings.agent.cosmos.world.calibration.temperature == 1.5
    assert settings.agent.cosmos.world.triggers.min_salience == 0.35


def test_结果文件超限轮转(
    settings: Settings, clock: ClockService, bus: BusService, tmp_path: Path
) -> None:
    path = tmp_path / "outcome.jsonl"
    settings.agent.cosmos.world.outcome.path = str(path)
    settings.agent.cosmos.world.outcome.max_bytes = 1
    service = make_service(settings, clock, bus)

    service._append_outcomes([{"kind": "sent"}])
    service._append_outcomes([{"kind": "sent"}])

    assert (tmp_path / "outcome.jsonl.1").exists()


async def test_端口失败也推进状态账本(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    service.set_port(FakePort(error=RuntimeError("boom")))
    _ = service._ledger.observe(_payload(tasks=("修复登录",)))

    _ = await service.refresh(force=True)

    assert not any(key.startswith("task:") for key in service._ledger._entities)


async def test_待判定行动超限保留最新(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    settings.agent.cosmos.world.outcome.max_pending = 2
    service = make_service(settings, clock, bus)

    for index in range(3):
        await service.record_outcome(
            WorldOutcomeReport(
                inference_id=f"inf_{index}",
                action="notify",
                origin="proactive",
                sent_at=clock.now(),
            )
        )

    assert [item.inference_id for item in service._pending_outcomes] == [
        "inf_1",
        "inf_2",
    ]


async def test_好奇心被去重吞掉不扣配额(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    service._active = True
    service._belief = BeliefState(uncertainty=0.9)
    loop = asyncio.get_running_loop()
    service._recent_triggers["curiosity:curiosity"] = loop.time()

    await service._check_curiosity()

    assert len(service._curiosity_calls) == 0


def _state(location: str | None) -> SelfState:
    return SelfState(location=location, since_minutes=60)
