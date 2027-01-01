"""自主行动三层门控：配置 → 链路/状态 → 语义时间 → 最小间隔与冷却。"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from random import Random
from typing import cast

from agent.cosmos.contracts import LinkState, ReadablePresence
from core.config.settings import AgentAliyaInitiativeSettings

_HOURS = re.compile(r"(\d+(?:\.\d+)?)\s*(?:个)?小时")
_INSOMNIA_WORDS = ("失眠", "睡不着", "熬夜")
_OPEN_TOPIC_WORDS = ("未收尾", "没说完", "没说出口", "话题")
_REPAIR_WORDS = ("修好", "修完", "刚修", "被夸", "搞定")
_LATE_NIGHT_WORDS = ("深夜", "刷信息", "刷手机", "刷到")
_REPAIR_SIGNALS = ("修好", "修完", "搞定", "完成", "成功", "恢复")
_BROWSING_SIGNALS = ("刷", "信息", "新闻", "视频", "浏览", "动态")
#: 这些词只用于组句，不参与自定义条件的字面匹配。
_STOP_TERMS = {
    "对方",
    "现在",
    "可以",
    "说话",
    "超过",
    "小时",
    "间隔",
    "如果",
    "已经",
    "时候",
    "东西",
    "想被",
    "刷到",
}


@dataclass(frozen=True, slots=True)
class InitiativeDecision:
    should_speak: bool
    reason: str


@dataclass(frozen=True, slots=True)
class TimeSignals:
    """时间层可用的语义信号；文本均来自运行时已整理过的上下文。"""

    now: datetime
    last_user_at: datetime | None = None
    open_topics: Sequence[str] = ()
    world: str = ""
    desktop: str = ""
    presence: str = ""
    world_at: datetime | None = None
    desktop_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PreferenceDecision:
    matched: bool
    condition: str = ""
    reason: str = ""
    #: 这次开口的具体由头（话题原文、命中的线索句等）；空表示只有抽象条件。
    material: str = ""


@dataclass(frozen=True, slots=True)
class InitiativeState:
    """主动开口的近期记忆：只用于让她自己判断要不要再说，不参与通道节流。"""

    unanswered: int = 0
    last_reason: str = ""
    last_at: datetime | None = None


class PreferenceGate:
    """把自由文本 `prefer_when` 落到可解释的语义信号上。

    优先识别人设里已有的四类动机：失眠、未收尾话题、刚修好东西、深夜刷信息；
    未识别的自定义条件退化为与当前上下文的关键词匹配，避免配置了却永远不生效。
    """

    def __init__(self, conditions: Sequence[str]) -> None:
        self._conditions: list[str] = [item.strip() for item in conditions if item.strip()]

    @property
    def has_conditions(self) -> bool:
        """配了 `prefer_when` 时，开口时机完全交给语义条件，不再看长安静兜底。"""
        return bool(self._conditions)

    def match(self, signals: TimeSignals, *, avoid: str = "") -> PreferenceDecision:
        """按配置顺序找命中的动机；`avoid` 是上次用过的条件，用来轮换开头。"""
        if not self._conditions:
            # 没配置理由时不存在「命中」概念；调用方按 `has_conditions` 分流。
            return PreferenceDecision(False, reason="no_conditions")
        context = self._context(signals)
        gap_hours = _hours_since(signals.now, signals.last_user_at)
        hits: list[tuple[str, str, str]] = []
        for condition in self._conditions:
            hit = self._match_one(condition, context, gap_hours, signals)
            if hit is not None:
                hits.append((condition, hit[0], hit[1]))
        if not hits:
            return PreferenceDecision(False, reason="no_prefer_when")
        # 多个动机同时成立时，别每次都从同一个理由说起。
        for hit in hits:
            if not avoid or hit[0] != avoid:
                return PreferenceDecision(
                    matched=True, condition=hit[0], reason=hit[1], material=hit[2]
                )
        first = hits[0]
        return PreferenceDecision(
            matched=True, condition=first[0], reason=first[1], material=first[2]
        )

    def _match_one(
        self,
        condition: str,
        context: str,
        gap_hours: float,
        signals: TimeSignals,
    ) -> tuple[str, str] | None:
        recognized = False
        if _has_any(condition, _OPEN_TOPIC_WORDS):
            recognized = True
            threshold = _hours_from(condition, default=0.0)
            if signals.open_topics and gap_hours >= threshold:
                return "open_topic", _clip(signals.open_topics[-1])
        if _has_any(condition, _REPAIR_WORDS):
            recognized = True
            recent = _is_recent_context(signals.now, signals.world_at, signals.desktop_at)
            if recent and _has_any(context, _REPAIR_SIGNALS):
                return "repair", _line_with(context, _REPAIR_SIGNALS)
        if _has_any(condition, _INSOMNIA_WORDS):
            recognized = True
            threshold = _hours_from(condition, default=0.0)
            if gap_hours >= threshold and (
                _is_night(signals.now) or _has_any(context, _INSOMNIA_WORDS)
            ):
                material = _line_with(context, _INSOMNIA_WORDS) or "这个点还醒着"
                return "insomnia", material
        if _has_any(condition, _LATE_NIGHT_WORDS):
            recognized = True
            if _is_night(signals.now) and (
                _has_any(context, _BROWSING_SIGNALS) or "刷信息" in condition
            ):
                material = _line_with(context, _BROWSING_SIGNALS) or "深夜还在刷信息"
                return "late_night", material
        # 已识别为已知动机但信号不满足时，不再退化成字面匹配，避免“刚修好”这类词自证。
        if recognized:
            return None
        material = _lexical_hit(condition, context)
        if material is not None:
            return "lexical", material
        return None

    @staticmethod
    def _context(signals: TimeSignals) -> str:
        return "\n".join(
            item
            for item in (
                signals.world,
                signals.desktop,
                signals.presence,
                *signals.open_topics,
            )
            if item.strip()
        )


def _has_any(text: str, words: Sequence[str]) -> bool:
    return any(word in text for word in words)


def _hours_from(text: str, *, default: float) -> float:
    matched = _HOURS.search(text)
    return float(matched.group(1)) if matched is not None else default


def _hours_since(now: datetime, at: datetime | None) -> float:
    if at is None:
        return math.inf
    try:
        return max(0.0, (now - at).total_seconds() / 3600)
    except TypeError:
        return math.inf


def _is_recent_context(now: datetime, *ats: datetime | None, hours: float = 2.0) -> bool:
    """没有时间戳时以当前上下文为准；有旧时间戳才明确拒绝。"""
    timestamps = [at for at in ats if at is not None]
    return not timestamps or any(_hours_since(now, at) <= hours for at in timestamps)


def _is_night(now: datetime) -> bool:
    return now.hour >= 23 or now.hour < 5


def _lexical_hit(condition: str, context: str) -> str | None:
    """自定义条件的兜底：按字符二元组覆盖率判断语义接近，并返回命中的那一行。

    旧实现用 2–4 字滑窗，短片段先命中，「外面下雨了」会靠「面下」这种碎片
    误判。现在要求至少两个二元组命中且覆盖条件的一半，宁缺毋滥。
    """
    for word in cast("list[str]", re.findall(r"[A-Za-z]{3,}", condition)):
        if word.lower() in context.lower():
            return _line_with(context, (word,)) or _clip(word)
    for chunk in cast("list[str]", re.findall(r"[\u4e00-\u9fff]{2,}", condition)):
        grams = [
            chunk[index : index + 2]
            for index in range(len(chunk) - 1)
            if chunk[index : index + 2] not in _STOP_TERMS
        ]
        if not grams:
            continue
        hits = [gram for gram in grams if gram in context]
        if len(hits) >= 2 and len(hits) / len(grams) >= 0.5:
            return _line_with(context, (hits[0],)) or _clip(hits[0])
    return None


def _line_with(text: str, words: Sequence[str]) -> str:
    """取第一行包含任一关键词的上下文，作为「她想起的具体那件事」。"""
    for line in text.splitlines():
        if _has_any(line, words):
            return _clip(_clean_hint(line))
    return ""


_HINT_PREFIX = re.compile(
    r"^(?:可能（只是猜测）：|时机（仅供参考）：|你的处境：|你心里大概在想：|要是想做点什么：)"
)
#: 一行里可能有多条假设，每条都带置信度；不能只剥末尾那个。
_HINT_CONFIDENCE = re.compile(r"（\d+%）")


def _clean_hint(line: str) -> str:
    """世界推理的行带「可能（只是猜测）：」前缀与置信度，素材里不需要。"""
    return _HINT_CONFIDENCE.sub("", _HINT_PREFIX.sub("", line.strip())).strip()


def _clip(text: str, *, limit: int = 48) -> str:
    cleaned = " ".join(text.split())
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "…"


class Initiative:
    def __init__(
        self,
        config: AgentAliyaInitiativeSettings,
        *,
        rng: Random | None = None,
    ) -> None:
        self._config: AgentAliyaInitiativeSettings = config
        #: 抖动来源；测试可注入固定种子，让「不固定」本身可复现。
        self._rng: Random = rng if rng is not None else Random()
        self._last_proactive_at: datetime | None = None
        self._last_proactive_reason: str = ""
        self._unanswered: int = 0
        self._awaiting_reply: bool = False
        #: 下一次允许主动开口的时间；在开口当时按抖动算好，之后不再重掷。
        self._next_allowed_at: datetime | None = None
        #: 拒绝或空转后的冷却截止时间；冷却中不再开主动回合。
        self._cooldown_until: datetime | None = None
        self._cooldown_reason: str = ""

    def state(self) -> InitiativeState:
        """给回合上下文用的近期记忆；不含内部预算字段。"""
        return InitiativeState(
            unanswered=self._unanswered,
            last_reason=self._last_proactive_reason,
            last_at=self._last_proactive_at,
        )

    def allows(
        self,
        *,
        now: datetime,
        presence: ReadablePresence | None,
        link: LinkState,
    ) -> InitiativeDecision:
        """只检查「现在能不能打扰」：配置、冷却、链路、状态与最小间隔。

        不设日/时数量上限：节奏只由最小间隔与未回应退避控制，间隔带抖动。
        不含长期沉默与默认动作：到期跟进要绕过时间条件，但仍受节奏约束。
        """
        if not self._config.enabled:
            return InitiativeDecision(False, "disabled")
        if self._cooldown_until is not None:
            if now < self._cooldown_until:
                return InitiativeDecision(False, f"cooldown_{self._cooldown_reason}")
            self._clear_cooldown()
        if self._config.respect_link_state and link != "up":
            return InitiativeDecision(False, "link_down")
        if (
            self._config.respect_presence_hint
            and presence is not None
            and presence.tone in {"away", "waiting"}
        ):
            return InitiativeDecision(False, "presence")
        if self._next_allowed_at is not None and now < self._next_allowed_at:
            return InitiativeDecision(False, "min_gap")
        return InitiativeDecision(True, "allowed")

    def long_gap(self, *, now: datetime, last_user_at: datetime | None) -> InitiativeDecision:
        """没配 `prefer_when` 时的兜底：对方安静够久，或配置允许默认开口。"""
        # 走 `_hours_since` 而不是裸减法：旧通道可能送来 naive 时间戳。
        if _hours_since(now, last_user_at) * 3600 >= self._config.long_gap_seconds:
            return InitiativeDecision(True, "long_gap")
        if self._config.default_action == "speak":
            return InitiativeDecision(True, "default_speak")
        return InitiativeDecision(False, "default_wait")

    def record_proactive(self, now: datetime, *, reason: str = "") -> None:
        """主动消息真正发出后调用；算出下一次窗口与这次开口的理由。"""
        self._unanswered += 1
        self._awaiting_reply = True
        self._last_proactive_at = now
        if reason:
            self._last_proactive_reason = reason
        # 连续被忽略就指数退避：第 2 条起 2、4、8…，封顶避免永不开口。
        multiplier = min(1 << min(self._unanswered - 1, 16), self._config.backoff_max)
        self._next_allowed_at = now + timedelta(
            # 只向上抖：通道的最小间隔与这里同值，向下抖会被 `too_frequent` 拒掉。
            seconds=self._wait(self._config.min_gap_seconds * multiplier, upward=True)
        )
        self._clear_cooldown()

    def record_rejected(self, now: datetime) -> None:
        """通道没有接受：进一个短冷却。

        没有这一步时，每个 tick 都会重新开一个完整的主动回合，模型反复调用
        `send_message` 又反复被拒——白烧调用，也让节奏变得机械。
        """
        until = now + timedelta(seconds=self._wait(self._config.reject_cooldown_seconds))
        # 只延长不缩短：已经排到更晚的冷却不该被一次拒绝提前解除。
        if self._cooldown_until is not None and until <= self._cooldown_until:
            return
        self._cooldown_until = until
        self._cooldown_reason = "rejected"

    def record_silence(self, now: datetime) -> None:
        """主动回合跑完却没开口：算一次空转，短暂别再开新回合。

        已有冷却时不改动：拒绝的原因与时长比一次空转更具体。
        """
        if self._cooldown_until is not None and now < self._cooldown_until:
            return
        self._cooldown_until = now + timedelta(
            seconds=self._wait(self._config.silence_cooldown_seconds)
        )
        self._cooldown_reason = "silence"

    def record_user_reply(self) -> None:
        """用户回话后重置间隔、连续未回应计数与冷却。"""
        self._last_proactive_at = None
        self._next_allowed_at = None
        self._unanswered = 0
        self._awaiting_reply = False
        self._clear_cooldown()

    def _wait(self, seconds: float, *, upward: bool = False) -> float:
        """给等待时间加一点自然抖动：她不会精确隔 3600 秒再来找你。

        `upward` 用于主动间隔：通道的最小间隔与之同值，向下抖会被拒。
        冷却不需要对齐通道，保留对称抖动。
        """
        if seconds <= 0 or self._config.jitter <= 0:
            return seconds
        if upward:
            return seconds * (1 + self._rng.uniform(0, self._config.jitter))
        factor = 1 + self._rng.uniform(-self._config.jitter, self._config.jitter)
        return seconds * factor

    def _clear_cooldown(self) -> None:
        self._cooldown_until = None
        self._cooldown_reason = ""
