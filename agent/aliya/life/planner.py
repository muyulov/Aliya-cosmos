"""低频规划：一次结构化调用产出 1-3 个活动；失败走零 LLM 兜底池。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import ClassVar, Literal

from loguru import logger
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent.aliya.life.models import PendingActivity
from agent.aliya.life.ship import ShipAdapter
from core.llm import LLMService

ActivityKind = Literal["repair", "observe", "rest", "wander", "social", "organize", "read"]
Interruptibility = Literal["high", "medium", "low"]

#: 契约允许的 kind / interruptibility 闭集；模型给出集合外的值时归一化，不让整批失败
_ALLOWED_KINDS: frozenset[str] = frozenset(
    {"repair", "observe", "rest", "wander", "social", "organize", "read"}
)
_ALLOWED_INTERRUPTIBILITY: frozenset[str] = frozenset({"high", "medium", "low"})

#: 模型常用的近义词 → 契约里的 kind；认不出时落 observe
_KIND_ALIASES: dict[str, str] = {
    "fix": "repair",
    "maintain": "repair",
    "maintenance": "repair",
    "watch": "observe",
    "look": "observe",
    "monitor": "observe",
    "sleep": "rest",
    "relax": "rest",
    "nap": "rest",
    "idle": "rest",
    "walk": "wander",
    "explore": "wander",
    "stroll": "wander",
    "chat": "social",
    "talk": "social",
    "visit": "social",
    "tidy": "organize",
    "clean": "organize",
    "sort": "organize",
    "study": "read",
    "research": "read",
    "browse": "read",
}


class PlannedActivity(BaseModel):
    """规划器输出的一条活动。

    字段全部带默认值并做归一化：模型偶尔漏字段或自造枚举值，整批丢弃落兜底池
    的代价远大于把这一条修正掉。地点与标题为空的条目由 `plan` 过滤。
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    title: str = ""
    place: str = ""
    kind: str = "observe"
    expected_minutes: int = 30
    interruptibility: str = "medium"
    output_hint: str = ""

    @field_validator("kind", mode="before")
    @classmethod
    def _normalize_kind(cls, value: object) -> str:
        text = value.strip().lower() if isinstance(value, str) else ""
        if text in _ALLOWED_KINDS:
            return text
        return _KIND_ALIASES.get(text, "observe")

    @field_validator("interruptibility", mode="before")
    @classmethod
    def _normalize_interruptibility(cls, value: object) -> str:
        text = value.strip().lower() if isinstance(value, str) else ""
        return text if text in _ALLOWED_INTERRUPTIBILITY else "medium"

    @field_validator("expected_minutes", mode="before")
    @classmethod
    def _clamp_minutes(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 30
        return max(5, min(180, int(value)))


class PlanResult(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    activities: list[PlannedActivity] = Field(default_factory=list, max_length=3)


#: 零 LLM 兜底池：既省成本，也是「她累了」的语义表达；place 在 fallback 时补
FALLBACK_POOL: tuple[PendingActivity, ...] = (
    PendingActivity(title="躺一会儿", place="", kind="rest", expected_minutes=25),
    PendingActivity(title="翻翻旧手册", place="", kind="read", expected_minutes=30),
    PendingActivity(title="在舱里慢慢走两圈", place="", kind="wander", expected_minutes=15),
    PendingActivity(title="靠着舷窗发呆", place="", kind="rest", expected_minutes=20),
    PendingActivity(title="把工具重新摆一遍", place="", kind="organize", expected_minutes=30),
    PendingActivity(title="数一会儿星星", place="", kind="observe", expected_minutes=25),
)


class LifePlanner:
    """只负责「接下来做什么」；时间推进与落盘交给 LifeLoop。"""

    def __init__(
        self,
        llm: LLMService,
        adapter: ShipAdapter,
        *,
        rest_threshold: float = 0.25,
    ) -> None:
        self._llm: LLMService = llm
        self._adapter: ShipAdapter = adapter
        self._rest_threshold: float = rest_threshold

    async def plan(
        self,
        *,
        place: str,
        energy: float,
        now: datetime,
        recent: list[str],
    ) -> list[PendingActivity]:
        # `now` 已是服务端时区（见 transport.now），不要再转 UTC，否则夜间档会错 8 小时
        hour = now.hour
        night = hour >= 23 or hour < 5
        low_mode = energy < self._rest_threshold or night
        if low_mode:
            return self._fallback(place, rest_only=True)

        moment = now.strftime("%Y-%m-%d %H:%M")
        messages: list[ChatCompletionMessageParam] = [
            {
                "role": "system",
                "content": (
                    "你是生活规划器。给一个叫 Aliya 的人安排 1-3 件接下来能亲手做的事。"
                    "title 必须是她能对人说出口的一句话；place 只能从给定舱室里选；"
                    "不要安排派活或调度，不要写内部编号。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"现在：{moment}\n所在：{place}（{self._adapter.name_of(place)}）\n"
                    f"能做的提示：{'、'.join(self._adapter.activities_at(place)) or '无'}\n"
                    f"精力：{energy:.2f}\n最近做过：{'；'.join(recent[-10:]) or '无'}\n"
                    "只输出 activities 数组。"
                ),
            },
        ]
        try:
            result = await asyncio.wait_for(
                self._llm.chat_structured(messages, PlanResult, max_tokens=500),
                timeout=15,
            )
        except Exception as exc:
            logger.warning("生活规划失败，落兜底池", 错误类型=type(exc).__name__, 原因=str(exc))
            return self._fallback(place, rest_only=low_mode)

        accepted: list[PendingActivity] = []
        for item in result.activities:
            # 标题或地点为空说明这条没写完整，丢掉即可
            if not item.title or not item.place:
                continue
            # 只接受当前舱室或一步可达的舱室，避免规划出到不了的地方
            if item.place != place and item.place not in self._adapter.neighbors(place):
                continue
            if low_mode and item.kind not in {"rest", "wander"}:
                continue
            accepted.append(PendingActivity.model_validate(item.model_dump()))
        if not accepted:
            return self._fallback(place, rest_only=low_mode)
        return accepted[:3]

    def _fallback(self, place: str, *, rest_only: bool) -> list[PendingActivity]:
        pool = [
            item for item in FALLBACK_POOL if not rest_only or item.kind in {"rest", "wander"}
        ]
        return [item.model_copy(update={"place": place}) for item in pool[:3]]
