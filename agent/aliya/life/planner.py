"""低频规划：一次结构化调用产出 1-3 个活动；失败走零 LLM 兜底池。"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime
from typing import ClassVar, Literal

from loguru import logger
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent.aliya.life.models import PendingActivity
from agent.aliya.life.routine import describe_rhythm, in_sleep_window, rhythm_for
from agent.aliya.life.ship import ShipAdapter
from agent.aliya.life.voyage import VOYAGE_LABELS
from agent.cosmos.contracts.ship import PLANNER_REACHABLE_MINUTES, ShipPlace, ShipVoyage
from core.llm import LLMService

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

#: 契约允许的 kind / interruptibility 闭集；模型给出集合外的值时归一化，不让整批失败
_ALLOWED_KINDS: frozenset[str] = frozenset(
    {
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
    }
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
    "eat": "meal",
    "food": "meal",
    "breakfast": "meal",
    "lunch": "meal",
    "dinner": "meal",
    "wash": "hygiene",
    "shower": "hygiene",
    "bathe": "hygiene",
    "workout": "exercise",
    "train": "exercise",
    "sport": "exercise",
    "stretch": "exercise",
}

_ZONE_LABELS: dict[str, str] = {
    "command": "指挥区",
    "habitation": "居住区",
    "lab": "实验区",
    "engineering": "工程区",
    "utility": "保障区",
    "access": "出入区",
    "transit": "过道",
}
_NOISE_LABELS: dict[str, str] = {"quiet": "安静", "moderate": "一般", "loud": "吵闹"}
_SIGNAL_LABELS: dict[str, str] = {"strong": "强", "weak": "弱", "none": "无"}
_HAZARD_LABELS: dict[str, str] = {
    "none": "无",
    "noise": "很吵",
    "vacuum": "真空",
    "radiation": "辐射",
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


#: 零 LLM 兜底池：按活动类型给多组近义活动，按日期与舱室稳定轮换，避免天天同一句
_FALLBACK_BY_KIND: dict[str, tuple[tuple[str, int, str], ...]] = {
    "rest": (
        ("歇一会儿", 25, "把手里的事放一放，靠着坐一会儿"),
        ("靠着闭会儿眼", 20, "什么都不想，缓一会儿"),
        ("发会儿呆", 15, "看着舷窗外放空一下"),
    ),
    "read": (
        ("翻翻旧手册", 30, "随手翻到哪页算哪页"),
        ("看几页维修笔记", 30, "看到哪算哪，记不住也没关系"),
        ("翻翻以前记的观测", 25, "看两页，想起什么就记一笔"),
    ),
    "wander": (
        ("在舱里慢慢走两圈", 15, "活动一下肩颈"),
        ("伸个懒腰走一走", 10, "把坐僵的腿活动开"),
        ("沿着走廊晃一圈", 15, "看看各处有没有异常"),
    ),
    "observe": (
        ("把看到的记两笔", 20, "把刚才注意到的东西写下来"),
        ("盯着仪表看一会儿", 20, "把读数记下来，看看有没有偏差"),
        ("检查一圈有没有异常", 25, "不用修，先看看哪里不对"),
    ),
    "organize": (
        ("把东西归置一下", 25, "把散落的东西收回原位"),
        ("收拾工作台", 20, "把台面清出来，工具放回该在的地方"),
        ("清一清手边的杂物", 25, "没用的扔掉，有用的贴个标签"),
    ),
    "repair": (
        ("把手边的小毛病修一修", 35, "能修多少修多少，别硬拆"),
        ("把松了的螺丝紧一紧", 30, "顺手检查一下旁边的接头"),
        ("检查一下管线接头", 35, "看看有没有渗漏和松动"),
    ),
    "meal": (
        ("找点吃的", 25, "袋装食品注水加热"),
        ("弄点热乎的", 30, "翻翻食品柜，别只拿甜的"),
        ("热一袋即食的", 25, "吃完顺手把台面擦了"),
    ),
    "hygiene": (
        ("洗把脸", 15, "顺便换身衣服"),
        ("冲个澡", 25, "水会回收，别冲太久"),
        ("把头发重新扎一下", 10, "顺便洗把脸"),
    ),
    "exercise": (
        ("活动一下筋骨", 25, "拉伸一下，别练太猛"),
        ("拉会儿阻力带", 30, "做完记得收好"),
        ("踩几分钟功率车", 30, "出一身汗就收"),
    ),
    "social": (
        ("看看有没有新消息", 10, ""),
        ("翻翻平板上的留言", 10, ""),
    ),
}

#: 按时段的兜底偏好（只选当前舱室支持的）
_FALLBACK_BY_HOUR: dict[str, tuple[str, ...]] = {
    "morning": ("read", "observe", "organize", "repair", "rest", "wander"),
    "afternoon": ("repair", "observe", "organize", "read", "rest", "wander"),
    "evening": ("read", "rest", "observe", "organize", "wander"),
    "night": ("rest", "read", "wander"),
}


def _pick_fallback(
    kind: str, place: str, now: datetime, recent: list[str]
) -> tuple[str, int, str]:
    """按日期与舱室稳定轮换兜底活动，避开最近做过的标题。"""
    options = _FALLBACK_BY_KIND.get(kind) or (("找点事做", 20, ""),)
    # recent 里的行可能是「标题：备注」；只按冒号前的标题比对
    recent_titles = {line.split("：", 1)[0].strip() for line in recent if line.strip()}
    key = f"{now.date().isoformat()}:{place}:{kind}".encode()
    start = int.from_bytes(hashlib.blake2b(key, digest_size=4).digest(), "big") % len(options)
    for offset in range(len(options)):
        option = options[(start + offset) % len(options)]
        if option[0] not in recent_titles:
            return option
    return options[start]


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
        hours_since_meal: float | None = None,
        hours_since_hygiene: float | None = None,
        hours_since_exercise: float | None = None,
    ) -> list[PendingActivity]:
        # `now` 已是服务端时区（见 transport.now），不要再转 UTC，否则夜间档会错 8 小时
        night = in_sleep_window(now)
        low_mode = energy < self._rest_threshold or night
        if low_mode:
            return self._fallback(
                place,
                rest_only=True,
                now=now,
                energy=energy,
                hours_since_meal=hours_since_meal,
                hours_since_hygiene=hours_since_hygiene,
                recent=recent,
            )

        allowed = self._allowed_places(place)
        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": _system_prompt()},
            {
                "role": "user",
                "content": self._user_prompt(
                    place=place,
                    energy=energy,
                    now=now,
                    recent=recent,
                    hours_since_meal=hours_since_meal,
                    hours_since_hygiene=hours_since_hygiene,
                    hours_since_exercise=hours_since_exercise,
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
            return self._fallback(
                place,
                rest_only=low_mode,
                now=now,
                energy=energy,
                hours_since_meal=hours_since_meal,
                hours_since_hygiene=hours_since_hygiene,
                recent=recent,
            )

        accepted: list[PendingActivity] = []
        for item in result.activities:
            # 标题或地点为空说明这条没写完整，丢掉即可
            if not item.title or not item.place:
                continue
            # 只接受当前舱室或步行可达的舱室，避免规划出到不了的地方
            if item.place not in allowed:
                continue
            # 地点必须支持这类活动（meal 不能安排在动力室）
            if not self._adapter.supports(item.place, item.kind):
                continue
            # 刚吃过 / 刚洗过 / 刚练过，不再排同一类，避免模型连着安排三顿饭
            if not _need_cooldown_ok(
                item.kind,
                hours_since_meal=hours_since_meal,
                hours_since_hygiene=hours_since_hygiene,
                hours_since_exercise=hours_since_exercise,
            ):
                continue
            # 曲率航行期间全船通信中断，不能安排「看消息 / 通话」这类社交活动
            if self._adapter.voyage.status == "curvature" and item.kind == "social":
                continue
            # 今天不排锻炼的日子，不按模型即兴加练
            if item.kind == "exercise" and not rhythm_for(now.date()).exercise_day:
                continue
            if low_mode and item.kind not in {"rest", "wander"}:
                continue
            accepted.append(PendingActivity.model_validate(item.model_dump()))
        if not accepted:
            return self._fallback(
                place,
                rest_only=low_mode,
                now=now,
                energy=energy,
                hours_since_meal=hours_since_meal,
                hours_since_hygiene=hours_since_hygiene,
                recent=recent,
            )
        return accepted[:3]

    def _allowed_places(self, place: str) -> set[str]:
        allowed = {place}
        for nearby, _ in self._adapter.nearby(place, max_minutes=PLANNER_REACHABLE_MINUTES):
            allowed.add(nearby.id)
        return allowed

    def _user_prompt(
        self,
        *,
        place: str,
        energy: float,
        now: datetime,
        recent: list[str],
        hours_since_meal: float | None,
        hours_since_hygiene: float | None,
        hours_since_exercise: float | None,
    ) -> str:
        current = self._adapter.place(place)
        nearby = self._adapter.nearby(place, max_minutes=PLANNER_REACHABLE_MINUTES)
        lines = [
            f"现在：{now.strftime('%Y-%m-%d %H:%M')}（{_period_label(now.hour)}）",
            f"今天的作息：{describe_rhythm(now)}",
            f"所在：{self._describe(current, place)}",
            f"航行：{_voyage_text(self._adapter.voyage)}",
            f"精力：{energy:.2f}",
            "距上次吃饭："
            f"{_hours_label(hours_since_meal)}；距上次洗漱：{_hours_label(hours_since_hygiene)}；"
            f"距上次锻炼：{_hours_label(hours_since_exercise)}",
            f"最近做过：{'；'.join(recent[-10:]) or '无'}",
            f"这里适合：{_kinds_text(self._adapter, place)}",
            "可去地点（含步行分钟）：",
        ]
        for nearby_place, seconds in nearby:
            lines.append(
                f"- {self._describe(nearby_place, nearby_place.id)}；"
                f"步行 {max(1, round(seconds / 60))} 分钟；"
                f"适合 {_kinds_text(self._adapter, nearby_place.id)}；"
                f"可做的事（举例）：{'、'.join(nearby_place.activities) or '无'}"
            )
        lines.append(
            "只输出 activities 数组，每项含 title、place、kind、expected_minutes、"
            "interruptibility、output_hint。"
        )
        return "\n".join(lines)

    def _describe(self, place: ShipPlace | None, fallback: str) -> str:
        if place is None:
            return fallback
        hazard = (
            ""
            if place.hazard == "none"
            else f"，危险：{_HAZARD_LABELS.get(place.hazard, place.hazard)}"
        )
        return (
            f"{place.name}（{place.id}，{place.deck} 甲板，"
            f"{_ZONE_LABELS.get(place.zone, place.zone)}，"
            f"{_NOISE_LABELS.get(place.noise, place.noise)}，"
            f"信号{_SIGNAL_LABELS.get(place.signal, place.signal)}{hazard}）"
            f"；环境里可做（举例）：{'、'.join(place.activities) or '无'}"
        )

    def _fallback(
        self,
        place: str,
        *,
        rest_only: bool,
        now: datetime,
        energy: float,
        hours_since_meal: float | None,
        hours_since_hygiene: float | None,
        recent: list[str] | None = None,
    ) -> list[PendingActivity]:
        """零 LLM 兜底：只在当前舱室适合时留下；否则去最近的合适舱室。"""
        recent = recent or []
        if rest_only:
            if self._adapter.supports(place, "rest") and not self._adapter.is_transit(place):
                return [self._fallback_item("rest", place, now, recent)]
            target = self._nearest_supporting(place, "rest")
            if target is not None:
                return [
                    PendingActivity(
                        title=f"去{self._adapter.name_of(target)}歇一会儿",
                        place=target,
                        kind="rest",
                        expected_minutes=25,
                        interruptibility="high",
                    )
                ]
            return [self._fallback_item("rest", place, now, recent)]

        preferred: list[str] = []
        if (
            hours_since_meal is not None
            and hours_since_meal >= 4.5
            and self._adapter.supports(place, "meal")
        ):
            preferred.append("meal")
        if (
            hours_since_hygiene is not None
            and hours_since_hygiene >= 16
            and self._adapter.supports(place, "hygiene")
        ):
            preferred.append("hygiene")
        if energy < 0.45 and self._adapter.supports(place, "rest"):
            preferred.append("rest")
        for kind in _FALLBACK_BY_HOUR[_period_key(now.hour)]:
            if kind not in preferred and self._adapter.supports(place, kind):
                preferred.append(kind)
        if not preferred:
            target = self._nearest_any(place)
            if target is not None:
                return [
                    PendingActivity(
                        title=f"去{self._adapter.name_of(target)}看看",
                        place=target,
                        kind="observe",
                        expected_minutes=20,
                        interruptibility="high",
                    )
                ]
            return [self._fallback_item("rest", place, now, recent)]
        return [self._fallback_item(kind, place, now, recent) for kind in preferred[:3]]

    def _fallback_item(
        self,
        kind: str,
        place: str,
        now: datetime,
        recent: list[str],
    ) -> PendingActivity:
        title, minutes, hint = _pick_fallback(kind, place, now, recent)
        return PendingActivity(
            title=title,
            place=place,
            kind=kind,
            expected_minutes=minutes,
            interruptibility="high" if kind in {"rest", "wander"} else "medium",
            output_hint=hint,
        )

    def _nearest_supporting(self, place: str, kind: str) -> str | None:
        for nearby, _ in self._adapter.nearby(place, max_minutes=PLANNER_REACHABLE_MINUTES):
            if self._adapter.supports(nearby.id, kind):
                return nearby.id
        return None

    def _nearest_any(self, place: str) -> str | None:
        for nearby, _ in self._adapter.nearby(place, max_minutes=PLANNER_REACHABLE_MINUTES):
            if nearby.supports:
                return nearby.id
        return None


def _system_prompt() -> str:
    return (
        "你是 Aliya 自己心里那点盘算：接下来想做点什么、顺手做点什么。"
        "她独自在一艘叫海獭号的科考船上生活，船上没有别的船员。"
        "像人一样想：不用把时间排满，1-3 件就够，有时只有一件；累了就歇，"
        "没做完的事可以接着做；标题是她自己会冒出来的念头，不是任务清单；"
        "不必为了每天不一样而硬换花样。\n"
        "必须遵守：\n"
        "1. title 必须是她能对人说出口的一句话；place 只能从「可去地点」里选；"
        "kind 只能取 repair / observe / rest / wander / social / organize / read / "
        "meal / hygiene / exercise。\n"
        "2. 尊重舱室功能：每个地点后面列了它适合的类型，不要安排不支持的类型；"
        "地点后面的「可做的事」只是环境里的例子，不是固定清单；"
        "尽量写出具体、和最近不重复的活动，别每天都是同一件。\n"
        "3. 作息不是精确时刻表：以「今天的作息」为准，夜间（入睡到次日起床）"
        "只安排睡觉或安静的小事；"
        "饭点附近优先吃饭；今天排了锻炼才安排一次锻炼；不要连续做同一件事；"
        "不要在真空、辐射或很吵的舱室久留。\n"
        "4. 海獭号正在宇宙中飞行：没有码头、补给船、访客或其他船员，不要编造这些；"
        "曲率航行期间全船通信中断，不要安排看消息或通话，只做船上能做的事；"
        "航向、曲率与重力由她自己用 control_ship 决定，你只安排日常活动与维护，不要替她改航次。\n"
        "5. 时长符合常识：修东西 20–90 分钟，吃饭 20–30，洗漱 10–25，锻炼 25–45，"
        "阅读/整理 15–45；不要安排超过 3 小时的事。\n"
        "6. 只依据给定事实，不编造船员、访客或外部事件；不要安排派活或调度，不要写内部编号。\n"
        "7. 只输出 activities 数组，每项含 title、place、kind、expected_minutes、"
        "interruptibility（high / medium / low）、output_hint。"
    )


def _kinds_text(adapter: ShipAdapter, place: str) -> str:
    place_info = adapter.place(place)
    if place_info is None:
        return "无"
    if not place_info.supports:
        return "不限制"
    return "/".join(place_info.supports)


def _period_key(hour: int) -> str:
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "afternoon"
    if 18 <= hour < 23:
        return "evening"
    return "night"


def _period_label(hour: int) -> str:
    return {"morning": "上午", "afternoon": "下午", "evening": "傍晚", "night": "夜里"}[
        _period_key(hour)
    ]


def _need_cooldown_ok(
    kind: str,
    *,
    hours_since_meal: float | None,
    hours_since_hygiene: float | None,
    hours_since_exercise: float | None,
) -> bool:
    """生理类活动的冷却：没有记录时放行，有记录时按常识拦住刚做完又做。"""
    if kind == "meal":
        return hours_since_meal is None or hours_since_meal >= 2.5
    if kind == "hygiene":
        return hours_since_hygiene is None or hours_since_hygiene >= 8
    if kind == "exercise":
        return hours_since_exercise is None or hours_since_exercise >= 12
    return True


def _hours_label(value: float | None) -> str:
    return "没有记录" if value is None else f"约 {value:.1f} 小时"


def _voyage_text(voyage: ShipVoyage) -> str:
    label = VOYAGE_LABELS.get(voyage.status, voyage.status)
    parts = [label]
    if voyage.destination:
        parts.append(f"目的地 {voyage.destination}")
    if voyage.eta_hours is not None:
        parts.append(f"预计 {voyage.eta_hours:g} 小时后到达")
    parts.append(f"人造重力 {voyage.gravity:g}g")
    if voyage.note:
        parts.append(voyage.note)
    return "；".join(parts)
