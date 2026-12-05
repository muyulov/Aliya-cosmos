"""用户连发的合并窗口：纯数据与时间判断，不碰队列与 I/O。

窗口规则只有一条基线：**所有等待都从最后一条消息起算**。

- 平时用 `merge_window_seconds` 作静默窗口；
- 用户还在输入时延长到 `typing_grace_seconds`，但同样从最后一条消息起算，
  否则用户越打越早被切断；
- 达到 `merge_max_messages` 立即收口，避免刷屏时无限攒批。

把这段逻辑从 runtime 里抽出来，是为了能用注入的 `now` 做确定性单测，
也让「窗口判断 / 合并内容 / 跨会话暂存」三件事各归其位、命名一致。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from agent.cosmos.contracts import InboundEnvelope
from core.config.settings import AgentAliyaInboundSettings

#: 合并窗口的收口原因；只用于日志与测试，不参与业务判断
type BurstStop = Literal[
    "disabled",
    "max_messages",
    "typing_timeout",
    "quiet",
    "crisis",
    "session_changed",
]


@dataclass(slots=True)
class Burst:
    """同一会话在一次静默窗口内收到的消息。

    `last_message_at` 是单调时钟秒（由调用方传入），只用于计算等待时间，
    不参与消息排序；消息顺序始终按入站队列顺序。
    """

    session_id: str
    envelopes: list[InboundEnvelope] = field(default_factory=list)
    last_message_at: float = 0.0
    stop_reason: BurstStop | None = None

    @classmethod
    def open(cls, envelope: InboundEnvelope, *, now: float) -> Burst:
        """用第一条消息开一个窗口。"""
        return cls(
            session_id=envelope.message.session_id,
            envelopes=[envelope],
            last_message_at=now,
        )

    def __len__(self) -> int:
        return len(self.envelopes)

    def add(self, envelope: InboundEnvelope, *, now: float) -> None:
        """接收一条同会话消息，并把静默窗口重新推到现在。"""
        self.envelopes.append(envelope)
        self.last_message_at = now

    def full(self, limit: int) -> bool:
        return len(self.envelopes) >= limit

    def wait_seconds(
        self,
        *,
        now: float,
        typing: bool,
        config: AgentAliyaInboundSettings,
    ) -> float | None:
        """下一次最多等多久；返回 None 表示立即收口。

        typing 只会把窗口拉长、不会缩短，且不改变起点；返回轮询间隔而不是
        整个 grace，是为了在用户提前停止输入时能及时收口。
        """
        if not config.merge_enabled or config.merge_max_messages <= 1:
            return None
        if self.full(config.merge_max_messages):
            return None
        window = (
            max(config.merge_window_seconds, config.typing_grace_seconds)
            if typing
            else config.merge_window_seconds
        )
        remaining = window - (now - self.last_message_at)
        if remaining <= 0:
            return None
        return min(remaining, config.typing_poll_seconds) if typing else remaining

    def close_reason(
        self,
        *,
        typing: bool,
        config: AgentAliyaInboundSettings,
    ) -> BurstStop:
        """等待结束时给本次合并一个可观测的原因。"""
        if not config.merge_enabled or config.merge_max_messages <= 1:
            return "disabled"
        if self.full(config.merge_max_messages):
            return "max_messages"
        return "typing_timeout" if typing else "quiet"

    def merged(self) -> InboundEnvelope:
        """并成一条；只有一条时原样返回，不产生无意义拷贝。"""
        if len(self.envelopes) == 1:
            return self.envelopes[0]
        first, last = self.envelopes[0], self.envelopes[-1]
        merged_ids = {item.message.message_id for item in self.envelopes}
        # 只做拼接，不动每条消息的原文：空行、缩进、代码块都按用户写的样子保留。
        text = "\n".join(item.message.text for item in self.envelopes)
        conversation = last.conversation.model_copy(
            update={
                "turns": [
                    turn for turn in last.conversation.turns if turn.message_id not in merged_ids
                ]
            }
        )
        return InboundEnvelope(
            message=last.message.model_copy(update={"text": text}),
            conversation=conversation,
            presence=last.presence or first.presence,
            # 任务列表以最后一条为准：空列表代表「已经没活了」，不能回退到旧快照。
            tasks=last.tasks,
        )
