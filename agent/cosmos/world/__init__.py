"""世界推理：运行时的 LLM 端口与离线校准工具。

`reasoning` 是桥接层使用的运行时端口；`ledger` 跨轮检查世界自洽性；
`trace` / `classifier` / `calibration` 只读 `world_trace.jsonl`，产出可回填
配置的 JSON。
"""

from agent.cosmos.world.classifier import (
    FEATURE_NAMES,
    TriggerClassifier,
    event_features,
)
from agent.cosmos.world.ledger import StateDelta, WorldStateLedger
from agent.cosmos.world.predictor import PredictionReliability
from agent.cosmos.world.trace import TraceRecord, read_traces

#: `rules` 故意不从包入口导入：它带 `python -m` 入口，预先导入会让 runpy 警告。
__all__ = [
    "FEATURE_NAMES",
    "PredictionReliability",
    "StateDelta",
    "TraceRecord",
    "TriggerClassifier",
    "WorldStateLedger",
    "event_features",
    "read_traces",
]
