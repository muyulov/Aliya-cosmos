"""Runtime 生活层接线测试：当下文案、开关与上下文上报。"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from openai.types.chat import ChatCompletionMessageParam

from agent.aliya.life.models import Activity, ActivityState
from agent.aliya.life.reflection import ReflectionResult
from agent.aliya.ports import ControlPort
from agent.aliya.runtime import AliyaRuntime, _moment_text
from core.llm import LLMService

NOW = datetime(2026, 11, 28, 14, 0, tzinfo=UTC)


def test_当下文案优先读真实活动() -> None:
    state = ActivityState(updated_at=NOW)
    state.current = Activity(
        id="act_1", title="把二舱压力阀拧到底", place="engine", kind="repair", started_at=NOW
    )
    assert (
        _moment_text(NOW, state, lambda _: "动力室")
        == "你正在把二舱压力阀拧到底（在动力室，约 30 分钟）"
    )
    assert "这个点" in _moment_text(NOW)


def test_生活开关关闭时不创建活动队列() -> None:
    from core.config import AgentAliyaSettings

    config = AgentAliyaSettings()
    config.life.enabled = False
    control = cast("ControlPort", cast("object", None))
    llm = cast("LLMService", cast("object", None))
    runtime = AliyaRuntime(control=control, llm=llm, config=config)
    assert runtime._life_queue is None


async def test_用户消息只标记打断不取消活动(tmp_path: Path) -> None:
    from agent.aliya.life.store import ActivityStore

    store = ActivityStore(tmp_path)
    state = ActivityState(updated_at=NOW)
    state.current = Activity(
        id="act_1", title="修阀门", place="engine", kind="repair", started_at=NOW
    )
    await store.save(state)
    state.current.interrupted_at = NOW
    await store.save(state)
    loaded = await store.load()
    assert loaded.current is not None
    assert loaded.current.interrupted_at == NOW


def test_alya_context_带地点与活动() -> None:
    from agent.cosmos.contracts import AliyaContext

    ctx = AliyaContext(
        location="engine", activity="把二舱压力阀拧到底", comms="none", free_minutes=12
    )
    assert ctx.model_dump()["comms"] == "none"


def test_用户回合上下文含刚才在做什么() -> None:
    from agent.aliya.turn.context import TurnContext

    turn = TurnContext(user_text="在吗", now=NOW)
    turn.memory = "你刚才在动力室，被叫了一下；正在把二舱压力阀拧到底。"
    assert "动力室" in turn.context_text()


def test_生活tick可缩短检查周期() -> None:
    from core.config import AgentAliyaSettings

    config = AgentAliyaSettings()
    config.initiative.tick_seconds = 60
    config.life.tick_seconds = 10
    control = cast("ControlPort", cast("object", None))
    llm = cast("LLMService", cast("object", None))
    runtime = AliyaRuntime(control=control, llm=llm, config=config)
    assert runtime._tick_interval() == 10

    config.life.enabled = False
    assert runtime._tick_interval() == 60


async def test_反思失败后记录日期不再重试(tmp_path: Path) -> None:
    from agent.aliya.life.store import ActivityStore
    from core.config import AgentAliyaSettings

    class FailingLLM:
        calls: int = 0

        async def chat_structured(
            self,
            _messages: Sequence[ChatCompletionMessageParam],
            _schema: type[ReflectionResult],
            *,
            max_tokens: int | None = None,
        ) -> ReflectionResult:
            _ = max_tokens
            self.calls += 1
            raise RuntimeError("timeout")

    config = AgentAliyaSettings()
    config.memory.dir = str(tmp_path)
    llm = FailingLLM()
    runtime = AliyaRuntime(
        control=cast("ControlPort", cast("object", None)),
        llm=cast("LLMService", cast("object", llm)),
        config=config,
    )
    store = ActivityStore(tmp_path)
    runtime._life_store = store
    state = ActivityState(updated_at=NOW)
    state.current = Activity(
        id="act_1", title="修阀门", place="engine", kind="repair", started_at=NOW
    )
    await store.append(state, ended_at=NOW, notes="卡住了")
    runtime._life_state = await store.load()

    await runtime._reflect_if_needed(NOW)
    assert (await store.load()).last_reflection_date == "2026-11-28"
    assert llm.calls == 1

    await runtime._reflect_if_needed(NOW)
    assert llm.calls == 1


def test_航次一句话交代曲率航行与目的地() -> None:
    from agent.aliya.runtime import _voyage_line
    from agent.cosmos.contracts.ship import ShipVoyage

    line = _voyage_line(
        ShipVoyage(status="curvature", destination="深空观测点", eta_hours=36, gravity=1.0)
    )
    assert "曲率航行" in line and "通信中断" in line
    assert "深空观测点" in line and "36 小时后到达" in line


async def test_控制飞船会更新航次并上报给_cosmos(tmp_path: Path) -> None:
    from agent.aliya.life.ship import ShipAdapter
    from agent.aliya.life.voyage import VoyageStore
    from agent.cosmos.contracts import AliyaContext
    from agent.cosmos.contracts.ship import load_ship
    from core.config import AgentAliyaSettings

    class FakeControl:
        def __init__(self) -> None:
            self.contexts: list[AliyaContext] = []

        async def set_aliya_context(self, ctx: AliyaContext) -> None:
            self.contexts.append(ctx)

    config = AgentAliyaSettings()
    config.memory.dir = str(tmp_path)
    control = FakeControl()
    runtime = AliyaRuntime(
        control=cast("ControlPort", control),
        llm=cast("LLMService", cast("object", None)),
        config=config,
    )
    runtime._life_adapter = ShipAdapter(load_ship())
    runtime._voyage_store = VoyageStore(tmp_path)

    result = await runtime.control_ship("set_course", destination="ESTANU", eta_hours=12)
    assert "ESTANU" in result
    assert runtime._life_adapter.voyage.destination == "ESTANU"
    reported = control.contexts[-1]
    assert reported.voyage is not None
    assert reported.voyage.destination == "ESTANU"

    result = await runtime.control_ship("engage_curvature")
    assert "曲率航行" in result
    assert runtime._life_adapter.voyage.status == "curvature"
    assert runtime._life_adapter.comms_now("bridge") == "none"
    assert control.contexts[-1].voyage is not None
    assert control.contexts[-1].voyage.status == "curvature"

    failed = await runtime.control_ship("set_course", destination="别处")
    assert failed.startswith("控制失败")
    assert runtime._life_adapter.voyage.status == "curvature"


def test_当下文案在收尾期说明刚做完什么() -> None:
    state = ActivityState(
        updated_at=NOW,
        settle_until=NOW + timedelta(minutes=2),
        last_finished_title="修阀门",
    )
    text = _moment_text(NOW, state, lambda _: "动力室")
    assert "修阀门" in text and "收尾" in text


async def test_活动回合结果写入活动备注(tmp_path: Path) -> None:
    from agent.aliya.life.store import ActivityStore
    from core.config import AgentAliyaSettings

    config = AgentAliyaSettings()
    config.memory.dir = str(tmp_path)
    runtime = AliyaRuntime(
        control=cast("ControlPort", cast("object", None)),
        llm=cast("LLMService", cast("object", None)),
        config=config,
    )
    store = ActivityStore(tmp_path)
    state = ActivityState(updated_at=NOW)
    state.current = Activity(
        id="act_1", title="修阀门", place="engine", kind="repair", started_at=NOW
    )
    await store.save(state)
    runtime._life_store = store

    await runtime._mark_activity_turn_done("act_1", "换了个垫圈")
    loaded = await store.load()
    assert loaded.current is not None
    assert loaded.current.turn_done
    assert loaded.current.notes == "换了个垫圈"


async def test_用户聊完恢复活动计时(tmp_path: Path) -> None:
    from agent.aliya.life.store import ActivityStore
    from core.config import AgentAliyaSettings

    config = AgentAliyaSettings()
    config.memory.dir = str(tmp_path)
    runtime = AliyaRuntime(
        control=cast("ControlPort", cast("object", None)),
        llm=cast("LLMService", cast("object", None)),
        config=config,
    )
    store = ActivityStore(tmp_path)
    now = runtime._now()
    state = ActivityState(updated_at=now)
    state.current = Activity(
        id="act_1", title="修阀门", place="engine", kind="repair", started_at=now
    )
    state.current.pause(now - timedelta(minutes=5))
    await store.save(state)
    runtime._life_store = store
    runtime._life_state = state

    await runtime._resume_activity()
    loaded = await store.load()
    assert loaded.current is not None
    assert loaded.current.paused_at is None
    assert loaded.current.paused_seconds >= 300


async def test_活动先收尾时回合结果补进流水(tmp_path: Path) -> None:
    from agent.aliya.life.store import ActivityStore
    from core.config import AgentAliyaSettings

    config = AgentAliyaSettings()
    config.memory.dir = str(tmp_path)
    runtime = AliyaRuntime(
        control=cast("ControlPort", cast("object", None)),
        llm=cast("LLMService", cast("object", None)),
        config=config,
    )
    store = ActivityStore(tmp_path)
    state = ActivityState(updated_at=NOW)
    state.current = Activity(
        id="act_1", title="修阀门", place="engine", kind="repair", started_at=NOW
    )
    await store.append(state, ended_at=NOW, notes="")
    await store.save(ActivityState(updated_at=NOW))
    runtime._life_store = store

    await runtime._mark_activity_turn_done("act_1", "换了个垫圈")
    assert store.recent()[0]["notes"] == "换了个垫圈"
