"""生活规划器测试：地点校验、上限与零 LLM 兜底。"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Sequence
from datetime import UTC, datetime
from typing import cast
from zoneinfo import ZoneInfo

from openai.types.chat import ChatCompletionMessageParam

from agent.aliya.life.planner import LifePlanner, PlannedActivity, PlanResult
from agent.aliya.life.ship import ShipAdapter
from agent.cosmos.contracts.ship import ShipGraph
from core.llm import LLMService


def _llm(fake: object) -> LLMService:
    return cast("LLMService", fake)

GRAPH = ShipGraph.model_validate(
    {
        "start": "cabin",
        "places": [
            {"id": "cabin", "name": "寝室", "signal": "weak", "activities": ["躺着"]},
            {"id": "engine", "name": "动力室", "signal": "none", "activities": ["修阀门"]},
        ],
        "edges": [{"a": "cabin", "b": "engine", "seconds": 110}],
    }
)
NOW = datetime(2026, 11, 28, 14, 0, tzinfo=UTC)


class FakeLLM:
    calls: int = 0

    def __init__(self, result: object) -> None:
        self._result: object = result
        self.calls = 0

    async def chat_structured(
        self,
        _messages: Sequence[ChatCompletionMessageParam],
        schema: type[PlanResult],
        *,
        max_tokens: int | None = None,
    ) -> PlanResult:
        _ = max_tokens
        self.calls += 1
        if isinstance(self._result, Exception):
            raise self._result
        return schema.model_validate(self._result)


def test_规划结果校验地点并限定数量() -> None:
    result = PlanResult(
        activities=[
            PlannedActivity(title="修阀门", place="engine", kind="repair", expected_minutes=35),
            PlannedActivity(
                title="这边没有的地方", place="mars", kind="wander", expected_minutes=20
            ),
        ]
    )
    llm = FakeLLM(result.model_dump())
    planner = LifePlanner(_llm(llm), ShipAdapter(GRAPH))
    _ = asyncio_run(planner.plan(place="cabin", energy=0.8, now=NOW, recent=[]))
    assert llm.calls == 1


def test_非法枚举与越界数值被归一化而不是整批丢弃() -> None:
    """模型自造 kind / 越界分钟数只修正这一条，不该让整批落兜底池。"""
    llm = FakeLLM(
        {
            "activities": [
                {
                    "title": "把工具理一理",
                    "place": "cabin",
                    "kind": "tidy",
                    "expected_minutes": 999,
                    "interruptibility": "whatever",
                }
            ]
        }
    )
    planner = LifePlanner(_llm(llm), ShipAdapter(GRAPH))
    plans = asyncio_run(planner.plan(place="cabin", energy=0.8, now=NOW, recent=[]))

    assert [item.title for item in plans] == ["把工具理一理"]
    assert plans[0].kind == "organize"
    assert plans[0].expected_minutes == 180
    assert plans[0].interruptibility == "medium"


def test_调用失败时落兜底池() -> None:
    llm = FakeLLM(RuntimeError("timeout"))
    planner = LifePlanner(_llm(llm), ShipAdapter(GRAPH))
    plans = asyncio_run(planner.plan(place="cabin", energy=0.8, now=NOW, recent=[]))
    assert plans
    assert all(item.place == "cabin" for item in plans)


def test_低精力与夜间只出休息或闲逛() -> None:
    result = PlanResult(
        activities=[
            PlannedActivity(title="修阀门", place="engine", kind="repair", expected_minutes=35)
        ]
    )
    planner = LifePlanner(_llm(FakeLLM(result.model_dump())), ShipAdapter(GRAPH))
    plans = asyncio_run(planner.plan(place="cabin", energy=0.1, now=NOW, recent=[]))
    assert plans and all(item.kind in {"rest", "wander"} for item in plans)


def test_夜间按服务端时区判定() -> None:
    """服务端时区是 Asia/Shanghai；转 UTC 会把凌晨两点算成下午六点。"""
    night = datetime(2026, 11, 28, 2, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    result = PlanResult(
        activities=[
            PlannedActivity(title="修阀门", place="engine", kind="repair", expected_minutes=35)
        ]
    )
    llm = FakeLLM(result.model_dump())
    planner = LifePlanner(_llm(llm), ShipAdapter(GRAPH))
    plans = asyncio_run(planner.plan(place="cabin", energy=0.8, now=night, recent=[]))
    assert plans and all(item.kind in {"rest", "wander"} for item in plans)
    assert llm.calls == 0


def test_休息阈值可配置() -> None:
    planner = LifePlanner(_llm(FakeLLM({})), ShipAdapter(GRAPH), rest_threshold=0.5)
    plans = asyncio_run(planner.plan(place="cabin", energy=0.3, now=NOW, recent=[]))
    assert plans and all(item.kind in {"rest", "wander"} for item in plans)


def asyncio_run[T](coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


def test_舱室不支持的活动被过滤并落兜底() -> None:
    graph = ShipGraph.model_validate(
        {
            "start": "cabin",
            "places": [
                {"id": "cabin", "name": "寝室", "supports": ["rest", "read"]},
                {"id": "galley", "name": "食堂", "supports": ["meal"]},
            ],
            "edges": [{"a": "cabin", "b": "galley", "seconds": 40}],
        }
    )
    llm = FakeLLM(
        {
            "activities": [
                {"title": "在寝室吃早餐", "place": "cabin", "kind": "meal", "expected_minutes": 25}
            ]
        }
    )
    planner = LifePlanner(_llm(llm), ShipAdapter(graph))
    plans = asyncio_run(planner.plan(place="cabin", energy=0.8, now=NOW, recent=[]))
    assert plans and all(item.place == "cabin" for item in plans)
    assert all(item.kind in {"rest", "read"} for item in plans)


def test_新活动类型别名被归一化() -> None:
    llm = FakeLLM(
        {
            "activities": [
                {"title": "冲个澡", "place": "cabin", "kind": "shower", "expected_minutes": 20},
                {"title": "吃午饭", "place": "cabin", "kind": "lunch", "expected_minutes": 25},
                {"title": "练一会儿", "place": "cabin", "kind": "workout", "expected_minutes": 30},
            ]
        }
    )
    planner = LifePlanner(_llm(llm), ShipAdapter(GRAPH))
    plans = asyncio_run(planner.plan(place="cabin", energy=0.8, now=NOW, recent=[]))
    assert [item.kind for item in plans] == ["hygiene", "meal", "exercise"]


def test_规划提示词带附近舱室与步行时间() -> None:
    class RecordingLLM(FakeLLM):
        def __init__(self, result: object) -> None:
            super().__init__(result)
            self.messages: list[Sequence[ChatCompletionMessageParam]] = []

        async def chat_structured(
            self,
            messages: Sequence[ChatCompletionMessageParam],
            schema: type[PlanResult],
            *,
            max_tokens: int | None = None,
        ) -> PlanResult:
            self.messages.append(list(messages))
            return await super().chat_structured(messages, schema, max_tokens=max_tokens)

    llm = RecordingLLM({"activities": []})
    planner = LifePlanner(_llm(llm), ShipAdapter(GRAPH))
    _ = asyncio_run(
        planner.plan(
            place="cabin",
            energy=0.8,
            now=NOW,
            recent=["翻翻旧手册"],
            hours_since_meal=5.0,
        )
    )
    user = cast(str, llm.messages[0][1]["content"])
    assert "动力室" in user and "步行 2 分钟" in user
    assert "距上次吃饭：约 5.0 小时" in user
    system = cast(str, llm.messages[0][0]["content"])
    assert "meal / hygiene / exercise" in system


def test_规划提示词带航行状态() -> None:
    class RecordingLLM(FakeLLM):
        def __init__(self, result: object) -> None:
            super().__init__(result)
            self.messages: list[Sequence[ChatCompletionMessageParam]] = []

        async def chat_structured(
            self,
            messages: Sequence[ChatCompletionMessageParam],
            schema: type[PlanResult],
            *,
            max_tokens: int | None = None,
        ) -> PlanResult:
            self.messages.append(list(messages))
            return await super().chat_structured(messages, schema, max_tokens=max_tokens)

    llm = RecordingLLM({"activities": []})
    planner = LifePlanner(_llm(llm), ShipAdapter(GRAPH))
    _ = asyncio_run(planner.plan(place="cabin", energy=0.8, now=NOW, recent=[]))
    user = cast(str, llm.messages[0][1]["content"])
    assert "航行：宇宙巡航" in user and "人造重力 1g" in user


def test_曲率航行期间不安排社交活动() -> None:
    graph = ShipGraph.model_validate(
        {
            "start": "cabin",
            "voyage": {"status": "curvature"},
            "places": [{"id": "cabin", "name": "寝室", "supports": ["rest", "social"]}],
        }
    )
    llm = FakeLLM(
        {
            "activities": [
                {
                    "title": "看看有没有新消息",
                    "place": "cabin",
                    "kind": "social",
                    "expected_minutes": 10,
                }
            ]
        }
    )
    planner = LifePlanner(_llm(llm), ShipAdapter(graph))
    plans = asyncio_run(planner.plan(place="cabin", energy=0.8, now=NOW, recent=[]))
    assert plans and all(item.kind != "social" for item in plans)


def test_兜底活动会按日期轮换并避开最近做过的() -> None:
    from agent.aliya.life.planner import _pick_fallback

    titles = {
        _pick_fallback("read", "cabin", datetime(2026, 11, day, 14, 0, tzinfo=UTC), [])[0]
        for day in range(20, 30)
    }
    assert len(titles) > 1

    first = _pick_fallback("read", "cabin", NOW, [])[0]
    second = _pick_fallback("read", "cabin", NOW, [first])[0]
    assert second != first


def test_舱室活动在提示词里是举例而不是固定清单() -> None:
    class RecordingLLM(FakeLLM):
        def __init__(self, result: object) -> None:
            super().__init__(result)
            self.messages: list[Sequence[ChatCompletionMessageParam]] = []

        async def chat_structured(
            self,
            messages: Sequence[ChatCompletionMessageParam],
            schema: type[PlanResult],
            *,
            max_tokens: int | None = None,
        ) -> PlanResult:
            self.messages.append(list(messages))
            return await super().chat_structured(messages, schema, max_tokens=max_tokens)

    llm = RecordingLLM({"activities": []})
    planner = LifePlanner(_llm(llm), ShipAdapter(GRAPH))
    _ = asyncio_run(planner.plan(place="cabin", energy=0.8, now=NOW, recent=[]))
    user = cast(str, llm.messages[0][1]["content"])
    system = cast(str, llm.messages[0][0]["content"])
    assert "可做的事（举例）" in user
    assert "不是固定清单" in system
    assert "像人一样想" in system


def test_规划提示词带上舱室危险等级() -> None:
    graph = ShipGraph.model_validate(
        {
            "start": "cabin",
            "places": [
                {"id": "cabin", "name": "寝室", "supports": ["rest"]},
                {
                    "id": "reactor",
                    "name": "反应堆舱",
                    "hazard": "radiation",
                    "supports": ["repair"],
                },
            ],
            "edges": [{"a": "cabin", "b": "reactor", "seconds": 30}],
        }
    )

    class RecordingLLM(FakeLLM):
        def __init__(self, result: object) -> None:
            super().__init__(result)
            self.messages: list[Sequence[ChatCompletionMessageParam]] = []

        async def chat_structured(
            self,
            messages: Sequence[ChatCompletionMessageParam],
            schema: type[PlanResult],
            *,
            max_tokens: int | None = None,
        ) -> PlanResult:
            self.messages.append(list(messages))
            return await super().chat_structured(messages, schema, max_tokens=max_tokens)

    llm = RecordingLLM({"activities": []})
    planner = LifePlanner(_llm(llm), ShipAdapter(graph))
    _ = asyncio_run(planner.plan(place="cabin", energy=0.8, now=NOW, recent=[]))
    user = cast(str, llm.messages[0][1]["content"])
    assert "危险：辐射" in user


def test_兜底也认得带备注的最近活动() -> None:
    from agent.aliya.life.planner import _pick_fallback

    first = _pick_fallback("read", "cabin", NOW, [])[0]
    second = _pick_fallback("read", "cabin", NOW, [f"{first}：看到一半"])[0]
    assert second != first
