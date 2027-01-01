"""船的只读事实：舱室、甲板、相邻、步行秒数、信号与噪声。

cosmos 与 aliya 共用这份契约，双方都只读；模型放这里是为了守住
`agent.aliya -> agent.cosmos.contracts` 这条既有边界。

写实约束：
- 舱室按甲板与功能区划分（command / habitation / lab / engineering / utility /
  access / transit），走廊是 transit，只用于通行，不作为活动或推理的目的地；
- 信号等级由舱室屏蔽决定（动力、反应堆、环境循环、气闸为 none），不是随口写的标签；
- 噪声（quiet / moderate / loud）与危险（noise / vacuum / radiation）用来约束
  活动安排：夜里不去吵闹舱室，不长时间待在真空或辐射区。
"""

from __future__ import annotations

import heapq
import json
from itertools import pairwise
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SignalLevel = Literal["strong", "weak", "none"]
SIGNAL_ORDER: tuple[SignalLevel, ...] = ("none", "weak", "strong")

Zone = Literal[
    "command",
    "habitation",
    "lab",
    "engineering",
    "utility",
    "access",
    "transit",
]
NoiseLevel = Literal["quiet", "moderate", "loud"]
HazardLevel = Literal["none", "noise", "vacuum", "radiation"]
EdgeKind = Literal["hatch", "ladder", "passage", "lift"]
#: 航次状态：靠泊 / 轨道 / 宇宙巡航 / 曲率航行（曲率期间全船通信中断）
VoyageStatus = Literal["docked", "orbit", "cruise", "curvature"]
#: Aliya 能下达的飞船控制动作
ShipControlAction = Literal[
    "set_course",
    "engage_curvature",
    "disengage_curvature",
    "set_gravity",
    "hold",
]

#: 世界推理能看到多远内的「值得去的舱室」（分钟）；整艘船通常都在这个范围内
WORLD_REACHABLE_MINUTES = 4
#: 生活规划器排活动时能看到多远内的地点（分钟）；比推理侧略紧，避免排太远的活
PLANNER_REACHABLE_MINUTES = 3


class ShipPlace(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    id: str
    name: str
    signal: SignalLevel = "strong"
    activities: list[str] = Field(default_factory=list)
    #: 甲板标识；A 为居住与科研甲板，B 为工程甲板
    deck: str = "A"
    zone: Zone = "habitation"
    noise: NoiseLevel = "moderate"
    hazard: HazardLevel = "none"
    #: 这里适合发生的活动类型（与 Aliya 侧 ActivityKind 同名）；空列表表示不限制
    supports: list[str] = Field(default_factory=list)
    #: 一句话环境描写，用于活动回合与规划提示词
    description: str = ""


class ShipVoyage(BaseModel):
    """当前航次：船在宇宙中飞行的状态，不是舱室布局的一部分。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    status: VoyageStatus = "cruise"
    destination: str = ""
    #: 预计到达小时数；None 表示没有可靠估计
    eta_hours: float | None = Field(default=None, ge=0)
    #: 人造重力（g）；0 表示失重，1 表示正常行走
    gravity: float = Field(default=1.0, ge=0, le=2)
    note: str = ""


class ShipEdge(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    a: str
    b: str
    seconds: int = Field(gt=0)
    #: 通行方式：压力门、层间爬梯、通道或升降梯
    kind: EdgeKind = "hatch"


class ShipGraph(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    version: int = 2
    ship: str = ""
    start: str = "cabin"
    #: 当前航次；默认宇宙巡航
    voyage: ShipVoyage = Field(default_factory=ShipVoyage)
    places: list[ShipPlace] = Field(min_length=1)
    edges: list[ShipEdge] = Field(default_factory=list)

    @field_validator("places")
    @classmethod
    def _unique_places(cls, value: list[ShipPlace]) -> list[ShipPlace]:
        ids = [place.id for place in value]
        if len(ids) != len(set(ids)):
            raise ValueError("舱室 id 不能重复")
        return value

    @model_validator(mode="after")
    def _valid_edges(self) -> ShipGraph:
        known = {place.id for place in self.places}
        for edge in self.edges:
            if edge.a not in known or edge.b not in known:
                raise ValueError(f"船图边引用了不存在的舱室：{edge.a} - {edge.b}")
            if edge.a == edge.b:
                raise ValueError(f"船图边不能连接自己：{edge.a}")
        return self

    def place(self, place_id: str) -> ShipPlace | None:
        return next((place for place in self.places if place.id == place_id), None)

    def neighbors(self, place_id: str) -> list[str]:
        result: list[str] = []
        for edge in self.edges:
            if edge.a == place_id:
                result.append(edge.b)
            elif edge.b == place_id:
                result.append(edge.a)
        return list(dict.fromkeys(result))

    def _adjacency(self) -> dict[str, list[tuple[str, int]]]:
        adjacency: dict[str, list[tuple[str, int]]] = {}
        for edge in self.edges:
            adjacency.setdefault(edge.a, []).append((edge.b, edge.seconds))
            adjacency.setdefault(edge.b, []).append((edge.a, edge.seconds))
        return adjacency

    def shortest_path(self, source: str, target: str) -> list[str] | None:
        """最短步行路径（含起点与终点）；不可达返回 None。"""
        if self.place(source) is None or self.place(target) is None:
            return None
        if source == target:
            return [source]
        adjacency = self._adjacency()
        frontier: list[tuple[int, str]] = [(0, source)]
        best: dict[str, int] = {source: 0}
        previous: dict[str, str] = {}
        while frontier:
            cost, current = heapq.heappop(frontier)
            if cost > best.get(current, cost):
                continue
            if current == target:
                break
            for neighbor, seconds in adjacency.get(current, []):
                candidate = cost + seconds
                if neighbor not in best or candidate < best[neighbor]:
                    best[neighbor] = candidate
                    previous[neighbor] = current
                    heapq.heappush(frontier, (candidate, neighbor))
        if target not in best:
            return None
        path: list[str] = [target]
        while path[-1] != source:
            path.append(previous[path[-1]])
        return list(reversed(path))

    def route(self, source: str, target: str) -> list[str] | None:
        """同 `shortest_path`，名字更贴近「移动路线」。"""
        return self.shortest_path(source, target)

    def travel_seconds(self, source: str, target: str) -> int | None:
        path = self.shortest_path(source, target)
        if path is None:
            return None
        if len(path) == 1:
            return 0
        adjacency = self._adjacency()
        total = 0
        for a, b in pairwise(path):
            total += next(seconds for neighbor, seconds in adjacency[a] if neighbor == b)
        return total

    def signal(self, place_id: str) -> SignalLevel:
        """舱室布局上的信号等级，不考虑航次状态。"""
        place = self.place(place_id)
        return place.signal if place is not None else "none"

    def comms_signal(self, place_id: str) -> SignalLevel:
        """此刻真正可用的通信条件；曲率航行期间全船通信中断。"""
        if self.voyage.status == "curvature":
            return "none"
        return self.signal(place_id)

    def noise(self, place_id: str) -> NoiseLevel:
        place = self.place(place_id)
        return place.noise if place is not None else "moderate"

    def is_transit(self, place_id: str) -> bool:
        place = self.place(place_id)
        return place is not None and place.zone == "transit"

    def activities_at(self, place_id: str) -> list[str]:
        place = self.place(place_id)
        return list(place.activities) if place is not None else []

    def supports(self, place_id: str, kind: str) -> bool:
        """该舱室是否适合这类活动；未声明 supports 的旧船图视为不限制。"""
        place = self.place(place_id)
        if place is None:
            return False
        if not place.supports:
            return True
        return kind in place.supports

    def nearby(
        self,
        place_id: str,
        *,
        max_minutes: int,
        include_transit: bool = False,
    ) -> list[tuple[ShipPlace, int]]:
        """步行可达且值得去的舱室，按耗时从短到长；默认排除走廊。"""
        if self.place(place_id) is None:
            return []
        limit = max_minutes * 60
        found: list[tuple[int, int, ShipPlace]] = []
        for index, place in enumerate(self.places):
            if place.id == place_id:
                continue
            if not include_transit and place.zone == "transit":
                continue
            seconds = self.travel_seconds(place_id, place.id)
            if seconds is not None and seconds <= limit:
                found.append((seconds, index, place))
        found.sort(key=lambda item: (item[0], item[1]))
        return [(place, seconds) for seconds, _, place in found]

    def nearest_signal_place(
        self,
        place_id: str,
        *,
        level: SignalLevel = "strong",
        include_transit: bool = False,
        ignore_voyage: bool = False,
    ) -> tuple[str, int] | None:
        """最近的、信号不低于 level 的舱室与步行秒数；已在其中时返回 (当前位置, 0)。

        默认跳过走廊：她需要一个能站进去、做点什么的地方，而不是站在过道里。
        曲率航行期间全船没有可用通信，返回 None；调用方持有更新的航次时传
        `ignore_voyage=True`，自己判断曲率状态。
        """
        if self.place(place_id) is None:
            return None
        # 曲率航行期间全船没有可用通信，不存在「去最近有信号的地方」这回事
        if not ignore_voyage and self.voyage.status == "curvature":
            return None
        wanted = SIGNAL_ORDER.index(level)
        best: tuple[int, int, str] | None = None
        for index, place in enumerate(self.places):
            if not include_transit and place.zone == "transit":
                continue
            if SIGNAL_ORDER.index(place.signal) < wanted:
                continue
            seconds = self.travel_seconds(place_id, place.id)
            if seconds is None:
                continue
            candidate = (seconds, index, place.id)
            if best is None or candidate < best:
                best = candidate
        return (best[2], best[0]) if best is not None else None


def load_ship(path: str | Path = "data/world/ship.json") -> ShipGraph:
    """读取船图；缺失、损坏、起点非法或存在孤岛时直接报错，不做静默降级。"""
    source = Path(path)
    graph = ShipGraph.model_validate(json.loads(source.read_text(encoding="utf-8")))
    if graph.place(graph.start) is None:
        raise ValueError(f"船图起点不存在：{graph.start}")
    reachable = {graph.start}
    frontier = [graph.start]
    while frontier:
        current = frontier.pop()
        for neighbor in graph.neighbors(current):
            if neighbor not in reachable:
                reachable.add(neighbor)
                frontier.append(neighbor)
    stranded = [place.id for place in graph.places if place.id not in reachable]
    if stranded:
        raise ValueError(f"船图存在无法从起点到达的舱室：{'、'.join(stranded)}")
    return graph
