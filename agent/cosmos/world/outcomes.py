"""行动结果的离线归因。

`world_outcome.jsonl` 里有两类记录：

- `sent`：Aliya 执行了某个建议（由控制面回写）；
- `judged`：cosmos 用下一轮观测判定「有没有得到回应」。

这里只读这两类记录，产出每类行动的回应率与平均延迟，并把回应率平滑后
回填成 `ACTION_UTILITY` 权重。学习只发生在离线：运行时不改模型参数，
权重文件缺失或损坏时自动退回手写先验。

用法：

    python -m agent.cosmos.world.outcomes \
        --outcomes data/state/world_outcome.jsonl \
        --out data/state/world_action_weights.json
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from agent.cosmos.contracts import ActionKind
from agent.cosmos.services.world_policy import ACTION_NAMES, ACTION_UTILITY
from core.config import get_settings
from core.logger import log
from core.timeutil import local_timezone

#: 少于这个样本数的行动保持手写先验，避免一两次偶然回应把权重带偏
MIN_SAMPLES = 3
#: 先验强度：等同样本量的虚拟观测，越大越不容易被少量样本拉动
DEFAULT_PRIOR_STRENGTH = 5.0


@dataclass(frozen=True, slots=True)
class OutcomeRecord:
    """一行结果记录。"""

    kind: str
    inference_id: str
    action: str
    origin: str
    at: datetime
    replied: bool | None = None
    latency_seconds: float | None = None

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> OutcomeRecord:
        at = _as_datetime(data.get("at"))
        if at is None:
            raise ValueError("结果记录缺少合法时间")
        return cls(
            kind=str(data.get("kind", "")),
            inference_id=str(data.get("inference_id", "")),
            action=str(data.get("action", "")),
            origin=str(data.get("origin", "")),
            at=at,
            replied=_as_bool(data.get("replied")),
            latency_seconds=_as_float(data.get("latency_seconds")),
        )


@dataclass(frozen=True, slots=True)
class ActionStat:
    """一类行动的回应统计。"""

    action: str
    samples: int
    replied: int
    reply_rate: float
    mean_latency_seconds: float | None

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "samples": self.samples,
            "replied": self.replied,
            "reply_rate": round(self.reply_rate, 3),
            "mean_latency_seconds": (
                round(self.mean_latency_seconds, 1)
                if self.mean_latency_seconds is not None
                else None
            ),
        }


def read_outcomes(
    path: str | Path,
    *,
    window_days: int = 14,
    now: datetime | None = None,
) -> list[OutcomeRecord]:
    """读结果轨迹；坏行跳过，不阻断整体归因。

    默认只看最近 14 天：远古数据继续参与会让权重长期被旧行为主导。
    """
    target = Path(path)
    cutoff = (now or datetime.now(local_timezone())) - timedelta(days=window_days)
    records: list[OutcomeRecord] = []
    seen: set[tuple[str, str, str, str]] = set()
    # 轮转后的 .1 里仍是最近 14 天内的数据，不能因为换文件就丢掉。
    for candidate in (target.with_name(f"{target.name}.1"), target):
        if not candidate.exists():
            continue
        with candidate.open("r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    raw: object = cast("object", json.loads(text))
                except json.JSONDecodeError:
                    continue
                if not isinstance(raw, dict):
                    continue
                try:
                    record = OutcomeRecord.from_dict(cast("dict[str, object]", raw))
                except ValueError:
                    continue
                key = (
                    record.kind,
                    record.inference_id,
                    record.action,
                    record.at.isoformat(),
                )
                if key in seen:
                    continue
                if record.at >= cutoff:
                    records.append(record)
                    seen.add(key)
    records.sort(key=lambda item: item.at)
    return records


def summarize_outcomes(records: Sequence[OutcomeRecord]) -> dict[str, ActionStat]:
    """只统计 `judged` 记录；`sent` 是过程记录，不参与分母。"""
    samples: dict[str, list[OutcomeRecord]] = {}
    for record in records:
        # `replied is None` 表示信号不可用、无法判定，不能当作未回应计入分母
        if record.kind != "judged" or record.replied is None or record.action not in ACTION_NAMES:
            continue
        samples.setdefault(record.action, []).append(record)

    summary: dict[str, ActionStat] = {}
    for action, items in samples.items():
        replied = sum(1 for item in items if item.replied is True)
        latencies = [
            item.latency_seconds
            for item in items
            if item.replied is True and item.latency_seconds is not None
        ]
        summary[action] = ActionStat(
            action=action,
            samples=len(items),
            replied=replied,
            reply_rate=replied / len(items) if items else 0.0,
            mean_latency_seconds=(sum(latencies) / len(latencies)) if latencies else None,
        )
    return summary


def derive_action_utility(
    summary: dict[str, ActionStat],
    *,
    prior_strength: float = DEFAULT_PRIOR_STRENGTH,
    min_samples: int = MIN_SAMPLES,
) -> dict[ActionKind, float]:
    """用回应率平滑回填行动效用；样本不足的行动保持手写先验。"""
    utilities: dict[ActionKind, float] = dict(ACTION_UTILITY)
    for action, stat in summary.items():
        if action not in ACTION_NAMES or stat.samples < min_samples:
            continue
        key = cast("ActionKind", action)
        prior = ACTION_UTILITY.get(key, 0.5)
        posterior = (stat.replied + prior * prior_strength) / (stat.samples + prior_strength)
        utilities[key] = round(max(0.05, min(0.95, posterior)), 3)
    return utilities


def write_action_weights(
    path: str | Path,
    summary: dict[str, ActionStat],
    utilities: dict[ActionKind, float],
    *,
    min_samples: int = MIN_SAMPLES,
    generated_at: datetime | None = None,
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # 只写样本足够的行动：否则「上一版手写先验的快照」会覆盖以后对常量的调整，
    # 让 ACTION_UTILITY 的修改对该行动静默失效。
    effective = {
        action: value
        for action, value in utilities.items()
        if summary.get(action) is not None and summary[action].samples >= min_samples
    }
    payload: dict[str, object] = {
        "schema_version": 1,
        "generated_at": (generated_at or datetime.now(local_timezone())).isoformat(),
        "samples": sum(stat.samples for stat in summary.values()),
        "utilities": effective,
        "per_action": {action: stat.to_dict() for action, stat in summary.items()},
    }
    _ = target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用 world_outcome.jsonl 归因行动效用")
    _ = parser.add_argument("--outcomes", default="data/state/world_outcome.jsonl")
    _ = parser.add_argument("--out", default="data/state/world_action_weights.json")
    _ = parser.add_argument("--prior-strength", type=float, default=DEFAULT_PRIOR_STRENGTH)
    _ = parser.add_argument("--min-samples", type=int, default=MIN_SAMPLES)
    _ = parser.add_argument("--window-days", type=int, default=14)
    args = parser.parse_args(argv)
    outcomes_path = cast("str", args.outcomes)
    out_path = cast("str", args.out)
    prior_strength = cast("float", args.prior_strength)
    min_samples = cast("int", args.min_samples)
    window_days = cast("int", args.window_days)

    now = datetime.now(ZoneInfo(get_settings().clock.tz))
    records = read_outcomes(outcomes_path, window_days=window_days, now=now)
    summary = summarize_outcomes(records)
    utilities = derive_action_utility(
        summary,
        prior_strength=prior_strength,
        min_samples=min_samples,
    )
    write_action_weights(
        out_path, summary, utilities, min_samples=min_samples, generated_at=now
    )
    judged_total = sum(stat.samples for stat in summary.values())
    log.info(
        "行动结果归因完成",
        记录数=len(records),
        已判定=judged_total,
        输出=str(out_path),
    )
    print(f"归因完成：records={len(records)} judged={judged_total} → {out_path}")
    for action, stat in sorted(summary.items()):
        latency = stat.mean_latency_seconds
        print(
            f"  {action}: samples={stat.samples} reply_rate={stat.reply_rate:.2%} "
            + f"mean_latency={latency}"
        )
    return 0


def _as_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _as_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_PRIOR_STRENGTH",
    "MIN_SAMPLES",
    "ActionStat",
    "OutcomeRecord",
    "derive_action_utility",
    "main",
    "read_outcomes",
    "summarize_outcomes",
    "write_action_weights",
]
