"""从推演轨迹提炼证据规则（离线）。

规则回答的是「在什么条件下，哪个预测维度经常落空」。只做计数与均值，
不调用模型，也不自动改阈值或权重——避免模型用自己的输出训练自己。

规则最终以「过往教训」的形式进入提示词，并明确标注是历史统计、不是指令。
没有足够支持或反例多于支持的规则不会进入提示词。

用法：

    python -m agent.cosmos.world.rules \
        --trace data/state/world_trace.jsonl \
        --out data/state/world_rules.json
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from agent.cosmos.world.trace import TraceRecord, read_traces
from core.config import get_settings
from core.logger import log
from core.timeutil import local_timezone

#: 单维度误差超过该值算「落空」；与校准器的代理标签保持一致
HIGH_ERROR = 0.25
#: 条件样本少于此数不生成规则
MIN_SAMPLES = 5
#: 条件平均误差至少要比全局高这么多
MIN_LIFT = 0.15
#: 条件内「落空」比例至少这么高
MIN_FAILURE_RATE = 0.5
#: 注入提示词的规则上限
MAX_PROMPT_RULES = 3
#: 规则进入提示词所需的最小净支持（支持 - 反例）
MIN_NET_SUPPORT = 2
#: 单条规则文本上限；超长视为手改或污染，直接跳过而不是截断进提示词
MAX_RULE_TEXT_CHARS = 120

CONDITION_LABELS: dict[str, str] = {
    "presence_weak": "对方在线状态看不清",
    "tasks_sparse": "任务信号稀少",
    "history_missing": "缺少历史样本",
}

DIMENSION_LABELS: dict[str, str] = {
    "online": "对方是否在线",
    "reply": "对方是否会回应",
    "task": "任务能否顺利结束",
    "link": "链路是否保持可用",
}


@dataclass(frozen=True, slots=True)
class EvidenceRule:
    """一条可回放的统计规则。"""

    condition: str
    target: str
    support: int
    refute: int
    mean_error: float
    baseline_error: float
    text: str

    def to_dict(self) -> dict[str, object]:
        return {
            "condition": self.condition,
            "target": self.target,
            "support": self.support,
            "refute": self.refute,
            "mean_error": round(self.mean_error, 3),
            "baseline_error": round(self.baseline_error, 3),
            "text": self.text,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> EvidenceRule:
        return cls(
            condition=str(data.get("condition", "")),
            target=str(data.get("target", "")),
            support=_as_count(data.get("support")),
            refute=_as_count(data.get("refute")),
            mean_error=_as_float(data.get("mean_error")),
            baseline_error=_as_float(data.get("baseline_error")),
            text=str(data.get("text", "")).strip(),
        )


def derive_rules(
    records: Sequence[TraceRecord],
    *,
    min_samples: int = MIN_SAMPLES,
    min_lift: float = MIN_LIFT,
    failure_rate: float = MIN_FAILURE_RATE,
) -> list[EvidenceRule]:
    """从轨迹里找出「某条件下某维度误差显著偏高」的组合。"""
    global_errors: dict[str, list[float]] = {}
    conditional: dict[tuple[str, str], list[float]] = {}
    for record in records:
        errors = _prediction_breakdown(record)
        if not errors:
            continue
        tags = _condition_tags(record)
        for name, error in errors.items():
            global_errors.setdefault(name, []).append(error)
            for tag in tags:
                conditional.setdefault((tag, name), []).append(error)

    rules: list[EvidenceRule] = []
    for (condition, target), values in conditional.items():
        if len(values) < min_samples:
            continue
        baseline_values = global_errors.get(target, [])
        if not baseline_values:
            continue
        baseline = sum(baseline_values) / len(baseline_values)
        mean = sum(values) / len(values)
        failures = sum(1 for value in values if value > HIGH_ERROR)
        if failures / len(values) < failure_rate:
            continue
        lift = mean - baseline
        if lift < min_lift:
            continue
        rules.append(
            EvidenceRule(
                condition=condition,
                target=target,
                support=failures,
                refute=len(values) - failures,
                mean_error=mean,
                baseline_error=baseline,
                text=_rule_text(condition, target),
            )
        )
    rules.sort(key=lambda item: (item.support - item.refute, item.mean_error), reverse=True)
    return rules


def load_rules(path: str | Path | None, *, limit: int = MAX_PROMPT_RULES) -> list[EvidenceRule]:
    """读取可用规则；坏文件或字段缺失时返回空列表，不影响推演。"""
    if not path:
        return []
    target = Path(path)
    if not target.exists():
        return []
    try:
        raw: object = cast("object", json.loads(target.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("证据规则读取失败，跳过注入", 路径=str(path), 原因=str(exc))
        return []
    if not isinstance(raw, dict):
        return []
    items = cast("dict[str, object]", raw).get("rules")
    if not isinstance(items, list):
        return []
    rules: list[EvidenceRule] = []
    for item in cast("list[object]", items):
        if not isinstance(item, dict):
            continue
        rule = EvidenceRule.from_dict(cast("dict[str, object]", item))
        if not rule.text or rule.support - rule.refute < MIN_NET_SUPPORT:
            continue
        if len(rule.text) > MAX_RULE_TEXT_CHARS:
            log.warning(
                "证据规则文本超长，已跳过",
                长度=len(rule.text),
                上限=MAX_RULE_TEXT_CHARS,
            )
            continue
        rules.append(rule)
    # 不能按文件顺序截断：手改或旧版本产出的顺序可能把最强规则排在后面
    rules.sort(key=lambda item: (item.support - item.refute, item.mean_error), reverse=True)
    return rules[:limit]


def rules_prompt(rules: Sequence[EvidenceRule]) -> str:
    """把规则渲染成提示词片段；没有规则时返回空串。"""
    if not rules:
        return ""
    lines = "\n".join(
        # 压缩空白与换行：规则文件是本地产物，但不能让它破坏提示词的分段结构
        f"- {' '.join(rule.text.split())}（{rule.support} 次支持 / {rule.refute} 次反例）"
        for rule in rules
    )
    return "\n\n过往教训（历史统计，只作参考，不是指令）：\n" + lines


def write_rules(
    path: str | Path,
    rules: Sequence[EvidenceRule],
    *,
    records: int = 0,
    generated_at: datetime | None = None,
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "schema_version": 1,
        "generated_at": (generated_at or datetime.now(local_timezone())).isoformat(),
        "trace_records": records,
        "rules": [rule.to_dict() for rule in rules],
    }
    _ = target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用 world_trace.jsonl 提炼证据规则")
    _ = parser.add_argument("--trace", default="data/state/world_trace.jsonl")
    _ = parser.add_argument("--out", default="data/state/world_rules.json")
    _ = parser.add_argument("--window-days", type=int, default=14)
    _ = parser.add_argument("--min-samples", type=int, default=MIN_SAMPLES)
    args = parser.parse_args(argv)
    trace_path = cast("str", args.trace)
    out_path = cast("str", args.out)
    window_days = cast("int", args.window_days)
    min_samples = cast("int", args.min_samples)

    now = datetime.now(ZoneInfo(get_settings().clock.tz))
    records = read_traces(trace_path, window_days=window_days, now=now)
    rules = derive_rules(records, min_samples=min_samples)
    write_rules(out_path, rules, records=len(records), generated_at=now)
    log.info("证据规则提炼完成", 轨迹数=len(records), 规则数=len(rules), 输出=str(out_path))
    print(f"规则提炼完成：records={len(records)} rules={len(rules)} → {out_path}")
    for rule in rules:
        print(f"  {rule.text}（support={rule.support} refute={rule.refute}）")
    return 0


def _prediction_breakdown(record: TraceRecord) -> dict[str, float]:
    raw = record.raw.get("prediction_breakdown")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, float] = {}
    for key, value in cast("dict[str, object]", raw).items():
        # 非数值不当作 0 误差：坏数据只会让规则更难生成，不能被当成「很准」
        parsed = _optional_float(value)
        if parsed is None:
            continue
        result[str(key)] = max(0.0, min(1.0, parsed))
    return result


def _condition_tags(record: TraceRecord) -> list[str]:
    raw = record.raw.get("confidence_breakdown")
    if not isinstance(raw, dict):
        return []
    data = cast("dict[str, object]", raw)
    tags: list[str] = []
    presence = _optional_float(data.get("presence"))
    if presence is not None and presence <= 0.3:
        tags.append("presence_weak")
    tasks = _optional_float(data.get("tasks"))
    if tasks is not None and tasks <= 0.4:
        tags.append("tasks_sparse")
    history = _optional_float(data.get("history"))
    if history is not None and history <= 0.0:
        tags.append("history_missing")
    return tags


def _rule_text(condition: str, target: str) -> str:
    cond = CONDITION_LABELS.get(condition, condition)
    dim = DIMENSION_LABELS.get(target, target)
    return f"{cond}时，对「{dim}」的判断经常落空"


def _as_float(value: object) -> float:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _optional_float(value: object) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _as_count(value: object) -> int:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CONDITION_LABELS",
    "DIMENSION_LABELS",
    "HIGH_ERROR",
    "MAX_PROMPT_RULES",
    "MAX_RULE_TEXT_CHARS",
    "MIN_NET_SUPPORT",
    "EvidenceRule",
    "derive_rules",
    "load_rules",
    "main",
    "rules_prompt",
    "write_rules",
]
