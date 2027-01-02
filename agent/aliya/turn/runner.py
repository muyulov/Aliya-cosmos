"""回合工具循环：LLM → tool_calls → 回填 → 再问，最多 max_rounds 轮。"""

from __future__ import annotations

import asyncio
import time

from agent.aliya.prompt.builder import PromptBuilder
from agent.aliya.turn.context import TurnContext
from core.agent import ToolRegistry
from core.config.settings import AgentAliyaSettings
from core.llm import LLMService, assistant, tool_result, user
from core.logger import log

#: 空回复后的内嵌补写提示；比直接向用户发系统降级提示更快恢复对话。
_EMPTY_NUDGE = (
    "（你上一条没有说出任何内容，对方还等着。请直接把要说的话作为回复输出；"
    "如果还需要先做点什么，就调用工具。）"
)
#: 工具轮数用尽后的收尾提示：不再给新工具轮，只要求用已有结果直接回复。
_WRAPUP_NUDGE = (
    "（回合的轮数用完了，不能再调工具。请根据已经拿到的结果，"
    "直接给对方一句交代：做了什么、还差什么。）"
)


class TurnRunner:
    def __init__(
        self,
        *,
        llm: LLMService,
        tools: ToolRegistry,
        builder: PromptBuilder,
        config: AgentAliyaSettings,
        max_rounds: int | None = None,
    ) -> None:
        self._llm: LLMService = llm
        self._tools: ToolRegistry = tools
        self._builder: PromptBuilder = builder
        self._config: AgentAliyaSettings = config
        #: 活动回合轮数更少；不传时沿用 reply.max_rounds
        self._max_rounds: int = max_rounds or config.reply.max_rounds

    async def run(self, *, turn: TurnContext) -> None:
        messages = self._builder.build(turn=turn)
        log.debug(
            "提示词已构建",
            来源=turn.origin,
            消息数=len(messages),
            上下文条目=turn.context_text().count("\n\n") + 1,
            输入字数=len(turn.user_text),
        )
        nudged_empty = False
        for round_index in range(1, self._max_rounds + 1):
            started = time.monotonic()
            try:
                reply = await asyncio.wait_for(
                    self._llm.chat_tools(messages, self._tools.declarations()),
                    timeout=self._config.reply.turn_timeout_seconds,
                )
            except TimeoutError:
                log.warning(
                    "LLM 调用超时",
                    轮次=round_index,
                    超时秒=self._config.reply.turn_timeout_seconds,
                    来源=turn.origin,
                )
                raise
            log.debug(
                "LLM 已返回",
                轮次=round_index,
                耗时毫秒=round((time.monotonic() - started) * 1000),
                工具调用数=len(reply.tool_calls),
                回复字数=len(reply.content or ""),
                来源=turn.origin,
            )
            if reply.tool_calls:
                messages.append(assistant(reply.content, tool_calls=reply.tool_calls))
                for call in reply.tool_calls:
                    result = await self._tools.execute(call)
                    messages.append(tool_result(call.id, result))
                continue

            if reply.content:
                messages.append(assistant(reply.content))
                if not turn.sent:
                    accepted = await turn.send(reply.content)
                    if not accepted:
                        log.warning("回复未通过出站检查", 轮次=round_index, 来源=turn.origin)
                        await self._notify_failure(turn=turn)
                return

            # 主动回合可能主动选择这次不开口（例如 defer_proactive）；此时不补提示。
            if turn.silent:
                log.debug("回合选择静默，不发送失败提示", 轮次=round_index, 来源=turn.origin)
                return

            # 用户回合的空回复先补写一次：模型偶发空响应不该让用户直接收到系统降级。
            # 已经通过工具（send_message）发过内容时不再补写，免得追问出第二句。
            if turn.origin == "user" and not turn.sent and not nudged_empty:
                nudged_empty = True
                log.warning("模型返回空回复，补写一次", 轮次=round_index, 来源=turn.origin)
                messages.append(user(_EMPTY_NUDGE))
                continue

            # 空回复既没有工具调用也没有内容：用户会收不到任何消息，按失败处理。
            log.warning("模型返回空回复", 轮次=round_index, 来源=turn.origin)
            await self._notify_failure(turn=turn)
            return

        log.warning(
            "达到最大工具轮次",
            轮次上限=self._config.reply.max_rounds,
            来源=turn.origin,
        )
        # 用户回合还差一句交代：先给一个不带新工具轮的收尾回合，而不是直接降级。
        if turn.origin == "user" and not turn.sent:
            await self._wrapup(turn=turn, messages=messages)
            return
        await self._notify_failure(turn=turn)

    async def _wrapup(self, *, turn: TurnContext, messages: list) -> None:
        """收尾回合：只要一句基于已有结果的回复；再失败才走系统降级提示。"""
        try:
            reply = await asyncio.wait_for(
                self._llm.chat_tools(
                    [*messages, user(_WRAPUP_NUDGE)], self._tools.declarations()
                ),
                timeout=self._config.reply.turn_timeout_seconds,
            )
        except Exception as exc:
            log.warning(
                "收尾回合失败，走系统降级",
                错误类型=type(exc).__name__,
                来源=turn.origin,
            )
            await self._notify_failure(turn=turn)
            return
        if reply.content and not turn.sent:
            accepted = await turn.send(reply.content)
            if not accepted:
                log.warning("收尾回复未通过出站检查", 来源=turn.origin)
                await self._notify_failure(turn=turn)
            return
        await self._notify_failure(turn=turn)

    async def _notify_failure(self, *, turn: TurnContext) -> None:
        """回合没产出可发送内容时，用 system 消息提示，而不是替 Aliya 说话。"""
        if turn.sent or turn.silent or turn.origin != "user":
            log.debug("非用户回合失败，不发送提示", 来源=turn.origin)
            return
        _ = await turn.send_system(self._config.reply.fallback_text)
