"""生活层数据契约；跨回合存活的状态只在这里定义。"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

ActivityKind = Literal[
    "repair",
    "observe",
    "rest",
    "wander",
    "social",
    "organize",
    "read",
    "meal",
    "hygiene",
    "exercise",
]
Interruptibility = Literal["high", "medium", "low"]


class Activity(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    #: 必须能直接说出口；这段话会进 prompt 与 AliyaContext
    title: str
    place: str
    kind: ActivityKind
    started_at: datetime
    expected_minutes: int = Field(default=30, gt=0)
    interruptibility: Interruptibility = "medium"
    output_hint: str = ""
    turn_done: bool = False
    interrupted_at: datetime | None = None
    #: 活动回合留下的结果短句；结束时写进活动流水，供日终反思使用
    notes: str = ""
    #: 被用户消息打断时暂停计时，等这一轮对话结束再恢复
    paused_at: datetime | None = None
    paused_seconds: float = Field(default=0.0, ge=0)

    def pause(self, now: datetime) -> None:
        if self.paused_at is None:
            self.paused_at = now

    def resume(self, now: datetime) -> None:
        if self.paused_at is None:
            return
        self.paused_seconds += max(0.0, (now - self.paused_at).total_seconds())
        self.paused_at = None

    def elapsed_seconds(self, now: datetime) -> float:
        """真正花在这件事上的时间：扣掉暂停时段，暂停中不再增长。"""
        used = (now - self.started_at).total_seconds() - self.paused_seconds
        if self.paused_at is not None:
            used -= max(0.0, (now - self.paused_at).total_seconds())
        return max(0.0, used)

    def minutes_left(self, now: datetime) -> int:
        """按叙事占用的预期时长算剩余分钟；暂停中不流逝，已超时返回 0。"""
        used = self.elapsed_seconds(now) / 60
        return max(0, round(self.expected_minutes - used))


class Move(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore", populate_by_name=True)

    from_: str = Field(alias="from")
    to: str
    departed_at: datetime
    arrive_at: datetime
    #: 完整路线（含起点与终点）；经过走廊时按节点推进当前位置
    route: list[str] = Field(default_factory=list)


class PendingActivity(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    title: str
    place: str
    kind: ActivityKind
    expected_minutes: int = Field(default=30, gt=0)
    interruptibility: Interruptibility = "medium"
    output_hint: str = ""


class ActivityState(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    version: int = 1
    #: 当前所在舱室；移动中不改，到达后才更新
    place: str = "cabin"
    energy: float = Field(default=0.8, ge=0, le=1)
    current: Activity | None = None
    moving: Move | None = None
    pending: list[PendingActivity] = Field(default_factory=list)
    #: 最近一次日终反思的日期（含失败尝试），跨进程持久化
    last_reflection_date: str | None = None
    #: 最近一次吃饭 / 洗漱 / 锻炼的结束时间；作息锚点据此判断是否到点
    last_meal_at: datetime | None = None
    last_hygiene_at: datetime | None = None
    last_exercise_at: datetime | None = None
    #: 活动结束后的收尾/过渡窗口；到点前不急着开始下一件事
    settle_until: datetime | None = None
    #: 刚结束的活动标题，用于过渡期的当下文案与记忆
    last_finished_title: str | None = None
    last_finished_at: datetime | None = None
    updated_at: datetime
