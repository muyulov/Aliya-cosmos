"""Aliya 运行时测试。

测试桩刻意只实现被测路径需要的控制面能力：签名与协议一致，未被调用的方法
保持 NotImplementedError 或空返回。私有成员访问与忽略返回值是测试的既定用法。
"""

# pyright: reportPrivateUsage=false, reportUnusedParameter=false, reportUnusedCallResult=false

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast, override

import pytest
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from agent.aliya.memory.store import MemoryStore
from agent.aliya.ports import ControlPort
from agent.aliya.runtime import (
    AliyaRuntime,
    _moment_text,
    batch_needs_report,
    event_brief,
    remember_result,
)
from agent.aliya.turn.context import TurnContext
from agent.cosmos.contracts import (
    AgentCard,
    AgentDetail,
    AgentProgress,
    AgentRuntimeState,
    AgentStatus,
    AliyaContext,
    ConversationContext,
    CosmosCapabilities,
    CosmosEvent,
    DesktopEntry,
    DesktopLayoutPatch,
    DesktopSnapshot,
    DispatchHandle,
    DispatchIntent,
    DispatchPlan,
    Hypothesis,
    InboundEnvelope,
    LinkState,
    PresenceField,
    PresenceSnapshot,
    ProactiveReceipt,
    ReadablePresence,
    ReadableState,
    TaskBrief,
    TaskHandle,
    TerminalMessage,
    WorldInference,
    WorldOutcomeReport,
)
from core.config.settings import (
    AgentAliyaInboundSettings,
    AgentAliyaInitiativeSettings,
    AgentAliyaMemorySettings,
    AgentAliyaPersonaSettings,
    AgentAliyaReplySettings,
    AgentAliyaSettings,
    AgentAliyaToolsSettings,
    LLMSettings,
)
from core.llm import AssistantReply, LLMService


class FakeControl:
    """ControlPort 的测试桩：只实现被测路径，其余方法保持未实现。"""

    def __init__(self) -> None:
        self.inbound_queue: asyncio.Queue[InboundEnvelope] = asyncio.Queue()
        self.event_queue: asyncio.Queue[CosmosEvent] = asyncio.Queue()
        self.delivered: list[str] = []
        self.delivered_kinds: list[str] = []
        self.notified: list[str] = []
        self.proactive: list[str] = []
        self.acked: list[str] = []
        self.contexts: list[AliyaContext] = []
        self.since: int | None = None
        self.cursors: Mapping[str, int] | None = None
        self.intents: list[DispatchIntent] = []

    def now(self) -> datetime:
        return datetime.now(UTC)

    async def handshake(self) -> CosmosCapabilities:
        return CosmosCapabilities(api_version="1.0", contract_version="1.0.0")

    def inbound(self) -> AsyncIterator[InboundEnvelope]:
        return self._inbound()

    async def _inbound(self) -> AsyncIterator[InboundEnvelope]:
        while True:
            yield await self.inbound_queue.get()

    async def ack_inbound(self, message_id: str) -> None:
        self.acked.append(message_id)

    def subscribe(
        self,
        topics: Sequence[str],
        *,
        since_sequence: int | None = None,
        cursors: Mapping[str, int] | None = None,
    ) -> AsyncIterator[CosmosEvent]:
        return self._subscribe(since_sequence=since_sequence, cursors=cursors)

    async def _subscribe(
        self,
        *,
        since_sequence: int | None = None,
        cursors: Mapping[str, int] | None = None,
    ) -> AsyncIterator[CosmosEvent]:
        self.since = since_sequence
        self.cursors = cursors
        while True:
            yield await self.event_queue.get()

    async def deliver(self, text: str, *, session_id: str, kind: str = "chat") -> None:
        self.delivered.append(text)
        self.delivered_kinds.append(kind)

    async def notify(self, text: str, *, dispatch_id: str | None = None) -> ProactiveReceipt:
        self.notified.append(text)
        return ProactiveReceipt(accepted=True, reason="ok")

    async def send_proactive(self, text: str) -> ProactiveReceipt:
        self.proactive.append(text)
        return ProactiveReceipt(accepted=True, reason="ok")

    async def history(self, session_id: str, limit: int = 20) -> list[TerminalMessage]:
        return []

    async def set_aliya_context(self, ctx: AliyaContext) -> None:
        self.contexts.append(ctx)

    async def report_world_outcome(self, report: WorldOutcomeReport) -> None:
        return None

    async def describe_desktop(self) -> DesktopSnapshot:
        return DesktopSnapshot(generated_at=datetime.now(UTC), summary="桌面")

    async def get_agent(self, agent_id: str) -> AgentDetail:
        raise NotImplementedError

    async def open_agent(self, agent_id: str) -> AgentDetail:
        raise NotImplementedError

    async def patch_layout(self, patch: DesktopLayoutPatch) -> DesktopSnapshot:
        raise NotImplementedError

    async def plan(self, intent: DispatchIntent) -> DispatchPlan:
        self.intents.append(intent)
        return DispatchPlan(decision="reply_only", rationale="ok")

    async def invoke_agent(
        self, agent_id: str, params: dict[str, object], *, session_id: str
    ) -> TaskHandle:
        raise NotImplementedError

    async def execute_plan(self, plan: DispatchPlan) -> DispatchHandle:
        raise NotImplementedError

    async def cancel_task(self, task_id: str) -> None:
        return None

    async def cancel_dispatch(self, dispatch_id: str) -> None:
        return None

    async def retry_task(self, task_id: str) -> TaskHandle:
        raise NotImplementedError

    async def list_tasks(self, agent_id: str | None = None, limit: int = 20) -> list[TaskBrief]:
        return []

    def get_presence(self) -> PresenceSnapshot:
        return PresenceSnapshot(
            captured_at=datetime.now(UTC),
            readable=ReadablePresence(summary="在电脑前"),
        )

    async def fetch_presence(self) -> PresenceSnapshot:
        return self.get_presence()

    async def set_presence_visibility(self, fields: Sequence[PresenceField]) -> None:
        return None

    async def get_link_state(self) -> LinkState:
        return "up"

    async def get_world_view(self, force: bool = False) -> WorldInference | None:
        return None

    async def refresh_world(self) -> WorldInference | None:
        return None


class StatefulControl(FakeControl):
    """启动时能返回桌面、世界与状态的控制面桩。"""

    def __init__(self) -> None:
        super().__init__()
        self.desktop: DesktopSnapshot = DesktopSnapshot(
            generated_at=datetime.now(UTC),
            summary="桌面上有两张卡",
        )
        self.world: WorldInference = WorldInference(
            inference_id="i1",
            generated_at=datetime.now(UTC),
            snapshot="夜里很安静",
            hypotheses=[Hypothesis(statement="她可能失眠", confidence=0.8, basis="时间")],
        )

    @override
    async def describe_desktop(self) -> DesktopSnapshot:
        return self.desktop

    @override
    async def get_world_view(self, force: bool = False) -> WorldInference | None:
        return self.world

    @override
    async def get_link_state(self) -> LinkState:
        return "up"


class FakeLLM(LLMService):
    """LLMService 的测试桩：只覆写回合用到的两个入口，不建客户端。"""

    def __init__(
        self,
        content: str = "在。",
        delay: float = 0.0,
        chat_reply: str = "滚动摘要",
    ) -> None:
        super().__init__(LLMSettings())
        self.content: str = content
        self.delay: float = delay
        self.chat_reply: str = chat_reply
        self.messages: list[ChatCompletionMessageParam] = []
        self.chat_calls: list[Sequence[ChatCompletionMessageParam]] = []

    @property
    def system_text(self) -> str:
        """首条消息的正文，供断言系统提示用。"""
        if not self.messages:
            return ""
        content = cast("dict[str, object]", cast("object", self.messages[0])).get("content")
        return content if isinstance(content, str) else ""

    @property
    def prompt_text(self) -> str:
        """全部消息正文：上下文与工具索引走消息，不再进系统提示词。"""
        parts: list[str] = []
        for message in self.messages:
            content = cast("dict[str, object]", cast("object", message)).get("content")
            if isinstance(content, str):
                parts.append(content)
        return "\n".join(parts)

    def text_of(self, role: str) -> list[str]:
        """按角色取出消息正文，供断言上下文注入用。"""
        texts: list[str] = []
        for message in self.messages:
            data = cast("dict[str, object]", cast("object", message))
            content = data.get("content")
            if data.get("role") == role and isinstance(content, str):
                texts.append(content)
        return texts

    @override
    async def chat_tools(
        self,
        messages: Sequence[ChatCompletionMessageParam],
        tools: Sequence[ChatCompletionToolParam],
        **_kwargs: object,
    ) -> AssistantReply:
        self.messages = list(messages)
        if self.delay:
            await asyncio.sleep(self.delay)
        return AssistantReply(content=self.content, tool_calls=())

    @override
    async def chat(
        self,
        messages: Sequence[ChatCompletionMessageParam],
        **_kwargs: object,
    ) -> str:
        self.chat_calls.append(messages)
        return self.chat_reply


def make_envelope(
    message_id: str,
    text: str = "在吗",
    presence: ReadablePresence | None = None,
    session_id: str = "s1",
) -> InboundEnvelope:
    return InboundEnvelope(
        message=TerminalMessage(
            message_id=message_id,
            direction="user_to_aliya",
            kind="chat",
            text=text,
            session_id=session_id,
        ),
        conversation=ConversationContext(session_id=session_id),
        presence=presence,
    )


def make_config(
    tmp_path: Path,
    *,
    timeout: float = 120,
    inbound: AgentAliyaInboundSettings | None = None,
) -> AgentAliyaSettings:
    #: 测试默认把静默窗口压到最短，避免每个用例都真等 0.8 秒
    return AgentAliyaSettings(
        memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
        inbound=inbound
        or AgentAliyaInboundSettings(
            merge_window_seconds=0.05,
            typing_poll_seconds=0.01,
            typing_grace_seconds=0.3,
        ),
        reply=AgentAliyaReplySettings(turn_timeout_seconds=timeout),
    )


async def wait_until(predicate: Callable[[], bool], *, timeout: float = 2.0) -> None:
    """轮询等待条件成立；比固定 sleep 稳，慢机上也不会把「还没处理」当成「不回复」。"""
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")


def presence_event(sequence: int, *, typing: bool, at: datetime | None = None) -> CosmosEvent:
    """构造一条带输入状态的 presence.changed 事件。"""
    readable = ReadablePresence(summary="你在线，正在输入", tone="engaged")
    now = at or datetime.now(UTC)
    return CosmosEvent(
        event_id=f"p{sequence}",
        topic="presence.changed",
        sequence=sequence,
        at=now,
        payload={
            "revision": sequence,
            "changed": ["typing"],
            "readable": readable.model_dump(mode="json"),
            "snapshot": {
                "captured_at": now.isoformat(),
                "readable": readable.model_dump(mode="json"),
                "fields": {"typing": {"is_typing": typing}},
            },
        },
    )


def test_remember_result_counts_per_dispatch() -> None:
    counts: dict[str, int] = {}
    remember_result({"dispatch_id": "d1"}, counts)
    remember_result({"dispatch_id": "d1"}, counts)
    remember_result({"dispatch_id": None}, counts)
    assert counts == {"d1": 2}


def test_batch_skipped_when_all_results_reported() -> None:
    outcome: dict[str, object] = {"status": "ok", "results": [{}, {}]}
    assert batch_needs_report(outcome, 2) is False
    assert batch_needs_report(outcome, 1) is True


def test_batch_with_partial_status_still_reports() -> None:
    outcome: dict[str, object] = {"status": "partial", "results": [{}]}
    assert batch_needs_report(outcome, 1) is True


@pytest.mark.asyncio
async def test_inbound_turn_is_serial(tmp_path: Path) -> None:
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.delivered == ["在。"]
        assert control.acked == ["m1"]
        prompt = llm.prompt_text
        assert "send_message" in prompt
        assert "dispatch_task" in prompt
        turns = MemoryStore(tmp_path).recent_turns()
        assert [turn.role for turn in turns] == ["user", "aliya"]
        assert turns[0].message_id == "m1"
        assert turns[1].message_id == "m1:reply"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_连发消息合并成一个回合(tmp_path: Path) -> None:
    """短时间内连发多条：只起一个回合，提示词里合并成一段。"""
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(control=control, llm=llm, config=make_config(tmp_path))
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1", "第一句"))
        control.inbound_queue.put_nowait(make_envelope("m2", "第二句"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.delivered == ["在。"]
        assert "第一句\n第二句" in llm.prompt_text
        turns = MemoryStore(tmp_path).recent_turns()
        # 两条用户消息各自落盘，回复只挂在最后一条上
        assert [turn.role for turn in turns] == ["user", "user", "aliya"]
        assert [turn.message_id for turn in turns][:2] == ["m1", "m2"]
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_不同会话的消息不合并(tmp_path: Path) -> None:
    """合并只发生在同一会话内，避免把两个会话的原文混进同一个提示词。"""
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(control=control, llm=llm, config=make_config(tmp_path))
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1", "甲会话"))
        control.inbound_queue.put_nowait(make_envelope("m2", "乙会话", session_id="s2"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.delivered == ["在。", "在。"]
        assert "甲会话" not in llm.text_of("user")[-1]
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_用户仍在输入时延后回复(tmp_path: Path) -> None:
    """静默窗口过后用户还在输入就继续等，输入结束才合并回复。"""
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(
            tmp_path,
            inbound=AgentAliyaInboundSettings(
                merge_window_seconds=0.2,
                typing_poll_seconds=0.01,
                typing_grace_seconds=0.6,
            ),
        ),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1", "第一句"))
        # 等 m1 被接收后再上报输入中，避免两条队列的调度顺序把状态覆盖掉
        await wait_until(lambda: control.acked == ["m1"])
        control.event_queue.put_nowait(presence_event(1, typing=True))
        await wait_until(lambda: runtime._typing)
        # 已超过静默窗口，但用户还在输入：不应回复
        await asyncio.sleep(0.2)
        assert control.delivered == []

        control.inbound_queue.put_nowait(make_envelope("m2", "第二句"))
        await wait_until(lambda: "m2" in control.acked)
        control.event_queue.put_nowait(presence_event(2, typing=False))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.delivered == ["在。"]
        assert "第一句\n第二句" in llm.prompt_text
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_输入上限从最后一条消息重新计时(tmp_path: Path) -> None:
    """用户补发一条后，typing 上限应从新消息重新起算，不能在 burst 起点被耗尽。"""
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(
            tmp_path,
            inbound=AgentAliyaInboundSettings(
                merge_window_seconds=0.5,
                typing_poll_seconds=0.01,
                typing_grace_seconds=1.5,
            ),
        ),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1", "第一句"))
        await wait_until(lambda: control.acked == ["m1"])
        control.event_queue.put_nowait(presence_event(1, typing=True))
        await wait_until(lambda: runtime._typing)
        # 超过静默窗口，但仍在 grace 内：不回
        await asyncio.sleep(0.8)
        assert control.delivered == []

        control.inbound_queue.put_nowait(make_envelope("m2", "第二句"))
        await wait_until(lambda: "m2" in control.acked)
        # 消息到达会清空 typing；模拟用户继续输入
        control.event_queue.put_nowait(presence_event(2, typing=True))
        await wait_until(lambda: runtime._typing)
        # 距 m1 已超过 1.5s（旧规则会在这里切断），但距 m2 还没到上限
        await asyncio.sleep(0.8)
        assert control.delivered == []

        control.event_queue.put_nowait(presence_event(3, typing=False))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.delivered == ["在。"]
        assert "第一句\n第二句" in llm.prompt_text
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_危机消息跳过合并窗口(tmp_path: Path) -> None:
    """命中危机词时不等静默窗口，安全优先。"""
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(
            tmp_path,
            inbound=AgentAliyaInboundSettings(
                merge_window_seconds=5.0,
                typing_grace_seconds=5.0,
            ),
        ),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1", "我不想活了"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=1)
        assert control.delivered == ["在。"]
        assert runtime._crisis is True
        # 危机回合的上下文要标出信号与优先级；只标状态，不规定话术。
        assert "危险信号" in llm.prompt_text
        assert "问她" not in llm.prompt_text
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_合并达到上限立即起回合(tmp_path: Path) -> None:
    """窗口远大于测试时长，凑满上限时也应立即收口。"""
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(
            tmp_path,
            inbound=AgentAliyaInboundSettings(
                merge_window_seconds=5.0,
                typing_grace_seconds=5.0,
                merge_max_messages=2,
            ),
        ),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1", "第一句"))
        control.inbound_queue.put_nowait(make_envelope("m2", "第二句"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=1)
        assert control.delivered == ["在。"]
        assert "第一句\n第二句" in llm.prompt_text
    finally:
        await runtime.stop()


def test_迟到的输入事件不覆盖消息状态(tmp_path: Path) -> None:
    """消息之后才被消费的旧 typing=true 事件，不能把刚清掉的状态又置回。"""
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    runtime._last_user_at = datetime(2026, 12, 5, 10, 0, 5, tzinfo=UTC)

    runtime._cache_event(
        presence_event(1, typing=True, at=datetime(2026, 12, 5, 10, 0, 4, tzinfo=UTC))
    )
    assert runtime._typing is False

    runtime._cache_event(
        presence_event(2, typing=True, at=datetime(2026, 12, 5, 10, 0, 6, tzinfo=UTC))
    )
    assert runtime._typing is True


@pytest.mark.asyncio
async def test_合并回复后重启不重放同批次消息(tmp_path: Path) -> None:
    """合并回合只写最后一条的 :reply，前面几条必须登记为已答复。"""
    control = FakeControl()
    runtime = AliyaRuntime(control=control, llm=FakeLLM(), config=make_config(tmp_path))
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1", "第一句"))
        control.inbound_queue.put_nowait(make_envelope("m2", "第二句"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.delivered == ["在。"]
        assert MemoryStore(tmp_path).unanswered_turns() == []
    finally:
        await runtime.stop()

    restarted_control = FakeControl()
    restarted = AliyaRuntime(
        control=restarted_control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    await restarted.start()
    try:
        await asyncio.wait_for(restarted.wait_idle(), timeout=2)
        assert restarted_control.delivered == []
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_用户回合的对方状态标明主体并保留时机建议(tmp_path: Path) -> None:
    """presence 文案用「你」指对方，直接注入会被读成她自己，必须标主体并带 hint。"""
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(
            make_envelope(
                "m1",
                "梦",
                presence=ReadablePresence(
                    summary="你在线，刚发过消息",
                    tone="engaged",
                    hint="可以正常聊",
                ),
            )
        )
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert "对方状态：你在线，刚发过消息（可以正常聊）" in llm.prompt_text
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_第二次说话带上距上次说话的间隔(tmp_path: Path) -> None:
    """隔了多久要由运行时给，不能让模型自己猜；第一次没有参照就不写。"""
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(control=control, llm=llm, config=make_config(tmp_path))
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1", "第一句"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert "距上次说话" not in llm.prompt_text

        control.inbound_queue.put_nowait(make_envelope("m2", "第二句"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert "距上次说话：刚刚" in llm.prompt_text
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_turn_timeout_falls_back(tmp_path: Path) -> None:
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(delay=1.0),
        config=make_config(tmp_path, timeout=0.05),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=3)
        assert control.delivered == [AgentAliyaSettings().reply.fallback_text]
        # 失败提示以 system 身份发出，不是 Aliya 说的话。
        assert control.delivered_kinds == ["system"]
        assert [turn.role for turn in MemoryStore(tmp_path).recent_turns()] == ["user"]
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_event_subscription_resumes_from_min_cursor(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    store.save_cursor(3, topic="agent.result")
    store.save_cursor(1, topic="presence.changed")

    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        for _ in range(50):
            if control.since is not None:
                break
            await asyncio.sleep(0.01)
        assert control.since == 1
        assert control.cursors == {"agent.result": 3, "presence.changed": 1}
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_long_term_memory_is_injected(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    store.save_summary("她最近在整理旧照片")
    store.save_anchors(["风信子"])
    store.save_open_topics(["海边的约定"])
    store.save_unspoken(["只对你说的话"])

    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        prompt = llm.prompt_text
        assert "她最近在整理旧照片" in prompt
        assert "风信子" in prompt
        assert "海边的约定" in prompt
        assert "只对你说的话" in prompt
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_startup_recovers_unanswered_turn(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    store.record_inbound("m0", "在吗", session_id="s1")

    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.delivered == ["在。"]
        assert control.acked == []
        turns = store.recent_turns()
        assert [turn.role for turn in turns] == ["user", "aliya"]
        assert turns[1].message_id == "m0:reply"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_replayed_persisted_turn_is_acked_once(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    store.record_inbound("m0", "在吗", session_id="s1")

    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        control.inbound_queue.put_nowait(make_envelope("m0"))
        for _ in range(50):
            if control.acked == ["m0"]:
                break
            await asyncio.sleep(0.01)
        assert control.acked == ["m0"]
        turns = store.recent_turns()
        assert len([turn for turn in turns if turn.role == "user"]) == 1
    finally:
        await runtime.stop()


def test_event_brief_reads_nested_payloads() -> None:
    result = CosmosEvent(
        event_id="e1",
        topic="agent.result",
        sequence=1,
        at=datetime.now(UTC),
        payload={
            "agent_id": "echo",
            "task_id": "t1",
            "dispatch_id": "d1",
            "result": {"status": "ok", "summary": "登录修好了"},
        },
    )
    assert event_brief(result) == "任务完成：登录修好了"

    with_content = CosmosEvent(
        event_id="e1b",
        topic="agent.result",
        sequence=2,
        at=datetime.now(UTC),
        payload={
            "result": {
                "status": "ok",
                "summary": "搜到结果",
                "content": "今天有两条消息。\n参考：https://example.com",
            }
        },
    )
    brief = event_brief(with_content)
    assert "内容：" in brief
    assert "今天有两条消息" in brief

    finished = CosmosEvent(
        event_id="e2",
        topic="dispatch.finished",
        sequence=1,
        at=datetime.now(UTC),
        payload={
            "outcome": {
                "status": "partial",
                "summary": "1 个完成，1 个失败",
                "results": [{"summary": "登录修好了"}],
            }
        },
    )
    assert "这一批部分完成：1 个完成，1 个失败" in event_brief(finished)
    assert "- 登录修好了" in event_brief(finished)

    abnormal = CosmosEvent(
        event_id="e3",
        topic="agent.abnormal",
        sequence=1,
        at=datetime.now(UTC),
        payload={
            "agent_id": "echo",
            "reason": "timeout",
            "error": {"message": "超过 60 秒", "user_hint": "可以重试"},
        },
    )
    assert "任务超时：超过 60 秒" in event_brief(abnormal)
    assert "提示：可以重试" in event_brief(abnormal)

    progress = CosmosEvent(
        event_id="e4",
        topic="agent.progress",
        sequence=1,
        at=datetime.now(UTC),
        payload={
            "task_id": "t1",
            "agent_id": "echo",
            "label": "整理照片",
            "progress": 0.4,
            "step": "正在筛选",
            "at": datetime.now(UTC).isoformat(),
        },
    )
    assert event_brief(progress) == "整理照片（40%）：正在筛选"


@pytest.mark.asyncio
async def test_world_inference_is_cached_and_injected(tmp_path: Path) -> None:
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        control.event_queue.put_nowait(
            CosmosEvent(
                event_id="e1",
                topic="world.inference",
                sequence=1,
                at=datetime.now(UTC),
                payload={
                    "inference": {
                        "inference_id": "i1",
                        "generated_at": datetime.now(UTC).isoformat(),
                        "snapshot": "夜里很安静",
                        "hypotheses": [
                            {
                                "statement": "她可能失眠",
                                "confidence": 0.8,
                                "basis": "时间",
                            }
                        ],
                        "action_windows": [
                            {
                                "window": "现在",
                                "suggestion": "轻声问候",
                                "rationale": "她还没睡",
                            }
                        ],
                    }
                },
            )
        )
        await asyncio.sleep(0.05)
        control.inbound_queue.put_nowait(make_envelope("m1"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        prompt = llm.prompt_text
        assert "夜里很安静" in prompt
        assert "她可能失眠" in prompt
        assert "轻声问候" in prompt
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_event_report_uses_notify_with_real_payload(tmp_path: Path) -> None:
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        control.event_queue.put_nowait(
            CosmosEvent(
                event_id="e1",
                topic="agent.result",
                sequence=1,
                at=datetime.now(UTC),
                payload={
                    "agent_id": "echo",
                    "task_id": "t1",
                    "dispatch_id": "d1",
                    "result": {"status": "ok", "summary": "登录修好了"},
                },
            )
        )
        for _ in range(100):
            if control.notified:
                break
            await asyncio.sleep(0.01)
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        user_messages = llm.text_of("user")
        assert "任务完成：登录修好了" in user_messages
        assert control.notified == ["在。"]
        assert control.delivered == []
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_活动回合投到最近活跃会话而不是空会话(tmp_path: Path) -> None:
    """活动回合没有自己的会话：投到最近会话，且不占用主动消息额度。"""
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    runtime._last_session_id = "web"
    turn = TurnContext(origin="activity", proactive=True, silent=True)
    runtime._bind_turn(turn)

    accepted = await runtime._send(turn, "刚把旧手册翻到一半。")

    assert accepted is True
    assert control.delivered == ["刚把旧手册翻到一半。"]
    assert control.proactive == []


@pytest.mark.asyncio
async def test_活动回合没有会话时跳过投递(tmp_path: Path) -> None:
    """连最近会话都没有时宁可不说，也不要发进空 session。"""
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    turn = TurnContext(origin="activity", proactive=True, silent=True)
    runtime._bind_turn(turn)

    accepted = await runtime._send(turn, "刚把旧手册翻到一半。")

    assert accepted is False
    assert control.delivered == []
    assert control.proactive == []


@pytest.mark.asyncio
async def test_start_primes_desktop_presence_and_world(tmp_path: Path) -> None:
    control = StatefulControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        prompt = llm.prompt_text
        assert "平板：桌面上有两张卡" in prompt
        assert "在电脑前" in prompt
        assert "夜里很安静" in prompt
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_describe_desktop_exposes_agent_id(tmp_path: Path) -> None:
    """dispatch_task 的 agent_id 只能从 see_desktop 获得，输出必须带 id。"""
    control = StatefulControl()
    control.desktop = DesktopSnapshot(
        generated_at=datetime.now(UTC),
        summary="桌上有一张卡",
        entries=[
            DesktopEntry(
                card=AgentCard(
                    id="echo",
                    name="回声",
                    summary="复述内容",
                    description="把给定内容复述一遍",
                    capabilities=["repeat"],
                ),
                status="idle",
                readable=ReadableState(summary="闲着"),
            )
        ],
    )
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    text = await runtime.describe_desktop()
    assert "echo｜回声" in text
    assert "能做：repeat" in text


def test_event_caches_feed_task_and_desktop_context(tmp_path: Path) -> None:
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    now = datetime.now(UTC)
    runtime._cache_event(
        CosmosEvent(
            event_id="e1",
            topic="agent.state.changed",
            sequence=1,
            at=now,
            payload=AgentRuntimeState(
                agent_id="echo",
                status="running",
                running=1,
            ).model_dump(mode="json"),
        )
    )
    runtime._cache_event(
        CosmosEvent(
            event_id="e2",
            topic="agent.progress",
            sequence=2,
            at=now,
            payload=AgentProgress(
                task_id="t1",
                agent_id="echo",
                label="整理照片",
                progress=0.4,
                step="正在筛选",
                at=now,
            ).model_dump(mode="json"),
        )
    )
    runtime._cache_event(
        CosmosEvent(
            event_id="e3",
            topic="desktop.layout.changed",
            sequence=3,
            at=now,
            payload=DesktopSnapshot(
                generated_at=now,
                summary="桌面很干净",
            ).model_dump(mode="json"),
        )
    )
    tasks = runtime._tasks_text()
    assert tasks is not None
    assert "你派出去的活：1 件在做" in tasks
    assert "整理照片（40%）：正在筛选" in tasks
    assert runtime._desktop_text() == "平板：桌面很干净"


def _desktop_entry(status: AgentStatus) -> DesktopEntry:
    return DesktopEntry(
        card=AgentCard(
            id="echo",
            name="回声",
            summary="复述内容",
            description="把给定内容复述一遍",
            capabilities=["repeat"],
        ),
        status=status,
        readable=ReadableState(summary="闲着" if status == "idle" else "在忙"),
    )


def test_全部空闲的平板不进上下文(tmp_path: Path) -> None:
    """工具全闲着时不该每回合注入「5 个空闲」，否则模型会反复播报。"""
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    runtime._control_state.desktop = DesktopSnapshot(
        generated_at=datetime.now(UTC),
        summary="5 个工具，5 个空闲",
        entries=[_desktop_entry("idle") for _ in range(5)],
    )
    assert runtime._desktop_text() is None


def test_有任务在跑时平板仍进上下文(tmp_path: Path) -> None:
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    runtime._control_state.desktop = DesktopSnapshot(
        generated_at=datetime.now(UTC),
        summary="2 个工具，1 个空闲，1 个正在忙",
        entries=[_desktop_entry("idle"), _desktop_entry("running")],
    )
    assert runtime._desktop_text() == "平板：2 个工具，1 个空闲，1 个正在忙"


def test_长期记忆里的事实会进上下文(tmp_path: Path) -> None:
    """remember(kind=fact) 写进去的事实必须能被后续回合读到，否则「记住」是空话。"""
    store = MemoryStore(str(tmp_path))
    assert store.remember("我的中文名字是梦", "fact") is True
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    memory = runtime._compose_memory(None)
    assert memory is not None
    assert "记得：我的中文名字是梦" in memory


@pytest.mark.asyncio
async def test_dispatch_hint_includes_tool_preferences(tmp_path: Path) -> None:
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            tools=AgentAliyaToolsSettings(prefer_agents=["echo"], max_parallel_dispatch=1),
        ),
    )
    await runtime.dispatch("看看登录")
    intent = control.intents[0]
    assert intent.hint == "优先使用：echo；最多并行 1 个"


@pytest.mark.asyncio
async def test_outbound_check_and_limit_follow_config(tmp_path: Path) -> None:
    config = AgentAliyaSettings(
        memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
        reply=AgentAliyaReplySettings(
            max_chars_per_message=5,
            post_checks=["narration"],
        ),
    )
    llm = FakeLLM(chat_reply="这是一句很长的改写结果")
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=llm,
        config=config,
    )
    prepared = await runtime._prepare_outbound("（笑）123456")
    assert len(prepared) == 5
    assert prepared.endswith("…")
    assert llm.chat_calls


@pytest.mark.asyncio
async def test_zero_limit_keeps_message_intact(tmp_path: Path) -> None:
    config = AgentAliyaSettings(
        memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
        reply=AgentAliyaReplySettings(max_chars_per_message=0, post_checks=[]),
    )
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=config,
    )
    text = "很长的回复" * 1_000
    assert await runtime._prepare_outbound(text) == text


@pytest.mark.asyncio
async def test_outbound_check_rewrites_before_sending(tmp_path: Path) -> None:
    llm = FakeLLM(chat_reply="好的")
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=llm,
        config=make_config(tmp_path),
    )
    prepared = await runtime._prepare_outbound("（笑）好啊")
    assert prepared == "好的"


@pytest.mark.asyncio
async def test_crisis_phase_is_reported(tmp_path: Path) -> None:
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1", "我不想活了"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.contexts[-1].phase == "crisis"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_default_anchors_are_seeded(tmp_path: Path) -> None:
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(
                dir=str(tmp_path),
                anchors=["风信子", "拉姆石"],
            ),
        ),
    )
    await runtime.start()
    try:
        assert MemoryStore(tmp_path).load_anchors() == ["风信子", "拉姆石"]
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_ticker_requires_semantic_preference(tmp_path: Path) -> None:
    control = FakeControl()
    llm = FakeLLM()
    MemoryStore(tmp_path).save_open_topics(["上次没说完的排障"])
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            initiative=AgentAliyaInitiativeSettings(
                tick_seconds=0.01,
                prefer_when=["有未收尾的话题且间隔超过 6 小时"],
            ),
        ),
    )
    await runtime.start()
    try:
        for _ in range(100):
            if control.proactive:
                break
            await asyncio.sleep(0.01)
        assert control.proactive == ["在。"]
        messages = llm.messages
        assert isinstance(messages, list)
        assert any(
            "现在是" in str(message.get("content")) and "距上次对话" in str(message.get("content"))
            for message in messages
        )
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_ticker_skips_when_preference_not_matched(tmp_path: Path) -> None:
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            initiative=AgentAliyaInitiativeSettings(
                tick_seconds=0.01,
                prefer_when=["有未收尾的话题且间隔超过 6 小时"],
            ),
        ),
    )
    await runtime.start()
    try:
        await asyncio.sleep(0.1)
        assert control.proactive == []
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_proactive_reply_is_persisted(tmp_path: Path) -> None:
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(content="嗯。"),
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        turn = TurnContext(
            user_text="（现在没有人说话。）",
            session_id="s1",
            proactive=True,
            origin="proactive",
        )
        turn.sender = lambda text, turn=turn: runtime._send_for_turn(turn, text)
        runtime._queue.put_nowait(turn)
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.proactive == ["嗯。"]
        turns = MemoryStore(tmp_path).recent_turns()
        assert any(
            item.role == "aliya"
            and item.text == "嗯。"
            and item.message_id.startswith("proactive:")
            for item in turns
        )
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_memory_compresses_when_turns_exceed_limit(tmp_path: Path) -> None:
    control = FakeControl()
    llm = FakeLLM(chat_reply="滚动摘要")
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(
                dir=str(tmp_path),
                max_turns=2,
                summary_chars=100,
            ),
            inbound=AgentAliyaInboundSettings(merge_window_seconds=0.02),
        ),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        control.inbound_queue.put_nowait(make_envelope("m2"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        store = MemoryStore(tmp_path)
        assert store.load_summary() == "滚动摘要"
        assert len(store.recent_turns()) == 1
        assert llm.chat_calls
    finally:
        await runtime.stop()


def test_world_inference_drops_older_revision(tmp_path: Path) -> None:
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    now = datetime.now(UTC)

    def event(revision: int, snapshot: str) -> CosmosEvent:
        view = WorldInference(
            inference_id=f"i{revision}",
            generated_at=now,
            revision=revision,
            snapshot=snapshot,
            hypotheses=[Hypothesis(statement="她可能失眠", confidence=0.8, basis="时间")],
        )
        return CosmosEvent(
            event_id=f"e{revision}",
            topic="world.inference",
            sequence=revision,
            at=now,
            payload={"inference": view.model_dump(mode="json")},
        )

    runtime._cache_event(event(2, "新结论"))
    runtime._cache_event(event(1, "旧结论"))
    assert runtime._control_state.world is not None
    assert runtime._control_state.world.snapshot == "新结论"


@pytest.mark.asyncio
async def test_refresh_world_updates_cached_state(tmp_path: Path) -> None:
    """手动刷新世界必须写回 ControlState，否则后续回合一直读旧推演。"""
    control = FakeControl()
    view = WorldInference(
        inference_id="i9",
        generated_at=datetime.now(UTC),
        snapshot="刷新后的结论",
        hypotheses=[Hypothesis(statement="她可能饿了", confidence=0.9, basis="时间")],
    )

    async def refresh() -> WorldInference | None:
        return view

    control.refresh_world = refresh  # type: ignore[method-assign]
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    text = await runtime.refresh_world()
    assert "刷新后的结论" in text
    assert runtime._control_state.world is view


def test_user_active_cancels_pending_proactive(tmp_path: Path) -> None:
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    turn = TurnContext(user_text="（现在没有人说话。）", proactive=True, origin="proactive")
    runtime._proactive_planned.plan(turn)
    runtime._cache_event(
        CosmosEvent(
            event_id="e1",
            topic="user.active",
            sequence=1,
            at=datetime.now(UTC),
            payload={},
        )
    )
    assert turn.canceled is True
    assert runtime._proactive_planned.count == 0


@pytest.mark.asyncio
async def test_canceled_proactive_turn_is_skipped(tmp_path: Path) -> None:
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        turn = TurnContext(
            user_text="（现在没有人说话。）",
            proactive=True,
            origin="proactive",
            canceled=True,
        )
        runtime._queue.put_nowait(turn)
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert control.proactive == []
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_event_turn_is_dropped_when_queue_full(tmp_path: Path) -> None:
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    for _ in range(32):
        runtime._queue.put_nowait(TurnContext(origin="event", droppable=True))
    assert await runtime._enqueue(TurnContext(origin="event", droppable=True)) is False
    assert runtime._queue.qsize() == 32


@pytest.mark.asyncio
async def test_wake_event_waits_for_queue_space(tmp_path: Path) -> None:
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    for _ in range(32):
        runtime._queue.put_nowait(TurnContext(origin="event", droppable=True))
    pending = asyncio.create_task(runtime._enqueue(TurnContext(origin="event")))
    await asyncio.sleep(0)
    assert pending.done() is False
    runtime._queue.get_nowait()
    await asyncio.wait_for(pending, timeout=1)
    assert runtime._queue.qsize() == 32


def test_progress_forwarding_follows_config(tmp_path: Path) -> None:
    event = CosmosEvent(
        event_id="e1",
        topic="agent.progress",
        sequence=1,
        at=datetime.now(UTC),
        payload={},
    )
    never = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            reply=AgentAliyaReplySettings(progress_forwarding="never"),
        ),
    )
    always = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            reply=AgentAliyaReplySettings(progress_forwarding="always"),
        ),
    )
    assert never._should_report(event) is False
    assert always._should_report(event) is True

    on_wait = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            reply=AgentAliyaReplySettings(progress_forwarding="on_wait"),
        ),
    )
    assert on_wait._should_report(event) is False
    on_wait._current_turn = TurnContext(user_text="在吗")
    assert on_wait._should_report(event) is True


@pytest.mark.asyncio
async def test_persona_includes_are_loaded(tmp_path: Path) -> None:
    base = tmp_path / "persona.md"
    base.write_text("基础人格", encoding="utf-8")
    extra = tmp_path / "extra.md"
    extra.write_text("附加人格", encoding="utf-8")
    control = FakeControl()
    llm = FakeLLM()
    runtime = AliyaRuntime(
        control=control,
        llm=llm,
        config=AgentAliyaSettings(
            persona=AgentAliyaPersonaSettings(
                source=str(base),
                includes=[str(extra)],
            ),
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
        ),
    )
    await runtime.start()
    try:
        control.inbound_queue.put_nowait(make_envelope("m1"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        system = llm.system_text
        assert "基础人格" in system
        assert "附加人格" in system
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_due_intent_wakes_proactive_turn(tmp_path: Path) -> None:
    """到期的跟进意图要绕过常规时间门控，主动排一个回合。"""
    store = MemoryStore(tmp_path)
    assert store.add_intent("问她面试怎么样", due_at=datetime.now(UTC) - timedelta(minutes=1))
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    await runtime._tick_once()
    assert runtime._proactive_planned.count == 1
    turn = runtime._proactive_planned.items[0]
    assert "问她面试怎么样" in turn.user_text
    # 触发时不删除，等回合正常结束后再结算；否则取消或失败会丢掉跟进。
    assert [item.text for item in store.load_intents()] == ["问她面试怎么样"]
    runtime._settle_intent(turn)
    assert store.load_intents() == []


@pytest.mark.asyncio
async def test_canceled_intent_turn_is_rescheduled(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    assert store.add_intent("问她面试", due_at=datetime.now(UTC) - timedelta(minutes=1))
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    await runtime._tick_once()
    turn = runtime._proactive_planned.items[0]
    runtime._proactive_planned.cancel_all("测试")
    assert turn.canceled is True
    runtime._retry_intent(turn)
    intents = store.load_intents()
    assert [item.text for item in intents] == ["问她面试"]
    assert intents[0].due_at > datetime.now(UTC)


class RejectingControl(FakeControl):
    """主动通道一直拒绝：用来验证冷却而不是每个 tick 重试。"""

    @override
    async def send_proactive(self, text: str) -> ProactiveReceipt:
        return ProactiveReceipt(accepted=False, reason="too_frequent")


@pytest.mark.asyncio
async def test_proactive_turn_without_message_cools_down(tmp_path: Path) -> None:
    """主动回合跑完却没说：记一次空转，下一轮巡检不再立刻重开。"""
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(content=""),
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        turn = TurnContext(
            user_text="（现在没有人说话。）",
            session_id="s1",
            proactive=True,
            origin="proactive",
        )
        runtime._bind_turn(turn)
        runtime._queue.put_nowait(turn)
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)

        assert control.proactive == []
        decision = runtime._initiative.allows(now=datetime.now(UTC), presence=None, link="up")
        assert decision.reason == "cooldown_silence"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_rejected_proactive_message_cools_down(tmp_path: Path) -> None:
    """通道拒绝后进入冷却，模型不会在下一轮被叫起来重复同一句话。"""
    control = RejectingControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(content="嗯。"),
        config=make_config(tmp_path),
    )
    await runtime.start()
    try:
        turn = TurnContext(
            user_text="（现在没有人说话。）",
            session_id="s1",
            proactive=True,
            origin="proactive",
            initiative_reason="睡不着",
        )
        runtime._bind_turn(turn)
        runtime._queue.put_nowait(turn)
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)

        decision = runtime._initiative.allows(now=datetime.now(UTC), presence=None, link="up")
        assert decision.reason == "cooldown_rejected"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_proactive_prompt_includes_concrete_material(tmp_path: Path) -> None:
    """开口理由不能只有一个抽象条件，要带上是哪件事。"""
    MemoryStore(tmp_path).save_open_topics(["上次没说完的排障"])
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            initiative=AgentAliyaInitiativeSettings(
                min_gap_seconds=0,
                prefer_when=["有未收尾的话题且间隔超过 6 小时"],
            ),
        ),
    )
    runtime._last_user_at = datetime.now(UTC) - timedelta(hours=7)

    await runtime._tick_once()

    turn = runtime._proactive_planned.items[0]
    assert "具体是：上次没说完的排障" in turn.user_text


@pytest.mark.asyncio
async def test_preference_threshold_below_long_gap_still_fires(tmp_path: Path) -> None:
    """条件里写 1 小时就该在 1 小时后生效，不能被 2 小时的长安静兜底挡住。"""
    MemoryStore(tmp_path).save_open_topics(["上次没说完的排障"])
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            initiative=AgentAliyaInitiativeSettings(
                min_gap_seconds=0,
                prefer_when=["有未收尾的话题且间隔超过 1 小时"],
            ),
        ),
    )
    runtime._last_user_at = datetime.now(UTC) - timedelta(hours=1, minutes=30)

    await runtime._tick_once()

    assert runtime._proactive_planned.count == 1
    assert "上次没说完的排障" in runtime._proactive_planned.items[0].user_text


@pytest.mark.asyncio
async def test_multiple_messages_in_one_turn_count_once(tmp_path: Path) -> None:
    """一个主动回合连发几句，只算一次主动开口，不能把退避翻倍。"""
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    turn = TurnContext(
        user_text="（现在没有人说话。）",
        session_id="s1",
        proactive=True,
        origin="proactive",
    )
    runtime._bind_turn(turn)

    accepted = await runtime._send_for_turn(turn, "第一句")
    assert accepted is True
    accepted = await runtime._send_for_turn(turn, "第二句")
    assert accepted is True

    assert control.proactive == ["第一句", "第二句"]
    assert runtime._initiative.state().unanswered == 1


@pytest.mark.asyncio
async def test_proactive_respects_min_silence_after_user_speaks(tmp_path: Path) -> None:
    """用户刚说完话，理由再成立也不能立刻接一句。"""
    MemoryStore(tmp_path).save_open_topics(["没说完的排障"])
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            initiative=AgentAliyaInitiativeSettings(
                min_gap_seconds=0,
                min_silence_seconds=600,
                prefer_when=["有未收尾的话题且间隔超过 0 小时"],
            ),
        ),
    )
    runtime._last_user_at = datetime.now(UTC) - timedelta(seconds=30)

    await runtime._tick_once()
    assert runtime._proactive_planned.count == 0

    runtime._last_user_at = datetime.now(UTC) - timedelta(minutes=11)
    await runtime._tick_once()
    assert runtime._proactive_planned.count == 1


@pytest.mark.asyncio
async def test_proactive_prompt_recalls_unanswered_history(tmp_path: Path) -> None:
    """她已经找过对方几次、上次为什么开口，要让她自己在上下文里看到。"""
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path)),
            initiative=AgentAliyaInitiativeSettings(
                min_gap_seconds=0,
                default_action="speak",
            ),
        ),
    )
    start = datetime.now(UTC)
    runtime._initiative.record_proactive(start, reason="睡不着")
    runtime._initiative.record_proactive(start, reason="睡不着")

    await runtime._tick_once()

    turn = runtime._proactive_planned.items[0]
    assert "已经主动找过对方 2 次" in turn.user_text
    assert "睡不着" in turn.user_text


@pytest.mark.asyncio
async def test_cancel_followup_removes_intent(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    assert store.add_intent("问她面试", due_at=datetime.now(UTC) + timedelta(hours=1))
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    assert await runtime.cancel_followup("面试") == "已经取消了"
    assert store.load_intents() == []


@pytest.mark.asyncio
async def test_canceled_intent_does_not_revive_after_explicit_cancel(tmp_path: Path) -> None:
    """用户已取消的跟进，不能因为回合被取消又被重排回来。"""
    store = MemoryStore(tmp_path)
    assert store.add_intent("问她面试", due_at=datetime.now(UTC) - timedelta(minutes=1))
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    await runtime._tick_once()
    turn = runtime._proactive_planned.items[0]
    assert store.cancel_intent("面试") is True
    runtime._retry_intent(turn)
    assert store.load_intents() == []


@pytest.mark.asyncio
async def test_defer_silences_current_proactive_turn(tmp_path: Path) -> None:
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    turn = TurnContext(user_text="", proactive=True, origin="proactive")
    runtime._current_turn = turn
    result = await runtime.defer(30, "她在忙")
    assert turn.silent is True
    assert "30 分钟" in result
    assert runtime._defer_until is not None


@pytest.mark.asyncio
async def test_defer_in_user_turn_does_not_silence(tmp_path: Path) -> None:
    """用户还在等回复：延后主动开口不能把这一轮变成静默。"""
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    turn = TurnContext(user_text="梦", origin="user")
    runtime._current_turn = turn
    _ = await runtime.defer(30, "对方要忙")
    assert turn.silent is False
    assert runtime._defer_until is not None


@pytest.mark.asyncio
async def test_check_memory_lists_sections(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    store.save_anchors(["风信子"])
    store.save_open_topics(["海边的约定"])
    assert store.add_intent("问她面试", due_at=datetime.now(UTC) + timedelta(hours=1))
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    text = await runtime.check_memory()
    assert "锚点：风信子" in text
    assert "未收尾：海边的约定" in text
    assert "待跟进：" in text


@pytest.mark.asyncio
async def test_plan_followup_persists_intent(tmp_path: Path) -> None:
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    result = await runtime.plan_followup("问她面试", 30)
    assert "记下了" in result
    intents = MemoryStore(tmp_path).load_intents()
    assert [item.text for item in intents] == ["问她面试"]


@pytest.mark.asyncio
async def test_resolve_topic_removes_open_topic(tmp_path: Path) -> None:
    MemoryStore(tmp_path).save_open_topics(["海边的约定"])
    runtime = AliyaRuntime(
        control=FakeControl(),
        llm=FakeLLM(),
        config=make_config(tmp_path),
    )
    assert await runtime.resolve_topic("海边") == "已经收尾了"
    assert MemoryStore(tmp_path).load_open_topics() == []


@pytest.mark.asyncio
async def test_memory_disabled_skips_long_term_storage(tmp_path: Path) -> None:
    control = FakeControl()
    runtime = AliyaRuntime(
        control=control,
        llm=FakeLLM(),
        config=AgentAliyaSettings(
            memory=AgentAliyaMemorySettings(dir=str(tmp_path), enabled=False),
        ),
    )
    await runtime.start()
    try:
        assert await runtime.remember("她喜欢风信子", "anchor") == "这件事先不记"
        control.inbound_queue.put_nowait(make_envelope("m1"))
        await asyncio.wait_for(runtime.wait_idle(), timeout=2)
        assert not (tmp_path / "turns.jsonl").exists()
        assert runtime._compose_memory("摘要") == "摘要"
    finally:
        await runtime.stop()


def test_主动回合按时段给出当下由头() -> None:
    """主动回合要有一件具体的事可开口，不能每次都只会问「在吗」。"""
    assert "数星星" in _moment_text(datetime(2026, 11, 26, 2, 0, tzinfo=UTC))
    assert "整理样本" in _moment_text(datetime(2026, 11, 26, 7, 0, tzinfo=UTC))
    assert "甜的" in _moment_text(datetime(2026, 11, 26, 12, 0, tzinfo=UTC))
    assert "修东西" in _moment_text(datetime(2026, 11, 26, 15, 0, tzinfo=UTC))


NOW = datetime(2026, 11, 28, 14, 0, tzinfo=UTC)


def runtime_with_world(view: WorldInference) -> AliyaRuntime:
    runtime = AliyaRuntime(
        control=cast("ControlPort", cast("object", None)),
        llm=cast("LLMService", cast("object", None)),
        config=AgentAliyaSettings(),
    )
    runtime._control_state.world = view
    return runtime


def test_world_text_包含自我视角() -> None:
    runtime = runtime_with_world(
        WorldInference.model_validate(
            {
                "inference_id": "i1",
                "generated_at": NOW,
                "snapshot": "她正在动力室",
                "hypotheses": [{"statement": "信号差", "confidence": 0.9, "basis": "无信号"}],
                "self_view": {
                    "situation": "联系不上",
                    "suggested_next": "move",
                    "reason": "该去有信号的地方",
                },
            }
        )
    )
    text = runtime._world_text()
    assert text is not None and "联系不上" in text
    # NOW 是几天前，提示词必须标明这是旧判断
    assert "可能已经过时" in text


def test_world_action_读取行动选择() -> None:
    runtime = runtime_with_world(
        WorldInference.model_validate(
            {
                "inference_id": "i2",
                "generated_at": datetime.now(UTC),
                "snapshot": "x",
                "hypotheses": [{"statement": "y", "confidence": 0.9, "basis": "z"}],
                "action_choice": {
                    "action": "act",
                    "target": "galley",
                    "total_efe": 0.7,
                    "rationale": "去有信号的地方",
                },
            }
        )
    )
    assert runtime._world_action() == "move"
    assert runtime._world_action_target() == "galley"


def test_world_action_过期不再驱动生活层() -> None:
    runtime = runtime_with_world(
        WorldInference.model_validate(
            {
                "inference_id": "i3",
                "generated_at": NOW,
                "snapshot": "x",
                "hypotheses": [{"statement": "y", "confidence": 0.9, "basis": "z"}],
                "action_choice": {"action": "act", "target": "galley"},
            }
        )
    )
    assert runtime._world_action() is None
    assert runtime._world_action_target() is None


def test_world_action_被门控时不驱动生活层() -> None:
    runtime = runtime_with_world(
        WorldInference.model_validate(
            {
                "inference_id": "i4",
                "generated_at": datetime.now(UTC),
                "snapshot": "x",
                "hypotheses": [{"statement": "y", "confidence": 0.9, "basis": "z"}],
                "action_choice": {"action": "observe", "gated": True, "target": "galley"},
            }
        )
    )
    assert runtime._world_action() is None
    assert runtime._world_action_target() is None


class _OutcomeReporter:
    """只记录回写内容，不碰真实控制面。"""

    def __init__(self) -> None:
        self.reports: list[WorldOutcomeReport] = []

    async def report_world_outcome(self, report: WorldOutcomeReport) -> None:
        self.reports.append(report)


def _runtime_with_choice(origin_action: str) -> AliyaRuntime:
    return runtime_with_world(
        WorldInference.model_validate(
            {
                "inference_id": "i5",
                "generated_at": datetime.now(UTC),
                "snapshot": "x",
                "hypotheses": [{"statement": "y", "confidence": 0.9, "basis": "z"}],
                "action_choice": {"action": origin_action},
            }
        )
    )


async def test_主动回合回写世界行动() -> None:
    runtime = _runtime_with_choice("check_in")
    reporter = _OutcomeReporter()
    runtime._control = cast("ControlPort", cast("object", reporter))

    await runtime._report_world_outcome(TurnContext(sent=True, origin="proactive"))

    assert len(reporter.reports) == 1
    assert reporter.reports[0].inference_id == "i5"
    assert reporter.reports[0].action == "check_in"


async def test_回写使用实际投递时刻() -> None:
    runtime = _runtime_with_choice("check_in")
    reporter = _OutcomeReporter()
    runtime._control = cast("ControlPort", cast("object", reporter))
    turn = TurnContext(sent=True, origin="proactive", sent_at=NOW)
    runtime._bind_turn(turn)

    await runtime._report_world_outcome(turn)

    assert reporter.reports[0].sent_at == NOW


async def test_回写使用回合开始时的世界快照() -> None:
    runtime = _runtime_with_choice("check_in")
    reporter = _OutcomeReporter()
    runtime._control = cast("ControlPort", cast("object", reporter))
    turn = TurnContext(sent=True, origin="proactive")
    runtime._bind_turn(turn)

    # 回合中途推演更新成另一个建议，不应改变这一回合的归因
    runtime._control_state.world = WorldInference.model_validate(
        {
            "inference_id": "i7",
            "generated_at": datetime.now(UTC),
            "snapshot": "x",
            "hypotheses": [{"statement": "y", "confidence": 0.9, "basis": "z"}],
            "action_choice": {"action": "notify"},
        }
    )
    await runtime._report_world_outcome(turn)

    assert reporter.reports[0].inference_id == "i5"
    assert reporter.reports[0].action == "check_in"


async def test_观察类建议不回写世界行动() -> None:
    runtime = _runtime_with_choice("observe")
    reporter = _OutcomeReporter()
    runtime._control = cast("ControlPort", cast("object", reporter))
    turn = TurnContext(sent=True, origin="proactive")
    runtime._bind_turn(turn)

    await runtime._report_world_outcome(turn)

    assert reporter.reports == []


async def test_过期建议不绑定也不回写() -> None:
    runtime = runtime_with_world(
        WorldInference.model_validate(
            {
                "inference_id": "i8",
                "generated_at": NOW,
                "snapshot": "x",
                "hypotheses": [{"statement": "y", "confidence": 0.9, "basis": "z"}],
                "action_choice": {"action": "check_in"},
            }
        )
    )
    reporter = _OutcomeReporter()
    runtime._control = cast("ControlPort", cast("object", reporter))
    turn = TurnContext(sent=True, origin="proactive")

    runtime._bind_turn(turn)
    await runtime._report_world_outcome(turn)

    assert turn.world_inference_id == ""
    assert reporter.reports == []


async def test_用户回合与未发送不回写世界行动() -> None:
    runtime = _runtime_with_choice("notify")
    reporter = _OutcomeReporter()
    runtime._control = cast("ControlPort", cast("object", reporter))

    await runtime._report_world_outcome(TurnContext(sent=True, origin="user"))
    await runtime._report_world_outcome(TurnContext(sent=False, origin="proactive"))

    assert reporter.reports == []


async def test_门控建议不被回写() -> None:
    runtime = runtime_with_world(
        WorldInference.model_validate(
            {
                "inference_id": "i6",
                "generated_at": datetime.now(UTC),
                "snapshot": "x",
                "hypotheses": [{"statement": "y", "confidence": 0.9, "basis": "z"}],
                "action_choice": {"action": "observe", "gated": True},
            }
        )
    )
    reporter = _OutcomeReporter()
    runtime._control = cast("ControlPort", cast("object", reporter))

    await runtime._report_world_outcome(TurnContext(sent=True, origin="proactive"))

    assert reporter.reports == []


async def test_说话节流不拦做事(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.initiative.enabled = False
    runtime = AliyaRuntime(control=FakeControl(), llm=FakeLLM(), config=config)
    called: list[bool] = []

    async def fake_tick_life(now: object) -> None:
        called.append(True)

    runtime._tick_life = fake_tick_life  # type: ignore[method-assign]
    await runtime._tick_once()
    assert called == [True]


def test_world_text_像人一样说话() -> None:
    runtime = runtime_with_world(
        WorldInference.model_validate(
            {
                "inference_id": "i2",
                "generated_at": NOW,
                "snapshot": "夜挺深了，你还在修阀门",
                "hypotheses": [
                    {"statement": "他大概已经睡了", "confidence": 0.7, "basis": "这个点没动静"}
                ],
                "action_windows": [
                    {
                        "window": "等天亮",
                        "suggestion": "再发一句轻松的",
                        "rationale": "别吵醒他",
                        "kind": "check_in",
                    }
                ],
                "self_view": {"situation": "手上的活还没完", "reason": "阀门还没拧紧"},
            }
        )
    )
    text = runtime._world_text()
    assert text is not None
    assert "你心里大概在想：他大概已经睡了" in text
    assert "要是想做点什么：等天亮 再发一句轻松的" in text
    assert "（因为阀门还没拧紧）" in text
