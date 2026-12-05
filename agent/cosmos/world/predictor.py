"""预测可靠度：按维度维护 EWMA 误差，决定哪些预测还值得采信。

世界模型的四个预测维度（online / reply / task / link）难度不同，不能等权
对待。这里在线累积每个维度的绝对误差，误差越大可靠度越低：

    reliability = 1 / (1 + EWMA(error))

可靠度用于三处：

- surprise 加权：长期不准的维度不该主导预测误差；
- 维度屏蔽：样本足够但可靠度低于阈值时，该维度直接退出归一化；
- 轨迹记录：写入 `prediction_reliability`，便于回放与调参。

冷启动不屏蔽：样本不足时先积累，避免前几轮「因为没有历史所以没有误差」。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

#: 新观测在 EWMA 里的权重
DEFAULT_DECAY = 0.8
#: 冷启动先验误差：0.25 对应可靠度 0.8，先给一点信任但不拉满
DEFAULT_PRIOR_ERROR = 0.25
#: 低于该可靠度的维度不再参与 surprise；0.7 ≈ EWMA 误差 0.43
DEFAULT_MIN_RELIABILITY = 0.7
#: 至少观测这么多次才允许屏蔽某个维度
DEFAULT_MIN_SAMPLES = 5


@dataclass(slots=True)
class PredictionReliability:
    """一个进程内、可持久化的维度可靠度表。"""

    decay: float = DEFAULT_DECAY
    prior_error: float = DEFAULT_PRIOR_ERROR
    min_reliability: float = DEFAULT_MIN_RELIABILITY
    min_samples: int = DEFAULT_MIN_SAMPLES
    #: name -> EWMA 绝对误差
    error: dict[str, float] = field(default_factory=dict)
    #: name -> 已观测次数
    count: dict[str, int] = field(default_factory=dict)

    def update(self, breakdown: Mapping[str, float]) -> None:
        """用本轮分项误差更新 EWMA；只接收 0–1 的维度。"""
        for name, value in breakdown.items():
            bounded = max(0.0, min(1.0, float(value)))
            old = self.error.get(name, self.prior_error)
            self.error[name] = round(self.decay * old + (1.0 - self.decay) * bounded, 4)
            self.count[name] = self.count.get(name, 0) + 1

    def reliability(self, name: str) -> float:
        error = self.error.get(name, self.prior_error)
        return round(1.0 / (1.0 + max(0.0, error)), 3)

    def usable(self, name: str) -> bool:
        """是否参与本轮 surprise。

        冷启动（样本不足）一律放行；样本足够后，可靠度低于阈值才屏蔽。
        """
        if self.count.get(name, 0) < self.min_samples:
            return True
        return self.reliability(name) >= self.min_reliability

    def snapshot(self) -> dict[str, float]:
        return {name: self.reliability(name) for name in sorted(self.error)}

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "decay": self.decay,
            "prior_error": self.prior_error,
            "min_reliability": self.min_reliability,
            "min_samples": self.min_samples,
            "error": dict(self.error),
            "count": dict(self.count),
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> PredictionReliability:
        raw_error = data.get("error")
        raw_count = data.get("count")
        return cls(
            decay=_bounded(data.get("decay"), DEFAULT_DECAY, 0.05, 0.99),
            prior_error=_bounded(data.get("prior_error"), DEFAULT_PRIOR_ERROR, 0.0, 1.0),
            min_reliability=_bounded(
                data.get("min_reliability"), DEFAULT_MIN_RELIABILITY, 0.0, 1.0
            ),
            min_samples=_as_count(data.get("min_samples"), DEFAULT_MIN_SAMPLES),
            error=_as_float_map(raw_error),
            count=_as_count_map(raw_count),
        )

    @classmethod
    def from_path(cls, path: str | Path) -> PredictionReliability:
        """读取可靠度文件；缺失或损坏时返回默认实例，不阻断启动。"""
        target = Path(path)
        if not target.exists():
            return cls()
        try:
            raw: object = cast("object", json.loads(target.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        return cls.from_dict(cast("dict[str, object]", raw))

    def save(self, path: str | Path) -> None:
        """原子写：先写临时文件再替换，进程中断不会留下半截可靠度。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.tmp")
        _ = tmp.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        _ = tmp.replace(target)


def _bounded(value: object, default: float, low: float, high: float) -> float:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(high, float(value)))


def _as_count(value: object, default: int) -> int:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(0, int(value))


def _as_float_map(value: object) -> dict[str, float]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, float] = {}
    for key, item in cast("dict[str, object]", value).items():
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            continue
        result[str(key)] = max(0.0, min(1.0, float(item)))
    return result


def _as_count_map(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, int] = {}
    for key, item in cast("dict[str, object]", value).items():
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            continue
        result[str(key)] = max(0, int(item))
    return result


__all__ = [
    "DEFAULT_DECAY",
    "DEFAULT_MIN_RELIABILITY",
    "DEFAULT_MIN_SAMPLES",
    "DEFAULT_PRIOR_ERROR",
    "PredictionReliability",
]
