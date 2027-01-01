from datetime import UTC, datetime

import pytest

from agent.aliya.turn.tools import build_tools
from core.llm import ToolCall


class FakeRuntime:
    def __init__(self) -> None:
        self.delivered: list[str] = []
        self.remembered: list[tuple[str, str]] = []
        self.deferred: list[tuple[int, str]] = []

    def now(self) -> datetime:
        return datetime(2026, 11, 26, 21, 5, tzinfo=UTC)

    async def send(self, text: str) -> None:
        self.delivered.append(text)

    async def describe_desktop(self) -> str:
        return "桌面：翻译、检索"

    async def dispatch(
        self,
        task_text: str,
        *,
        agent_id: str | None = None,
        params: dict[str, object] | None = None,
        hint: str | None = None,
    ) -> str:
        _ = (agent_id, params, hint)  # 协议参数名必须保留
        return f"已派：{task_text}"

    async def task_status(self, task_id: str | None = None) -> str:
        return "进行中" if task_id is None else f"{task_id} 进行中"

    async def cancel(self, task_id: str) -> str:
        return f"已取消：{task_id}"

    async def retry(self, task_id: str) -> str:
        return f"已重试：{task_id}"

    async def refresh_world(self) -> str:
        return "夜里，海面很静"

    async def remember(self, note: str, kind: str) -> str:
        self.remembered.append((note, kind))
        return "记住了"

    async def check_memory(self, scope: str | None = None) -> str:
        _ = scope
        return "锚点：风信子"

    async def resolve_topic(self, topic: str) -> str:
        return f"已经收尾了：{topic}" if topic else "没找到"

    async def plan_followup(self, text: str, after_minutes: int) -> str:
        return f"记下了：{text}（{after_minutes} 分钟后）"

    async def cancel_followup(self, text: str) -> str:
        return f"已经取消了：{text}"

    async def defer(self, minutes: int, reason: str = "") -> str:
        self.deferred.append((minutes, reason))
        return f"延后 {minutes} 分钟"


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime()


@pytest.mark.asyncio
async def test_send_message_maps_to_deliver(runtime: FakeRuntime) -> None:
    registry = build_tools(runtime)  # type: ignore[arg-type]
    result = await registry.execute(
        ToolCall(id="1", name="send_message", arguments='{"text":"在吗"}')
    )
    assert "已发送" in result
    assert runtime.delivered == ["在吗"]


def test_normal_toolset_has_all_tools(runtime: FakeRuntime) -> None:
    registry = build_tools(runtime)  # type: ignore[arg-type]
    assert set(registry.names) == {
        "send_message",
        "see_desktop",
        "dispatch_task",
        "task_status",
        "cancel_task",
        "retry_task",
        "refresh_world",
        "current_time",
        "control_ship",
        "read_file",
        "calculate",
        "check_memory",
        "resolve_topic",
        "plan_followup",
        "cancel_followup",
        "mute_proactive",
        "defer_proactive",
        "remember",
    }


@pytest.mark.asyncio
async def test_mute_proactive_only_defers_future_turns(runtime: FakeRuntime) -> None:
    """用户回合里只延后之后的主动消息，不给模型「这轮不开口」的选项。"""
    registry = build_tools(runtime)  # type: ignore[arg-type]
    result = await registry.execute(
        ToolCall(id="3", name="mute_proactive", arguments='{"minutes":30}')
    )
    assert runtime.deferred == [(30, "对方要求暂时别主动打扰")]
    assert "30 分钟" in result


@pytest.mark.asyncio
async def test_remember_records_kind(runtime: FakeRuntime) -> None:
    registry = build_tools(runtime)  # type: ignore[arg-type]
    _ = await registry.execute(
        ToolCall(
            id="2",
            name="remember",
            arguments='{"note":"她说风信子开了","kind":"anchor"}',
        )
    )
    assert runtime.remembered == [("她说风信子开了", "anchor")]


@pytest.mark.asyncio
async def test_remember_rejects_unknown_kind(runtime: FakeRuntime) -> None:
    """kind 在工具层就该被枚举挡住，不能等到落盘时才兜底。"""
    registry = build_tools(runtime)  # type: ignore[arg-type]
    result = await registry.execute(
        ToolCall(id="3", name="remember", arguments='{"note":"随便记点什么","kind":"misc"}')
    )
    assert "参数校验失败" in result
    assert runtime.remembered == []


@pytest.mark.asyncio
async def test_control_ship_maps_arguments() -> None:
    class ShipRuntime:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, float | None, float | None]] = []

        async def control_ship(
            self,
            action: str,
            *,
            destination: str = "",
            eta_hours: float | None = None,
            gravity: float | None = None,
        ) -> str:
            self.calls.append((action, destination, eta_hours, gravity))
            return "已执行。"

    runtime = ShipRuntime()
    registry = build_tools(runtime)  # type: ignore[arg-type]
    result = await registry.execute(
        ToolCall(
            id="1",
            name="control_ship",
            arguments='{"action":"set_course","destination":"ESTANU","eta_hours":12}',
        )
    )
    assert "已执行" in result
    assert runtime.calls == [("set_course", "ESTANU", 12.0, None)]
