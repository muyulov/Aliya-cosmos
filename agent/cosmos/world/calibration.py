"""从 `world_trace.jsonl` 离线校准触发阈值、温度与轻量分类器。

标签来自「达到预测时域后核对的预测误差」：如果核对产生的
`prediction_error` 很低，说明被核对的那轮结论对后续观测解释得好。
这是无需用户标注的代理标签；只有带行为维度分项、且能指回来源的标签
才参与校准，样本不足时返回默认参数而不是硬凑。

用法：

    python -m agent.cosmos.world.calibration \
        --trace data/state/world_trace.jsonl \
        --out data/state/world_calibration.json \
        --model-out data/state/world_trigger_model.json
"""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from agent.cosmos.world.classifier import FEATURE_NAMES, TriggerClassifier
from agent.cosmos.world.trace import TraceRecord, read_traces
from core.config import get_settings
from core.logger import log
from core.timeutil import local_timezone

#: 相邻两轮超过这个间隔就不当作同一段因果
MAX_PAIR_GAP_SECONDS = 3600.0
#: 预测误差低于该值视为「上一轮结论成立」
DEFAULT_LABEL_ERROR = 0.25
#: 温度网格：0.5–5.0，步长 0.05；先粗后细的网格足够，不引入优化器依赖
TEMPERATURE_GRID: tuple[float, ...] = tuple(0.5 + 0.05 * i for i in range(91))
#: 显著性网格：0.05–0.95；低于 0.05 等于全部放行，高于 0.95 过于苛刻
SALIENCE_GRID: tuple[float, ...] = tuple(0.05 * i for i in range(1, 20))


@dataclass(frozen=True, slots=True)
class CalibrationReport:
    """一次离线校准的可回填结果。"""

    generated_at: str
    trace_path: str
    window_days: int
    records: int
    labeled: int
    label_source: str
    temperature: float
    min_salience: float
    per_trigger: dict[str, dict[str, float]]
    classifier: TriggerClassifier

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "generated_at": self.generated_at,
            "trace_path": self.trace_path,
            "window_days": self.window_days,
            "records": self.records,
            "labeled": self.labeled,
            "label_source": self.label_source,
            "temperature": self.temperature,
            "min_salience": self.min_salience,
            "per_trigger": self.per_trigger,
            "classifier": self.classifier.to_dict(),
        }


def calibrate(
    trace_path: str | Path,
    *,
    window_days: int = 14,
    min_samples: int = 20,
    label_error: float = DEFAULT_LABEL_ERROR,
    now: datetime | None = None,
) -> CalibrationReport:
    """读轨迹并产出温度、阈值、触发统计与分类器权重。"""
    records = read_traces(trace_path, window_days=window_days, now=now)
    pairs, source = _label_pairs(records, label_error, min_samples)
    current = now or datetime.now(local_timezone())
    if not pairs:
        log.warning(
            "没有可用于校准的轨迹样本，返回默认参数",
            轨迹=str(trace_path),
            窗口天数=window_days,
            记录数=len(records),
        )
        return CalibrationReport(
            generated_at=current.isoformat(),
            trace_path=str(trace_path),
            window_days=window_days,
            records=len(records),
            labeled=0,
            label_source="none",
            temperature=1.5,
            min_salience=0.35,
            per_trigger={},
            classifier=TriggerClassifier(),
        )

    temperature = fit_temperature(pairs)
    min_salience = fit_min_salience(pairs)
    per_trigger = summarize_triggers(pairs)
    classifier = train_classifier(pairs, trained_at=current.isoformat())
    return CalibrationReport(
        generated_at=current.isoformat(),
        trace_path=str(trace_path),
        window_days=window_days,
        records=len(records),
        labeled=len(pairs),
        label_source=source,
        temperature=temperature,
        min_salience=min_salience,
        per_trigger=per_trigger,
        classifier=classifier,
    )


def fit_temperature(pairs: Sequence[tuple[TraceRecord, float]]) -> float:
    """网格搜索温度，最小化置信度的对数损失。"""
    labels = {label for _, label in pairs}
    if len(labels) < 2:
        return 1.5
    best_temperature = 1.5
    best_loss = math.inf
    for temperature in TEMPERATURE_GRID:
        loss = 0.0
        for record, label in pairs:
            probability = _temperature_scale(record.confidence, temperature)
            loss -= label * math.log(max(probability, 1e-9)) + (1.0 - label) * math.log(
                max(1.0 - probability, 1e-9)
            )
        if loss < best_loss:
            best_loss = loss
            best_temperature = temperature
    return round(best_temperature, 2)


def fit_min_salience(pairs: Sequence[tuple[TraceRecord, float]]) -> float:
    """在显著性网格上最大化 F1；单一类别时保守回到默认阈值。

    全正样本说明「每轮预测都成立」，此时任何阈值都能拿到 100% 召回，
    F1 无法区分好坏。返回 0.05 会让几乎所有事件都触发推演，形成触发风暴；
    这里回到默认 0.35，宁可少触发一次。
    """
    usable = [(record, label) for record, label in pairs if record.salience > 0]
    if usable:
        pairs = usable
    positives = sum(1 for _, label in pairs if label >= 0.5)
    if positives == 0 or positives == len(pairs):
        return 0.35
    best_threshold = 0.35
    best_f1 = -1.0
    for threshold in SALIENCE_GRID:
        tp = fp = fn = 0
        for record, label in pairs:
            predicted = record.salience >= threshold
            actual = label >= 0.5
            if predicted and actual:
                tp += 1
            elif predicted and not actual:
                fp += 1
            elif not predicted and actual:
                fn += 1
        if tp == 0:
            continue
        precision = tp / (tp + fp)
        recall = tp / (tp + fn)
        f1 = 2 * precision * recall / max(precision + recall, 1e-9)
        if f1 > best_f1:
            best_f1 = f1
            best_threshold = threshold
    return round(best_threshold, 2)


def summarize_triggers(pairs: Sequence[tuple[TraceRecord, float]]) -> dict[str, dict[str, float]]:
    """按触发来源汇总样本量与标签率，用于决定是否停用某类触发。"""
    buckets: dict[str, list[tuple[TraceRecord, float]]] = {}
    for record, label in pairs:
        buckets.setdefault(record.trigger, []).append((record, label))
    summary: dict[str, dict[str, float]] = {}
    for trigger, items in buckets.items():
        errors = [
            record.prediction_error for record, _ in items if record.prediction_error is not None
        ]
        summary[trigger] = {
            "samples": float(len(items)),
            "positive_rate": sum(label for _, label in items) / len(items),
            "mean_salience": sum(record.salience for record, _ in items) / len(items),
            "mean_error": (sum(errors) / len(errors)) if errors else 0.0,
        }
    return summary


def train_classifier(
    pairs: Sequence[tuple[TraceRecord, float]],
    *,
    epochs: int = 400,
    learning_rate: float = 0.15,
    l2: float = 0.01,
    trained_at: str | None = None,
) -> TriggerClassifier:
    """全批量逻辑回归；特征只有十几个，训练在毫秒级。"""
    weights: dict[str, float] = {name: 0.0 for name in FEATURE_NAMES}
    # 手动刷新没有事件特征，只更新偏置会稀释真实信号，训练时直接跳过
    usable = [(record, label) for record, label in pairs if record.features]
    if usable:
        pairs = usable
    if not pairs:
        return TriggerClassifier(weights=weights, trained_at=trained_at)
    labels = {label for _, label in pairs}
    if len(labels) < 2:
        # 单一类别无法学习；给一个保守偏置，并标记退化，运行时退回规则。
        log.warning(
            "分类器训练样本只有单一类别，运行时将退回规则打分",
            样本数=len(pairs),
            标签=str(labels),
        )
        weights["bias"] = -1.0 if labels == {0.0} else 1.0
        return TriggerClassifier(
            weights=weights,
            trained_at=trained_at,
            samples=len(pairs),
            degenerate=True,
        )

    # 全批量梯度下降：样本量小、特征少，无需 mini-batch 或优化器。
    for _ in range(epochs):
        gradients: dict[str, float] = {name: 0.0 for name in FEATURE_NAMES}
        for record, label in pairs:
            features = record.features
            z = sum(weights.get(name, 0.0) * features.get(name, 0.0) for name in FEATURE_NAMES)
            probability = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))
            error = probability - label
            for name in FEATURE_NAMES:
                gradients[name] += error * features.get(name, 0.0)
        count = float(len(pairs))
        for name in FEATURE_NAMES:
            weights[name] -= learning_rate * (gradients[name] / count + l2 * weights[name])
    return TriggerClassifier(
        weights={name: round(value, 4) for name, value in weights.items()},
        trained_at=trained_at,
        samples=len(pairs),
    )


def _label_pairs(
    records: Sequence[TraceRecord],
    label_error: float,
    min_samples: int,
) -> tuple[list[tuple[TraceRecord, float]], str]:
    """只从「明确核对过」的预测误差生成标签。

    新轨迹用 `verified_predictions` 指回被核对的来源；旧轨迹没有这个字段时
    仍按相邻两条配对，但会标成 `adjacent_fallback`，不会被启动期当作可信
    校准回填。带行为维度分项是必要条件：只有链路误差的轨迹几乎总是低值，
    不能作为「结论是否成立」的标签。样本不足时不校准。
    """
    by_id = {record.inference_id: record for record in records if record.inference_id}
    pairs: list[tuple[TraceRecord, float]] = []
    used_legacy_fallback = False
    for index, following in enumerate(records):
        if following.prediction_error is None:
            continue
        if not _has_behavioral_dimension(following):
            continue
        label = 1.0 if following.prediction_error <= label_error else 0.0
        raw_sources = following.raw.get("verified_predictions")
        if "verified_predictions" in following.raw:
            # 新轨迹必须显式给出被核对的来源；字段存在但格式非法时不回退，
            # 避免把来源不明的误差重新当成可信标签。
            if not isinstance(raw_sources, list):
                continue
            sources = [
                by_id[identifier]
                for identifier in raw_sources
                if isinstance(identifier, str) and identifier in by_id
            ]
        elif index > 0:
            previous = records[index - 1]
            # 旧轨迹没有来源字段，只能按相邻两条配对；标成 fallback，启动期不回填。
            gap = (following.at - previous.at).total_seconds()
            if 0 <= gap <= MAX_PAIR_GAP_SECONDS:
                sources = [previous]
                used_legacy_fallback = True
            else:
                sources = []
        else:
            sources = []
        pairs.extend((source, label) for source in sources)
    if len(pairs) < min_samples:
        return [], "none"
    return pairs, "adjacent_fallback" if used_legacy_fallback else "verified_prediction"


def _has_behavioral_dimension(record: TraceRecord) -> bool:
    """轨迹里是否至少有一个「会变的行为维度」参与过误差。

    没有 `prediction_breakdown` 的旧轨迹不再当作可信标签：`prediction_error`
    曾经混入过信念误差，无法区分来源。
    """
    raw = record.raw.get("prediction_breakdown")
    if not isinstance(raw, dict) or not raw:
        return False
    return "online" in raw or "reply" in raw


def _temperature_scale(probability: float, temperature: float) -> float:
    bounded = min(1.0 - 1e-6, max(1e-6, probability))
    logit = math.log(bounded / (1.0 - bounded))
    return 1.0 / (1.0 + math.exp(-logit / max(1e-6, temperature)))


def _write_report(path: str | Path, report: CalibrationReport) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = target.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：产出校准报告，可选同时写分类器权重。"""
    parser = argparse.ArgumentParser(description="用 world_trace.jsonl 校准世界推理")
    _ = parser.add_argument("--trace", default="data/state/world_trace.jsonl")
    _ = parser.add_argument("--out", default="data/state/world_calibration.json")
    _ = parser.add_argument("--model-out", default=None)
    _ = parser.add_argument("--window-days", type=int, default=14)
    _ = parser.add_argument("--min-samples", type=int, default=20)
    _ = parser.add_argument("--label-error", type=float, default=DEFAULT_LABEL_ERROR)
    args = parser.parse_args(argv)
    trace = cast("str", args.trace)
    out = cast("str", args.out)
    model_out = cast("str | None", args.model_out)
    window_days = cast("int", args.window_days)
    min_samples = cast("int", args.min_samples)
    label_error = cast("float", args.label_error)

    report = calibrate(
        trace,
        window_days=window_days,
        min_samples=min_samples,
        label_error=label_error,
        # 与运行时同一来源；不从主机时区猜。
        now=datetime.now(ZoneInfo(get_settings().clock.tz)),
    )
    _write_report(out, report)
    if model_out:
        report.classifier.save(model_out)
    summary = (
        f"校准完成：records={report.records} labeled={report.labeled} "
        f"temperature={report.temperature} min_salience={report.min_salience} "
        f"source={report.label_source}"
    )
    log.info(
        "世界推理校准完成",
        轨迹=str(trace),
        报告=str(out),
        记录数=report.records,
        标注数=report.labeled,
        温度=report.temperature,
        显著性阈值=report.min_salience,
        标签来源=report.label_source,
    )
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CalibrationReport",
    "calibrate",
    "fit_min_salience",
    "fit_temperature",
    "main",
    "summarize_triggers",
    "train_classifier",
]
