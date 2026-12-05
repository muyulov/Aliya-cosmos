"""行动结果回写、回应判定与离线归因。"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.cosmos.contracts import TaskSignals, TimeSignal, WorldInput, WorldOutcomeReport
from agent.cosmos.services.control_server import _METHODS
from agent.cosmos.services.world_policy import ACTION_UTILITY, load_action_utilities
from agent.cosmos.transport import BusService
from agent.cosmos.world.outcomes import (
    OutcomeRecord,
    derive_action_utility,
    read_outcomes,
    summarize_outcomes,
)
from core.config import Settings
from core.service import ClockService
from tests.cosmos.test_world import make_service


def _input(now: datetime, *, since_last_user: int | None) -> WorldInput:
    return WorldInput(
        generated_at=now,
        time=TimeSignal(
            now=now,
            timezone="UTC",
            period="night",
            since_last_user_message_seconds=since_last_user,
        ),
        tasks=TaskSignals(),
    )


def _judged(action: str, replied: bool, *, latency: float = 10.0) -> OutcomeRecord:
    return OutcomeRecord(
        kind="judged",
        inference_id="inf_1",
        action=action,
        origin="proactive",
        at=datetime.now(UTC),
        replied=replied,
        latency_seconds=latency,
    )


def test_归因只统计已判定记录() -> None:
    records = [
        OutcomeRecord(
            kind="sent",
            inference_id="inf_0",
            action="notify",
            origin="proactive",
            at=datetime.now(UTC),
        ),
        _judged("notify", True),
        _judged("notify", False),
        _judged("check_in", True),
    ]
    summary = summarize_outcomes(records)

    assert set(summary) == {"notify", "check_in"}
    assert summary["notify"].samples == 2
    assert summary["notify"].replied == 1
    assert summary["notify"].reply_rate == 0.5


def test_样本不足保持手写先验() -> None:
    summary = summarize_outcomes([_judged("notify", False)])
    utilities = derive_action_utility(summary)

    assert utilities["notify"] == ACTION_UTILITY["notify"]


def test_足够样本回填权重() -> None:
    summary = summarize_outcomes([_judged("notify", True) for _ in range(9)])
    utilities = derive_action_utility(summary)

    # 9 次全回应，平滑后高于 0.7 的手写先验，但不会被推到 1.0
    assert utilities["notify"] > ACTION_UTILITY["notify"]
    assert utilities["notify"] < 1.0


def test_结果文件损坏时跳过坏行(tmp_path: Path) -> None:
    path = tmp_path / "outcomes.jsonl"
    good = json.dumps(
        {
            "kind": "judged",
            "inference_id": "inf_1",
            "action": "notify",
            "origin": "proactive",
            "at": datetime.now(UTC).isoformat(),
            "replied": True,
            "latency_seconds": 12,
        }
    )
    _ = path.write_text("not json\n" + good + "\n", encoding="utf-8")

    records = read_outcomes(path)
    assert len(records) == 1
    assert records[0].replied is True


def test_轮转后的旧结果仍参与归因(tmp_path: Path) -> None:
    path = tmp_path / "outcomes.jsonl"
    rotated = tmp_path / "outcomes.jsonl.1"
    now = datetime.now(UTC)
    older = {
        "kind": "judged",
        "inference_id": "inf_old",
        "action": "notify",
        "origin": "proactive",
        "at": (now - timedelta(minutes=10)).isoformat(),
        "replied": True,
        "latency_seconds": 20,
    }
    latest = {
        "kind": "judged",
        "inference_id": "inf_new",
        "action": "notify",
        "origin": "proactive",
        "at": now.isoformat(),
        "replied": False,
        "latency_seconds": 30,
    }
    _ = rotated.write_text(json.dumps(older), encoding="utf-8")
    _ = path.write_text(json.dumps(latest), encoding="utf-8")

    records = read_outcomes(path)

    assert {record.inference_id for record in records} == {"inf_old", "inf_new"}


def test_行动权重加载与回退(tmp_path: Path) -> None:
    path = tmp_path / "weights.json"
    _ = path.write_text(
        json.dumps({"utilities": {"notify": 0.2, "unknown": 0.9}}),
        encoding="utf-8",
    )
    utilities = load_action_utilities(path)
    assert utilities["notify"] == 0.2
    assert "unknown" not in utilities

    broken = tmp_path / "broken.json"
    _ = broken.write_text("not json", encoding="utf-8")
    assert load_action_utilities(broken) == ACTION_UTILITY


async def test_记录执行并判定回应(settings: Settings, clock: ClockService, bus: BusService) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    now = clock.now()

    await service.record_outcome(
        WorldOutcomeReport(
            inference_id="inf_1",
            action="check_in",
            origin="proactive",
            sent_at=now,
        )
    )
    judged, settled = service._judge_outcomes(
        _input(now + timedelta(seconds=60), since_last_user=30)
    )

    assert judged[0]["replied"] is True
    assert judged[0]["latency_seconds"] == 30.0
    assert len(settled) == 1


async def test_窗口外回应不算及时(settings: Settings, clock: ClockService, bus: BusService) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    now = clock.now()

    await service.record_outcome(
        WorldOutcomeReport(
            inference_id="inf_2",
            action="notify",
            origin="proactive",
            sent_at=now - timedelta(hours=2),
        )
    )
    judged, _ = service._judge_outcomes(_input(now, since_last_user=1800))

    assert judged[0]["replied"] is False
    assert judged[0]["latency_seconds"] == 1800.0


async def test_重复上报同一条行动只记一次(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    report = WorldOutcomeReport(
        inference_id="inf_3",
        action="observe",
        origin="activity",
        sent_at=clock.now(),
    )

    await service.record_outcome(report)
    await service.record_outcome(report)

    assert len(service._pending_outcomes) == 1


async def test_写盘失败时保留待判定队列(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    now = clock.now()
    await service.record_outcome(
        WorldOutcomeReport(
            inference_id="inf_flush_fail",
            action="notify",
            origin="proactive",
            sent_at=now,
        )
    )

    def fail(_records: list[dict[str, object]]) -> None:
        raise OSError("写盘失败")

    service._append_outcomes = fail  # pyright: ignore[reportAttributeAccessIssue]
    await service._judge_and_flush(_input(now + timedelta(seconds=60), since_last_user=30))

    assert len(service._pending_outcomes) == 1


async def test_写盘成功后才移出待判定队列(
    settings: Settings, clock: ClockService, bus: BusService
) -> None:
    settings.agent.cosmos.world.enabled = True
    service = make_service(settings, clock, bus)
    now = clock.now()
    await service.record_outcome(
        WorldOutcomeReport(
            inference_id="inf_flush_ok",
            action="check_in",
            origin="proactive",
            sent_at=now,
        )
    )

    await service._judge_and_flush(_input(now + timedelta(seconds=60), since_last_user=30))

    assert len(service._pending_outcomes) == 0
    assert service._outcome_path.exists()


def test_控制面白名单包含行动回写() -> None:
    assert "report_world_outcome" in _METHODS
