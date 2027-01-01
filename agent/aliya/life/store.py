"""生活状态读写：小 JSON 原子替换，流水只追加；两类文件各自加锁。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import cast

from loguru import logger

from agent.aliya.life.models import ActivityState
from core.timeutil import local_timezone

STATE_FILE = "activity.json"
LOG_FILE = "activity.jsonl"


def _local_now() -> datetime:
    """本机时区的当前时间；仅在调用方未注入时间来源时使用。"""
    return datetime.now(local_timezone())


class ActivityStore:
    """`activity.json` 存当前状态，`activity.jsonl` 存已完成流水。"""

    def __init__(
        self,
        root: str | Path,
        *,
        energy_start: float = 0.8,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._dir: Path = Path(root)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path: Path = self._dir / STATE_FILE
        self._log_path: Path = self._dir / LOG_FILE
        self._energy_start: float = energy_start
        #: 时间来源由调用方注入（生产走控制面校准，测试可给固定时间）。
        self._now: Callable[[], datetime] = now or _local_now
        self._lock: asyncio.Lock = asyncio.Lock()

    async def load(self) -> ActivityState:
        async with self._lock:
            return self._load_unlocked()

    def _load_unlocked(self) -> ActivityState:
        if not self._path.exists():
            return ActivityState(
                energy=self._energy_start, updated_at=self._now()
            )
        try:
            raw = self._path.read_text(encoding="utf-8")
            return ActivityState.model_validate_json(raw)
        except (OSError, ValueError) as exc:
            logger.warning("活动状态损坏，备份后重建", 原因=str(exc))
            self._backup_broken()
            return ActivityState(
                energy=self._energy_start, updated_at=self._now()
            )

    def _backup_broken(self) -> None:
        """把读不动的状态另存一份，避免下一轮再撞同一个坑。"""
        try:
            raw = self._path.read_text(encoding="utf-8", errors="replace")
            _ = self._path.with_suffix(".json.bad").write_text(raw, encoding="utf-8")
        except OSError as exc:
            logger.warning("活动状态备份失败，直接重建", 原因=str(exc))

    async def save(self, state: ActivityState) -> None:
        state.updated_at = self._now()
        payload = state.model_dump_json(indent=2, ensure_ascii=False)
        async with self._lock:
            tmp = self._path.with_suffix(".json.tmp")
            _ = tmp.write_text(payload, encoding="utf-8")
            await asyncio.to_thread(os.replace, tmp, self._path)

    async def append(
        self,
        state: ActivityState,
        *,
        ended_at: datetime,
        notes: str = "",
        files: list[str] | None = None,
        turns: int = 1,
    ) -> None:
        current = state.current
        if current is None:
            return
        record: dict[str, object] = {
            "at": ended_at.isoformat(),
            "id": current.id,
            "title": current.title,
            "place": current.place,
            "started_at": current.started_at.isoformat(),
            "ended_at": ended_at.isoformat(),
            "turns": turns,
            "files": files or [],
            "notes": notes,
        }
        async with self._lock:
            with self._log_path.open("a", encoding="utf-8") as handle:
                _ = handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    async def annotate(self, activity_id: str, notes: str) -> None:
        """给最近一条同 id 的流水补上结果备注；活动先收尾、回合后结束时用。"""
        text = notes.strip()
        if not activity_id or not text or not self._log_path.exists():
            return
        async with self._lock:
            try:
                lines = self._log_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                return
            for index in range(len(lines) - 1, -1, -1):
                try:
                    data = json.loads(lines[index])
                except ValueError:
                    continue
                if not isinstance(data, dict) or data.get("id") != activity_id:
                    continue
                if str(data.get("notes", "")).strip():
                    return
                data["notes"] = text[:160]
                lines[index] = json.dumps(data, ensure_ascii=False)
                tmp = self._log_path.with_suffix(".jsonl.tmp")
                _ = tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                await asyncio.to_thread(os.replace, tmp, self._log_path)
                return

    def recent(self, limit: int = 10) -> list[dict[str, object]]:
        """按时间正序返回最近若干条流水；只读文件尾巴，坏行直接跳过。"""
        if limit <= 0 or not self._log_path.exists():
            return []
        result: list[dict[str, object]] = []
        for line in reversed(self._tail_lines(limit)):
            try:
                data = cast("object", json.loads(line))
            except ValueError:
                continue
            if isinstance(data, dict):
                result.append(cast("dict[str, object]", data))
        return list(reversed(result))

    def _tail_lines(self, limit: int) -> list[str]:
        """从文件末尾按块回读，避免每次 tick 都把整份 jsonl 读进内存。"""
        block = 64 * 1024
        with self._log_path.open("rb") as handle:
            _ = handle.seek(0, os.SEEK_END)
            position = handle.tell()
            data = b""
            while position > 0 and data.count(b"\n") <= limit:
                step = min(block, position)
                position -= step
                _ = handle.seek(position)
                data = handle.read(step) + data
        return data.decode("utf-8", errors="replace").splitlines()[-limit:]
