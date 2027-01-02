"""一个回合的输入上下文。

presence / tasks / world / memory 由 runtime 填好后交给 `context_text()`，
PromptBuilder 把它拼成一条独立的上下文消息（不进系统提示词）；
人格、准则、工具索引与技能索引由 PromptBuilder 自己负责。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, cast

from openai.types.chat import ChatCompletionMessageParam

from agent.cosmos.contracts import InboundEnvelope, ReadablePresence

_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")

#: 危机回合只标状态与优先级：怎么回应由人格与准则决定，不替她写台词。
_CRISIS_GUIDE = "（对方的话里有求助或危险信号：先回应这个人本身，别的都往后放。）"


def format_moment(value: datetime) -> str:
    """把时间写成她读得懂的样子：日期 + 时分 + 星期。"""
    return f"{value:%Y-%m-%d %H:%M}（星期{_WEEKDAYS[value.weekday()]}）"


def format_gap(now: datetime | None, last_reply_at: datetime | None) -> str | None:
    """距上次开口多久；只作为语气参考，不要求她说出来。

    时钟来源可能不同（控制面同步时间与消息自带时间），无法比较时返回 None。
    """
    if now is None or last_reply_at is None:
        return None
    try:
        seconds = max(0.0, (now - last_reply_at).total_seconds())
    except TypeError:
        return None
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟"
    if seconds < 86400:
        return f"{seconds / 3600:.1f} 小时".replace(".0", "")
    return f"{seconds / 86400:.1f} 天".replace(".0", "")


def format_presence(presence: ReadablePresence | None) -> str | None:
    """把可解读状态写成提示词里的一段。

    `readable.summary` 按设计用「你」指对方，直接塞进提示词会被读成她自己
    （「你在线，刚发过消息」→ 以为刚说话的是自己）。这里补上主体标签，
    并保留 `hint`：时机建议本来就是给她判断要不要开口用的，之前被丢掉了。
    """
    if presence is None:
        return None
    #: 明写「不要复述」：这段是给她判断时机用的，不是让她照着念的台词。
    #: 之前只补主体标签，模型仍会把 summary 当事实陈述出来。
    if presence.hint:
        return (
            f"对方状态：{presence.summary}（{presence.hint}）"
            "\n（只用来判断时机，不要复述）"
        )
    return f"对方状态：{presence.summary}\n（只用来判断时机，不要复述）"


@dataclass(slots=True)
class TurnContext:
    user_text: str = ""
    history: list[ChatCompletionMessageParam] = field(default_factory=list)
    #: 本回合的当前时间；由 runtime 按控制面时区填入，避免模型凭感觉猜时段。
    now: datetime | None = None
    #: 上一次真正发出消息的时刻；用于让「隔了多久」影响语气，而不是让模型自己猜。
    last_reply_at: datetime | None = None
    presence: str | None = None
    tasks: str | None = None
    desktop: str | None = None
    world: str | None = None
    memory: str | None = None
    session_id: str = ""
    message_id: str = ""
    #: 合并回合对应的全部用户消息 id；成功回复后据此登记「已答复」
    source_message_ids: tuple[str, ...] = ()
    sent: bool = False
    #: 实际投递时刻；世界行动回写用它当时间基准，不能用回合结束时间
    sent_at: datetime | None = None
    proactive: bool = False
    #: 回合来源决定出站通道：用户回复 / 主动消息 / 事件汇报 / 独立活动。
    origin: Literal["user", "proactive", "event", "activity"] = "user"
    #: 排队中的主动回合被用户活动取消后置位，工作循环直接跳过。
    canceled: bool = False
    #: 主动回合决定这次不开口：空回复不再触发系统提示。
    silent: bool = False
    #: 这个回合由哪条未来意图触发；回合结束后据此结算或重试。
    intent_text: str = ""
    #: 主动回合的开口理由（配置原文或门控原因），发出后记进 Initiative。
    initiative_reason: str = ""
    #: 本回合是否已计入主动节奏；一条回合连发几句只记一次。
    initiative_recorded: bool = False
    #: 活动回合对应的活动 id；结束后据此回写 turn_done，避免写错活动。
    activity_id: str = ""
    #: 队列满时是否允许丢弃；只有进度类汇报可以丢。
    droppable: bool = False
    #: 本回合输入里有求助或危险信号；上下文只标优先级，不规定话术。
    crisis: bool = False
    replies: list[str] = field(default_factory=list)
    #: 回合开始时绑定的世界建议；收尾回写用，避免回合中途被新推演替换
    world_inference_id: str = ""
    world_action: str = ""
    sender: Callable[[str], Awaitable[bool | None]] | None = field(default=None, repr=False)
    #: 系统提示发送器：失败提示以 system 身份投递，不记成 Aliya 的回复。
    system_sender: Callable[[str], Awaitable[bool | None]] | None = field(
        default=None, repr=False
    )

    async def send(self, text: str) -> bool:
        """经出站检查后投递；被通道拒绝时不记为已发送。"""
        if self.sender is None:
            raise RuntimeError("回合没有配置发送器")
        accepted = await self.sender(text)
        if accepted is False:
            return False
        self.sent = True
        self.replies.append(text)
        return True

    async def send_system(self, text: str) -> bool:
        """投递系统提示：不置位 `sent`，也不写入 `replies`。

        失败提示不是 Aliya 说的话：它既不进对话轮次，也不进记忆与统计。
        """
        if self.system_sender is None:
            return False
        accepted = await self.system_sender(text)
        return accepted is not False

    @classmethod
    def from_envelope(cls, envelope: InboundEnvelope) -> TurnContext:
        history: list[ChatCompletionMessageParam] = [
            cast(
                "ChatCompletionMessageParam",
                cast(
                    "object",
                    {
                        "role": "user" if turn.role == "user" else "assistant",
                        "content": turn.text,
                    },
                ),
            )
            for turn in envelope.conversation.turns
        ]
        tasks = "\n".join(f"{task.label}：{task.status}" for task in envelope.tasks) or None
        return cls(
            user_text=envelope.message.text,
            history=history,
            presence=format_presence(envelope.presence),
            tasks=tasks,
            memory=envelope.conversation.summary,
            session_id=envelope.message.session_id,
            message_id=envelope.message.message_id,
        )

    def context_text(self) -> str:
        """把可选上下文拼成一段；空段直接跳过。

        时间放最前面：模型不查 `current_time` 时也不会把下午当成清晨。
        """
        parts = [f"现在：{format_moment(self.now)}"] if self.now is not None else []
        gap = format_gap(self.now, self.last_reply_at)
        if gap is not None:
            parts.append(f"距上次说话：{gap}（只用来判断语气，不要直接提）")
        if self.crisis:
            parts.append(_CRISIS_GUIDE)
        parts.extend(
            part.strip()
            for part in (self.memory, self.presence, self.tasks, self.desktop, self.world)
            if part is not None and part.strip()
        )
        return "\n\n".join(parts)

    def history_messages(self) -> list[ChatCompletionMessageParam]:
        return list(self.history)
