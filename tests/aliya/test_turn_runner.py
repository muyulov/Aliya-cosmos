from datetime import UTC, datetime

import pytest

from agent.aliya.prompt.builder import PromptBuilder
from agent.aliya.turn.context import TurnContext
from agent.aliya.turn.runner import TurnRunner
from agent.aliya.turn.tools import build_tools
from core.config.settings import AgentAliyaSettings
from core.llm import AssistantReply, ToolCall


class FakeRuntime:
    def __init__(self) -> None:
        self.delivered: list[str] = []
        #: 失败提示走 system 通道，和 Aliya 的正常回复分开记录
        self.notices: list[str] = []
        #: 模拟 AliyaRuntime 的 _current_turn：工具发送后同步回合的 sent 状态
        self.turn: TurnContext | None = None

    def now(self) -> datetime:
        return datetime(2026, 11, 26, 21, 5, tzinfo=UTC)

    async def send(self, text: str) -> None:
        self.delivered.append(text)
        if self.turn is not None:
            self.turn.sent = True
            self.turn.replies.append(text)

    async def send_system(self, text: str) -> None:
        self.notices.append(text)

    async def describe_desktop(self) -> str:
        return "桌面"

    async def dispatch(self, task_text: str, **_kwargs: object) -> str:
        return f"已派：{task_text}"

    async def task_status(self, task_id: str | None = None) -> str:
        _ = task_id  # 协议参数名必须保留，用占位赋值消除未使用告警
        return "进行中"

    async def cancel(self, task_id: str) -> str:
        return f"已取消：{task_id}"

    async def retry(self, task_id: str) -> str:
        return f"已重试：{task_id}"

    async def refresh_world(self) -> str:
        return "夜里"

    async def remember(self, note: str, kind: str) -> str:
        _ = note, kind  # 协议参数名必须保留，用占位赋值消除未使用告警
        return "记住了"

    async def check_memory(self, scope: str | None = None) -> str:
        _ = scope
        return "锚点：风信子"

    async def resolve_topic(self, topic: str) -> str:
        return f"已经收尾了：{topic}"

    async def plan_followup(self, text: str, after_minutes: int) -> str:
        return f"记下了：{text}（{after_minutes} 分钟后）"

    async def cancel_followup(self, text: str) -> str:
        return f"已经取消了：{text}"

    async def defer(self, minutes: int, reason: str = "") -> str:
        _ = reason
        return f"延后 {minutes} 分钟"


class FakeLLM:
    def __init__(self) -> None:
        self.replies: list[AssistantReply] = []
        self.calls: int = 0

    async def chat_tools(self, _messages: object, _tools: object) -> AssistantReply:
        self.calls += 1
        return self.replies.pop(0)


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime()


def make_runner(llm: FakeLLM, runtime: FakeRuntime) -> TurnRunner:
    return TurnRunner(
        llm=llm,  # pyright: ignore[reportArgumentType]
        tools=build_tools(runtime),  # type: ignore[arg-type]
        builder=PromptBuilder(persona="人格", charter="准则", tools=[]),
        config=AgentAliyaSettings(),
    )


@pytest.mark.asyncio
async def test_tool_loop_then_send(runtime: FakeRuntime) -> None:
    llm = FakeLLM()
    llm.replies = [
        AssistantReply(
            content=None,
            tool_calls=(ToolCall(id="1", name="send_message", arguments='{"text":"在吗"}'),),
        ),
        AssistantReply(content=None, tool_calls=()),
    ]
    runner = make_runner(llm, runtime)
    turn = TurnContext(user_text="在吗", sender=runtime.send)
    runtime.turn = turn
    await runner.run(turn=turn)
    assert runtime.delivered == ["在吗"]


@pytest.mark.asyncio
async def test_max_rounds_fallback(runtime: FakeRuntime) -> None:
    """轮数用尽且收尾回合也没产出正文时，发系统提示。"""
    llm = FakeLLM()
    llm.replies = [
        AssistantReply(
            content=None,
            tool_calls=(ToolCall(id=str(i), name="see_desktop", arguments="{}"),),
        )
        for i in range(10)
    ]
    runner = make_runner(llm, runtime)
    turn = TurnContext(user_text="在吗", sender=runtime.send, system_sender=runtime.send_system)
    await runner.run(turn=turn)
    assert runtime.delivered == []
    assert runtime.notices == [AgentAliyaSettings().reply.fallback_text]
    # 工具轮数 + 收尾回合
    assert llm.calls == AgentAliyaSettings().reply.max_rounds + 1


@pytest.mark.asyncio
async def test_max_rounds_wrapup_sends_summary(runtime: FakeRuntime) -> None:
    """收尾回合拿到正文时直接发给用户，而不是降级提示。"""
    llm = FakeLLM()
    llm.replies = [
        AssistantReply(
            content=None,
            tool_calls=(ToolCall(id=str(i), name="see_desktop", arguments="{}"),),
        )
        for i in range(6)
    ]
    llm.replies.append(AssistantReply(content="平板看过了，暂时没动静。", tool_calls=()))
    runner = make_runner(llm, runtime)
    turn = TurnContext(user_text="在吗", sender=runtime.send, system_sender=runtime.send_system)
    await runner.run(turn=turn)
    assert runtime.delivered == ["平板看过了，暂时没动静。"]
    assert runtime.notices == []


@pytest.mark.asyncio
async def test_empty_reply_falls_back(runtime: FakeRuntime) -> None:
    """空回复先补写重试一次，仍为空才发系统提示。"""
    llm = FakeLLM()
    llm.replies = [
        AssistantReply(content=None, tool_calls=()),
        AssistantReply(content=None, tool_calls=()),
    ]
    runner = make_runner(llm, runtime)
    turn = TurnContext(user_text="在吗", sender=runtime.send, system_sender=runtime.send_system)
    runtime.turn = turn
    await runner.run(turn=turn)
    assert runtime.delivered == []
    assert runtime.notices == [AgentAliyaSettings().reply.fallback_text]
    assert turn.sent is False
    assert llm.calls == 2


@pytest.mark.asyncio
async def test_empty_reply_retries_then_sends(runtime: FakeRuntime) -> None:
    """第一次空回复补写重试后拿到正文：正常发送，不给系统提示。"""
    llm = FakeLLM()
    llm.replies = [
        AssistantReply(content=None, tool_calls=()),
        AssistantReply(content="刚走神了，在的。", tool_calls=()),
    ]
    runner = make_runner(llm, runtime)
    turn = TurnContext(user_text="在吗", sender=runtime.send, system_sender=runtime.send_system)
    runtime.turn = turn
    await runner.run(turn=turn)
    assert runtime.delivered == ["刚走神了，在的。"]
    assert runtime.notices == []
    assert turn.sent is True
    assert llm.calls == 2


@pytest.mark.asyncio
async def test_rejected_reply_falls_back(runtime: FakeRuntime) -> None:
    """正文被出站检查拦下时，用户不能什么都收不到。"""

    async def reject(_text: str) -> bool:
        return False

    llm = FakeLLM()
    llm.replies = [AssistantReply(content="在。", tool_calls=())]
    runner = make_runner(llm, runtime)
    turn = TurnContext(user_text="在吗", sender=reject, system_sender=runtime.send_system)
    await runner.run(turn=turn)
    assert runtime.delivered == []
    assert runtime.notices == [AgentAliyaSettings().reply.fallback_text]
    assert turn.sent is False


@pytest.mark.asyncio
async def test_silent_turn_skips_fallback(runtime: FakeRuntime) -> None:
    """主动回合已决定不开口时，空回复不能再补一条提示。"""
    llm = FakeLLM()
    llm.replies = [AssistantReply(content=None, tool_calls=())]
    runner = make_runner(llm, runtime)
    turn = TurnContext(
        user_text="",
        sender=runtime.send,
        system_sender=runtime.send_system,
        proactive=True,
        origin="proactive",
        silent=True,
    )
    runtime.turn = turn
    await runner.run(turn=turn)
    assert runtime.delivered == []
    assert runtime.notices == []


@pytest.mark.asyncio
async def test_proactive_empty_reply_skips_fallback(runtime: FakeRuntime) -> None:
    """主动回合失败就直接放弃，不能借系统提示向用户补一条。"""
    llm = FakeLLM()
    llm.replies = [AssistantReply(content=None, tool_calls=())]
    runner = make_runner(llm, runtime)
    turn = TurnContext(
        user_text="",
        sender=runtime.send,
        system_sender=runtime.send_system,
        proactive=True,
        origin="proactive",
    )
    runtime.turn = turn
    await runner.run(turn=turn)
    assert runtime.delivered == []
    assert runtime.notices == []
