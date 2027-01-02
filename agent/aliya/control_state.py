"""控制面可观测状态的单一持有者。

此前 presence / desktop / world / link / agent_states / progress 散在
AliyaRuntime 的裸属性上：事件循环写、其他循环随意读，边界全靠约定。
现在写路径收拢到这一个类——事件消费链路调用 `apply_event`，启动预取与
工具面刷新调用 `prime` / `accept_world`；其余循环一律只读。

`typing` 与 `user.active` 同时牵动入站链路与巡检链路的状态，作为副作用
（`EventEffect`）返回给运行时处理；纯观测字段在这里落账即可。
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from agent.cosmos.contracts import (
    AgentProgress,
    AgentRuntimeState,
    CosmosEvent,
    DesktopSnapshot,
    LinkState,
    ReadablePresence,
    WorldInference,
)
from core.logger import log


@dataclass
class EventEffect:
    """缓存事件后需要运行时跨链路跟进的副作用。"""

    #: presence.changed 里的输入状态；是否采信由运行时按时间戳校验。
    typing: bool | None = None
    #: user.active：运行时要刷新最后活跃时间并取消待执行的主动回合。
    user_active: bool = False


def _mapping(value: object) -> Mapping[str, object]:
    return cast("Mapping[str, object]", value) if isinstance(value, Mapping) else {}


def _typing_of(payload: Mapping[str, object]) -> bool | None:
    """从 presence.changed 载荷取输入状态；结构不符或字段关闭时返回 None。"""
    snapshot = _mapping(payload.get("snapshot"))
    fields = _mapping(snapshot.get("fields"))
    typing = _mapping(fields.get("typing"))
    value = typing.get("is_typing")
    return value if isinstance(value, bool) else None


class ControlState:
    """控制面快照：单一写者（事件消费链路），其余循环只读。

    world 之外的观测值没有版本号，语义都是「最近一次已知状态」，
    后写覆盖先写即是正确行为；world 按 revision 单调，旧版本丢弃。
    """

    def __init__(self) -> None:
        self.presence: ReadablePresence | None = None
        self.desktop: DesktopSnapshot | None = None
        self.world: WorldInference | None = None
        self.link: LinkState = "up"
        self.agent_states: dict[str, AgentRuntimeState] = {}
        self.progress: dict[str, AgentProgress] = {}
        self.task_count: int = 0

    def observe_inbound(self, *, presence: ReadablePresence | None, task_count: int) -> None:
        """入站链路对观测状态的更新：消息自带最新在场与任务数，直接覆盖。

        这是事件消费链路之外的唯一显式写入口；其余字段仍只由 apply_event 写。
        """
        if presence is not None:
            self.presence = presence
        self.task_count = task_count

    def prime(
        self,
        *,
        desktop: DesktopSnapshot | None,
        world: WorldInference | None,
        link: LinkState,
        presence: ReadablePresence | None,
        task_count: int,
    ) -> None:
        """启动预取：事件流建立前的初始快照。"""
        self.desktop = desktop
        if world is not None:
            _ = self.accept_world(world)
        self.link = link
        self.presence = presence
        self.task_count = task_count

    def accept_world(self, view: WorldInference) -> bool:
        """世界推理按 revision 单调更新，旧版本直接丢弃。"""
        if self.world is not None and view.revision < self.world.revision:
            log.debug(
                "丢弃旧版本世界推理",
                收到版本=view.revision,
                当前版本=self.world.revision,
            )
            return False
        self.world = view
        log.debug(
            "接受世界推理",
            版本=view.revision,
            置信度=view.confidence,
            假设数=len(view.hypotheses),
            行动窗口数=len(view.action_windows),
        )
        return True

    def apply_event(self, event: CosmosEvent, *, world_consume: bool) -> EventEffect:
        """把一条控制面事件记进快照；返回需要运行时跟进的副作用。

        单条载荷结构不符时按「没这条观测」处理，静默跳过，不让一个坏事件
        拖垮事件消费循环。
        """
        effect = EventEffect()
        payload = event.payload
        if event.topic == "presence.changed":
            typing = _typing_of(payload)
            if typing is not None:
                effect.typing = typing
            with contextlib.suppress(KeyError, ValueError):
                self.presence = ReadablePresence.model_validate(payload["readable"])
        elif event.topic == "link.state.changed":
            state = payload.get("state")
            if state in {"up", "unstable", "down"}:
                self.link = cast("LinkState", state)
        elif event.topic == "world.inference":
            if world_consume:
                with contextlib.suppress(TypeError, ValueError):
                    _ = self.accept_world(WorldInference.model_validate(payload.get("inference")))
        elif event.topic == "desktop.layout.changed":
            with contextlib.suppress(TypeError, ValueError):
                self.desktop = DesktopSnapshot.model_validate(payload)
        elif event.topic == "agent.state.changed":
            with contextlib.suppress(TypeError, ValueError):
                state = AgentRuntimeState.model_validate(payload)
                self.agent_states[state.agent_id] = state
        elif event.topic == "agent.progress":
            with contextlib.suppress(TypeError, ValueError):
                progress = AgentProgress.model_validate(payload)
                self.progress[progress.task_id] = progress
        elif event.topic == "user.active":
            effect.user_active = True
        return effect
