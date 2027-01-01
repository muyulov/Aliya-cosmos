"""Aliya 对海獭号航次的控制与持久化。

船图布局只读；航次（目的地、曲率引擎、人造重力）由 Aliya 通过 `control_ship`
工具改变，落在她自己的 `voyage.json` 里，再随 `AliyaContext` 上报给 cosmos。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from loguru import logger

from agent.cosmos.contracts.ship import ShipVoyage

STATE_FILE = "voyage.json"

#: 航次状态的中文展示；规划器与工具返回共用这一份
VOYAGE_LABELS: dict[str, str] = {
    "docked": "靠泊",
    "orbit": "环绕轨道",
    "cruise": "宇宙巡航",
    "curvature": "曲率航行（全船通信中断）",
}


class ShipControlError(ValueError):
    """控制动作不合法，或当前航次状态下做不到。"""


def apply_ship_action(
    current: ShipVoyage,
    action: str,
    *,
    destination: str = "",
    eta_hours: float | None = None,
    gravity: float | None = None,
) -> ShipVoyage:
    """把一次控制动作落到航次状态上；不合法的动作抛 ShipControlError。"""
    if action == "set_course":
        target = destination.strip()
        if not target:
            raise ShipControlError("改航向需要给出目的地")
        if len(target) > 60:
            raise ShipControlError("目的地名称太长")
        if current.status == "curvature":
            raise ShipControlError("曲率航行中不能改航向，先退出曲率")
        if eta_hours is not None and eta_hours < 0:
            raise ShipControlError("预计到达时间不能是负数")
        return current.model_copy(
            update={
                "destination": target,
                "eta_hours": eta_hours,
                "status": "cruise",
                "note": f"海獭号正在飞往{target}。",
            }
        )
    if action == "engage_curvature":
        if current.status == "curvature":
            raise ShipControlError("已经在曲率航行中")
        if not current.destination.strip():
            raise ShipControlError("没有目的地，不能进入曲率航行")
        return current.model_copy(
            update={
                "status": "curvature",
                "note": "曲率场已建立，曲率航行期间全船通信中断。",
            }
        )
    if action == "disengage_curvature":
        if current.status != "curvature":
            raise ShipControlError("现在不在曲率航行中")
        return current.model_copy(
            update={
                "status": "cruise",
                "note": "已退出曲率航行，恢复常规巡航。",
            }
        )
    if action == "set_gravity":
        if gravity is None:
            raise ShipControlError("调整重力需要给出重力值")
        if gravity < 0 or gravity > 2:
            raise ShipControlError("人造重力只能在 0 到 2g 之间")
        return current.model_copy(
            update={
                "gravity": gravity,
                "note": f"人造重力调整为 {gravity:g}g。",
            }
        )
    if action == "hold":
        if current.status == "curvature":
            raise ShipControlError("曲率航行中不能悬停，先退出曲率")
        return current.model_copy(
            update={
                "status": "orbit",
                "eta_hours": None,
                "note": "海獭号在当前坐标环绕等待。",
            }
        )
    raise ShipControlError(f"不认识的控制动作：{action}")


def describe_voyage(voyage: ShipVoyage) -> str:
    """一句话描述当前航次，用于工具返回与日志。"""
    parts = [f"航次：{VOYAGE_LABELS.get(voyage.status, voyage.status)}"]
    if voyage.destination:
        parts.append(f"目的地：{voyage.destination}")
    if voyage.eta_hours is not None:
        parts.append(f"预计 {voyage.eta_hours:g} 小时后到达")
    parts.append(f"人造重力 {voyage.gravity:g}g")
    return "；".join(parts)


class VoyageStore:
    """`voyage.json` 的读写；文件缺失或损坏时回退到船图默认航次。"""

    def __init__(self, root: str | Path) -> None:
        self._dir: Path = Path(root)
        self._path: Path = self._dir / STATE_FILE
        self._lock: asyncio.Lock = asyncio.Lock()

    async def load(self, default: ShipVoyage) -> ShipVoyage:
        async with self._lock:
            if not self._path.exists():
                return default
            try:
                return ShipVoyage.model_validate_json(
                    self._path.read_text(encoding="utf-8")
                )
            except (OSError, ValueError) as exc:
                logger.warning("航次状态损坏，使用船图默认值", 原因=str(exc))
                return default

    async def save(self, voyage: ShipVoyage) -> None:
        payload = voyage.model_dump_json(indent=2, ensure_ascii=False)
        async with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".json.tmp")
            _ = tmp.write_text(payload, encoding="utf-8")
            await asyncio.to_thread(os.replace, tmp, self._path)
