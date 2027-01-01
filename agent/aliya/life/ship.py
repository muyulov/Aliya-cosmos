"""Aliya 侧船图适配：只暴露生活层需要的只读查询。"""

from __future__ import annotations

from agent.aliya.life.models import Move
from agent.cosmos.contracts.ship import (
    PLANNER_REACHABLE_MINUTES,
    SIGNAL_ORDER,
    NoiseLevel,
    ShipGraph,
    ShipPlace,
    ShipVoyage,
    SignalLevel,
)


class ShipAdapter:
    """把共享船图收窄成生活层会用到的几个查询。

    船图布局只读；航次（voyage）可由 Aliya 控制，运行中会变化。
    """

    def __init__(self, graph: ShipGraph, voyage: ShipVoyage | None = None) -> None:
        self._graph: ShipGraph = graph
        self._voyage: ShipVoyage = voyage or graph.voyage

    def set_voyage(self, voyage: ShipVoyage) -> None:
        """更新当前航次；控制飞船后由 runtime 调用。"""
        self._voyage = voyage

    def neighbors(self, place: str) -> list[str]:
        return self._graph.neighbors(place)

    def place(self, place: str) -> ShipPlace | None:
        return self._graph.place(place)

    @property
    def voyage(self) -> ShipVoyage:
        """当前航次；曲率航行时全船通信中断。"""
        return self._voyage

    def route(self, source: str, target: str) -> list[str] | None:
        """完整步行路线（含起点与终点）；不可达返回 None。"""
        return self._graph.route(source, target)

    def travel_seconds(self, source: str, target: str) -> int | None:
        """不可达返回 None；不要伪装成 0 秒，否则会瞬移到不存在的路线。"""
        return self._graph.travel_seconds(source, target)

    def signal(self, place: str) -> SignalLevel:
        """此刻可用的通信条件；曲率航行期间全船为 none。"""
        if self._voyage.status == "curvature":
            return "none"
        return self._graph.signal(place)

    def is_transit(self, place: str) -> bool:
        """走廊等过道只用于通行，不作为活动或去向。"""
        return self._graph.is_transit(place)

    def noise(self, place: str) -> NoiseLevel:
        return self._graph.noise(place)

    def activities_at(self, place: str) -> list[str]:
        return self._graph.activities_at(place)

    def supports(self, place: str, kind: str) -> bool:
        return self._graph.supports(place, kind)

    def nearby(
        self, place: str, *, max_minutes: int = PLANNER_REACHABLE_MINUTES
    ) -> list[tuple[ShipPlace, int]]:
        """步行可达、值得去的舱室（不含走廊），按耗时排序。"""
        return self._graph.nearby(place, max_minutes=max_minutes)

    def nearest_signal_place(
        self, place: str, *, level: SignalLevel = "strong"
    ) -> tuple[str, int] | None:
        if self._voyage.status == "curvature":
            return None
        return self._graph.nearest_signal_place(place, level=level, ignore_voyage=True)

    def name_of(self, place: str) -> str:
        found = self._graph.place(place)
        return found.name if found is not None else place

    def comms_at(self, place: str, *, moving: Move | None = None) -> SignalLevel:
        """移动中按两端较差的信号算，避免在路上假装有信号。"""
        if moving is not None:
            return min(
                (self.signal(moving.from_), self.signal(moving.to)),
                key=SIGNAL_ORDER.index,
            )
        return self.signal(place)

    def comms_now(self, place: str, *, moving: Move | None = None) -> SignalLevel:
        """按她此刻真正所处的舱室取信号。

        还在出发舱室门口时按两端较差算；走进走廊（或已到达）后按所在舱室算，
        这样经过工程走廊时信号是 weak，而不是整段路都按起点/终点取最差。
        """
        if moving is not None and place == moving.from_:
            return self.comms_at(place, moving=moving)
        return self.signal(place)
