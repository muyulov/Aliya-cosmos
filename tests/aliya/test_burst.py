"""连发合并窗口的纯逻辑测试：只注入时间，不碰队列与运行时。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from agent.aliya.turn.burst import Burst
from agent.cosmos.contracts import (
    ConversationContext,
    ConversationTurn,
    InboundEnvelope,
    ReadablePresence,
    TaskBrief,
    TerminalMessage,
)
from core.config.settings import AgentAliyaInboundSettings

_AT = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


def make_envelope(
    message_id: str,
    text: str = "在吗",
    *,
    session_id: str = "s1",
    turns: Sequence[ConversationTurn] = (),
    presence: ReadablePresence | None = None,
) -> InboundEnvelope:
    return InboundEnvelope(
        message=TerminalMessage(
            message_id=message_id,
            direction="user_to_aliya",
            kind="chat",
            text=text,
            at=_AT,
            session_id=session_id,
        ),
        conversation=ConversationContext(session_id=session_id, turns=list(turns)),
        presence=presence,
    )


def make_config(
    *,
    merge_enabled: bool = True,
    merge_window_seconds: float = 0.8,
    typing_grace_seconds: float = 8.0,
    typing_poll_seconds: float = 0.4,
    merge_max_messages: int = 10,
) -> AgentAliyaInboundSettings:
    return AgentAliyaInboundSettings(
        merge_enabled=merge_enabled,
        merge_window_seconds=merge_window_seconds,
        typing_grace_seconds=typing_grace_seconds,
        typing_poll_seconds=typing_poll_seconds,
        merge_max_messages=merge_max_messages,
    )


def test_窗口从最后一条消息重新起算() -> None:
    config = make_config(merge_window_seconds=0.8)
    burst = Burst.open(make_envelope("m1"), now=10.0)

    assert burst.wait_seconds(now=10.5, typing=False, config=config) == pytest.approx(0.3)
    burst.add(make_envelope("m2"), now=11.0)
    assert burst.wait_seconds(now=11.1, typing=False, config=config) == pytest.approx(0.7)


def test_输入中上限从最后一条起算() -> None:
    """关键回归：用户继续打字时，上限不能在 burst 起点被耗尽。"""
    config = make_config(
        merge_window_seconds=0.1,
        typing_grace_seconds=1.0,
        typing_poll_seconds=0.2,
    )
    burst = Burst.open(make_envelope("m1"), now=0.0)

    # 输入中按轮询间隔返回，便于及时感知输入结束
    assert burst.wait_seconds(now=0.5, typing=True, config=config) == pytest.approx(0.2)
    # 接近 grace 上限时按剩余时间收窄
    assert burst.wait_seconds(now=0.9, typing=True, config=config) == pytest.approx(0.1)
    assert burst.wait_seconds(now=1.0, typing=True, config=config) is None
    assert burst.close_reason(typing=True, config=config) == "typing_timeout"

    # 新消息把上限重新推到它之后
    burst.add(make_envelope("m2"), now=1.0)
    assert burst.wait_seconds(now=1.1, typing=True, config=config) == pytest.approx(0.2)


def test_输入窗口不会短于静默窗口() -> None:
    """grace 配得比静默窗口还小时，typing 也不能反而缩短等待。"""
    config = make_config(
        merge_window_seconds=0.8,
        typing_grace_seconds=0.2,
        typing_poll_seconds=0.3,
    )
    burst = Burst.open(make_envelope("m1"), now=0.0)

    assert burst.wait_seconds(now=0.0, typing=True, config=config) == pytest.approx(0.3)
    assert burst.wait_seconds(now=0.5, typing=True, config=config) == pytest.approx(0.3)
    assert burst.wait_seconds(now=0.9, typing=True, config=config) is None


def test_停止输入后改回静默窗口() -> None:
    config = make_config(merge_window_seconds=0.8, typing_grace_seconds=8.0)
    burst = Burst.open(make_envelope("m1"), now=0.0)

    assert burst.wait_seconds(now=0.5, typing=True, config=config) == pytest.approx(0.4)
    assert burst.wait_seconds(now=0.5, typing=False, config=config) == pytest.approx(0.3)
    assert burst.close_reason(typing=False, config=config) == "quiet"


def test_达到上限立即收口() -> None:
    config = make_config(merge_max_messages=2, merge_window_seconds=5.0)
    burst = Burst.open(make_envelope("m1"), now=0.0)
    burst.add(make_envelope("m2"), now=0.1)

    assert burst.full(2) is True
    assert burst.wait_seconds(now=0.2, typing=False, config=config) is None
    assert burst.close_reason(typing=False, config=config) == "max_messages"


def test_关闭合并立即收口() -> None:
    config = make_config(merge_enabled=False)
    burst = Burst.open(make_envelope("m1"), now=0.0)

    assert burst.wait_seconds(now=0.0, typing=False, config=config) is None
    assert burst.close_reason(typing=False, config=config) == "disabled"


def test_单条消息不做无意义拷贝() -> None:
    envelope = make_envelope("m1")
    burst = Burst.open(envelope, now=0.0)

    assert burst.merged() is envelope


def test_合并保留原文并剔除重复历史() -> None:
    old = ConversationTurn(message_id="old", role="user", text="更早的一句", at=_AT)
    earlier = ConversationTurn(message_id="m1", role="user", text="第一句", at=_AT)
    reply = ConversationTurn(message_id="a1", role="aliya", text="嗯。", at=_AT)
    current = ConversationTurn(message_id="m2", role="user", text="第二句", at=_AT)
    presence = ReadablePresence(summary="你在线，刚发过消息", tone="engaged")

    burst = Burst.open(
        make_envelope("m1", "第一句\n\n带空行", turns=[old, earlier], presence=presence),
        now=0.0,
    )
    burst.add(
        make_envelope("m2", "第二句", turns=[old, earlier, reply, current]),
        now=0.1,
    )
    merged = burst.merged()

    assert merged.message.message_id == "m2"
    assert merged.message.text == "第一句\n\n带空行\n第二句"
    assert [turn.message_id for turn in merged.conversation.turns] == ["old", "a1"]
    assert merged.presence == presence


def test_合并以最后一条的任务快照为准() -> None:
    """最后一条显示任务都结束了，就不能回退到首批的旧任务列表。"""
    task = TaskBrief(task_id="t1", agent_name="编辑台", label="改文件", status="running")
    burst = Burst.open(make_envelope("m1"), now=0.0)
    burst.add(make_envelope("m2"), now=0.1)
    burst.envelopes[0].tasks = [task]
    burst.envelopes[1].tasks = []

    assert burst.merged().tasks == []
