"""世界推理桥：喂数据、搬结论。

设计 07 章的硬约束：

- 世界推理不注册、不占桌面、不可被调度；它只收到聚合信号，拿不到消息原文。
- 触发有显著性门控与合并窗口：一次状态抖动会连带多个事件，不合并就会连环触发。
- 超时 / 抛错 / 返回非法结构都只影响本次推演，主链路不阻塞。
- `view()` 过期仍返回旧结果并标 `stale=True`——旧的参考比没有参考好。

优化后新增四层：

- 触发层：规则显著性打分 + 动态窗口（`world_trigger.py`）；
- 信念层：`BeliefState` 延续上一轮结论，不再每次从零推断；
- 校准层：置信度分解、证据接地校验与推演轨迹落盘。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar, cast, override

from agent.cosmos.contracts import (
    ActionChoice,
    ActionWindow,
    AgentSignals,
    AliyaContext,
    BeliefState,
    HistoryPattern,
    Hypothesis,
    LinkSignal,
    LinkState,
    OutcomeSignal,
    PresenceSignal,
    PresenceSnapshot,
    ReachablePlace,
    SelfState,
    ShipSignal,
    TaskSignal,
    TaskSignals,
    TimeSignal,
    VoyageSignal,
    WorldInference,
    WorldInferenceDigest,
    WorldInferenceEvent,
    WorldInput,
    WorldOutcomeReport,
    WorldPrediction,
    WorldTrendPoint,
)
from agent.cosmos.contracts.ship import (
    WORLD_REACHABLE_MINUTES,
    ShipGraph,
    load_ship,
)
from agent.cosmos.services.presence import PresenceService
from agent.cosmos.services.registry import AgentRegistryService
from agent.cosmos.services.runtime import AgentRuntimeService
from agent.cosmos.services.world_policy import WorldActionSelector, load_action_utilities
from agent.cosmos.services.world_trigger import TriggerKind, TriggerScore, WorldTriggerPolicy
from agent.cosmos.transport import BusService, WorldReasoningPort
from agent.cosmos.world.ledger import StateDelta, WorldStateLedger
from agent.cosmos.world.predictor import PredictionReliability
from agent.cosmos.world.reasoning import LLMWorldReasoningPort
from core.config import AgentSettings, AgentWorldSettings
from core.llm import LLMService
from core.service import ClockService, Service

#: 单条文本上限（07 章 4.1）
#: snapshot 实测常在 150 字上下，按 120 截断会丢半句，故放宽到 200；
#: 假设陈述保持 120：它要进决策输入，越长越容易失真。
SNAPSHOT_MAX_CHARS = 200
STATEMENT_MAX_CHARS = 120

#: 截断时优先落在这些句末标点上，避免半句话进提示词
_SENTENCE_ENDS: tuple[str, ...] = ("。", "！", "？", "；", "…", "!", "?", ";")


def _clip_text(text: str, limit: int) -> str:
    """截到 limit 以内，并尽量停在句末；句界太靠前时按预算硬切。

    只认「靠后的句界」：若第一句很短、后面再没有标点，停在那里会把
    一段 100 多字的内容砍成几个字，比半句话更糟。
    """
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(mark) for mark in _SENTENCE_ENDS) + 1
    return head[:cut] if cut >= max(1, limit // 2) else head


#: 连续失败几次后暂停自动触发
FAILURE_LIMIT = 3

#: 输入指纹缓存最多保留多少份
CACHE_SIZE = 32

#: 静默巡检周期：秒级精度足够，避免每个阈值都挂一个定时器
SILENCE_TICK_SECONDS = 60.0

#: 侵入性行动：置信度不足时必须降级为观察，不能拿猜测去打扰
INTRUSIVE_ACTIONS: frozenset[str] = frozenset({"check_in", "offer_help", "notify", "act"})

#: 预测误差分项权重：在线与回话最能反映「世界是否按预期走」
SURPRISE_WEIGHTS: dict[str, float] = {
    "online": 0.35,
    "reply": 0.30,
    "task": 0.20,
    "link": 0.15,
}

#: 预测误差的可评估窗口：超过预测时域两倍就不再算「这一轮预测的错」
SURPRISE_MIN_WINDOW_MINUTES = 10.0

#: 预测时域上限（分钟），与契约 WorldPrediction.horizon_minutes 的上限对齐
PREDICTION_MAX_HORIZON_MINUTES = 240

#: 预测允许核对的最长年龄（分钟）：时域的两倍
PREDICTION_MAX_AGE_MINUTES = PREDICTION_MAX_HORIZON_MINUTES * 2

#: 待核对预测队列上限；覆盖高频推演下同时等待到时域的预测
PREDICTION_QUEUE_SIZE = 32

#: 最近对外行动保留条数；reply_prob 核对时只认窗口内实际发出的行动
RECENT_SENT_SIZE = 128

#: 预测核对状态的持久化文件名（位于 state_dir）
PREDICTION_STATE_FILENAME = "world_predictions.json"

#: 趋势轨迹保留的最近观测条数
TREND_POINTS = 8

#: 视为「开口」的行动类型：只有这些行动的发出记录才能核对 reply_prob
SPEAKING_ACTIONS: frozenset[str] = frozenset({"check_in", "offer_help", "notify", "act"})

#: 好奇心触发的每小时滑动窗口
CURIOSITY_WINDOW_SECONDS = 3600.0

#: 校准报告回填的显著性下限：低于它会让几乎所有事件都触发推演
MIN_CALIBRATED_SALIENCE = 0.2

#: 证据权重的默认分配；某类信号缺失时自然拉低置信度
EVIDENCE_WEIGHTS: dict[str, float] = {
    "time": 0.15,
    "presence": 0.30,
    "tasks": 0.20,
    "history": 0.20,
}


@dataclass(frozen=True, slots=True)
class _PendingPrediction:
    """一条尚未到核对时域的预测，保留来源与生成时间以便跨轮对账。"""

    prediction: WorldPrediction
    generated_at: datetime
    inference_id: str


class WorldBridgeService(Service):
    """组装 `WorldInput`、调用端口、维护信念与缓存。"""

    name: ClassVar[str] = "cosmos.world"
    dependencies: ClassVar[tuple[type[Service], ...]] = (
        ClockService,
        PresenceService,
        AgentRuntimeService,
        AgentRegistryService,
        BusService,
        LLMService,
    )

    def __init__(
        self,
        clock: ClockService,
        presence: PresenceService,
        runtime: AgentRuntimeService,
        registry: AgentRegistryService,
        bus: BusService,
        llm: LLMService,
        config: AgentSettings,
    ) -> None:
        super().__init__()
        self._clock: ClockService = clock
        self._presence: PresenceService = presence
        self._runtime: AgentRuntimeService = runtime
        self._registry: AgentRegistryService = registry
        self._bus: BusService = bus
        self._llm: LLMService = llm
        self._config: AgentSettings = config
        self._world: AgentWorldSettings = config.cosmos.world
        self._policy: WorldTriggerPolicy = WorldTriggerPolicy(self._world)
        self._selector: WorldActionSelector = WorldActionSelector(
            horizon=self._world.policy.horizon,
            discount=self._world.policy.discount,
            utilities=load_action_utilities(self._world.policy.action_weights_path),
        )

        self._port: WorldReasoningPort | None = None
        #: 轻量路径端口：只换短提示词；注入端口时与 _port 相同
        self._light_port: WorldReasoningPort | None = None
        #: 本轮实际走的路径（full / light），写进轨迹便于观察分级效果
        self._last_route: str = "full"
        self._inference: WorldInference | None = None
        self._degraded: bool = False
        self._belief: BeliefState | None = None
        self._revision: int = 0
        #: 跨轮实体集合：用来发现「任务凭空消失」「她瞬移」这类世界不一致
        self._ledger: WorldStateLedger = WorldStateLedger()
        #: 按维度维护预测可靠度；长期不准的维度会退出 surprise
        raw_predictor_path = self._world.calibration.predictor_path
        self._predictor_path: Path = (
            Path(raw_predictor_path)
            if raw_predictor_path
            else Path(config.cosmos.contract.state_dir) / "world_predictor.json"
        )
        self._predictor: PredictionReliability = PredictionReliability(
            decay=self._world.calibration.predictor_decay,
            min_reliability=self._world.calibration.predictor_min_reliability,
            min_samples=self._world.calibration.predictor_min_samples,
        )
        self._predictor_dirty: bool = False

        self._aliya_context: AliyaContext | None = None
        #: 船图是只读事实；延迟到第一次需要时加载，world 关闭时不碰文件
        self._ship: ShipGraph | None = None
        self._link_provider: Callable[[], LinkState] = lambda: "up"
        self._link_since_provider: Callable[[], int] | None = None
        self._queue_provider: Callable[[], tuple[int, int]] = lambda: (0, 0)
        self._last_aliya_provider: Callable[[], datetime | None] | None = None
        self._history_provider: Callable[[], HistoryPattern] | None = None
        self._last_online: str = "unknown"

        self._last_run_perf: float | None = None
        self._last_salience: float | None = None
        self._last_silence_threshold: int = 0
        self._failures: int = 0
        self._backoff_until: float | None = None
        self._running: bool = False
        self._dirty: bool = False
        self._dirty_trigger: TriggerKind = "tick"
        self._dirty_features: dict[str, float] | None = None

        self._pending_handle: asyncio.TimerHandle | None = None
        self._pending_deadline: float | None = None
        self._pending_trigger: TriggerKind = "tick"
        self._pending_salience: float = 0.0
        self._pending_features: dict[str, float] | None = None
        self._recent_triggers: dict[str, float] = {}

        self._cache: dict[str, tuple[WorldInference, float]] = {}
        self._cache_order: deque[str] = deque()
        self._trace_path: Path = Path(config.cosmos.contract.state_dir) / "world_trace.jsonl"
        #: 行动结果轨迹：sent / judged 两种记录，供离线归因
        self._outcome_path: Path = Path(
            config.cosmos.world.outcome.path
            or (Path(config.cosmos.contract.state_dir) / "world_outcome.jsonl")
        )
        self._prediction_state_path: Path = (
            Path(config.cosmos.contract.state_dir) / PREDICTION_STATE_FILENAME
        )
        #: 已执行但尚未判定回应的行动
        self._pending_outcomes: deque[WorldOutcomeReport] = deque(
            maxlen=config.cosmos.world.outcome.max_pending
        )
        #: 最近实际发出的对外行动；预测到时域后用它判断 reply_prob 是否有条件可核对
        self._recent_sent: deque[WorldOutcomeReport] = deque(maxlen=RECENT_SENT_SIZE)
        #: 结果文件可能被 record_outcome 与判定流程并发写，串行化追加
        self._outcome_lock: threading.Lock = threading.Lock()
        self._prediction_state_lock: threading.Lock = threading.Lock()
        #: 预测状态写盘串行化：保证快照顺序与落盘顺序一致，避免旧快照覆盖新状态
        self._prediction_state_async_lock: asyncio.Lock = asyncio.Lock()

        #: 尚未到核对时域的预测；高频推演不会把上一条预测冲掉
        self._pending_predictions: deque[_PendingPrediction] = deque(maxlen=PREDICTION_QUEUE_SIZE)
        #: 已核对或已过期的预测来源；防止同一来源被重复入队
        self._consumed_predictions: deque[str] = deque(maxlen=64)
        #: 本轮实际核对了哪些来源的预测，写入轨迹供校准精确配对
        self._last_verified_predictions: tuple[str, ...] = ()
        #: 最近几次观测的压缩轨迹；相同状态只更新时间戳
        self._trend: deque[WorldTrendPoint] = deque(maxlen=TREND_POINTS)

        #: 上一轮选中的行动；写进轨迹用于「行动 → surprise」归因
        self._last_action: str | None = None
        #: 好奇心触发的滑动窗口时间戳
        self._curiosity_calls: deque[float] = deque()

        self._active: bool = False
        self._tasks: set[asyncio.Task[object]] = set()

    # ---------- 生命周期 ----------

    def set_port(self, port: WorldReasoningPort) -> None:
        """注入推理端口（测试或部署方替换实现）。"""
        self._port = port
        # 自定义端口统一处理所有路径，不区分完整/轻量。
        self._light_port = port

    def _ensure_port(self) -> WorldReasoningPort:
        """未注入时使用内置 LLM 端口。"""
        if self._port is None:
            self._port = LLMWorldReasoningPort(self._llm, self._world)
        return self._port

    def _ensure_light_port(self) -> WorldReasoningPort:
        """未注入时使用内置轻量 LLM 端口；复用全局端点与模型，只换短提示词。"""
        if self._light_port is None:
            self._light_port = LLMWorldReasoningPort(self._llm, self._world, light=True)
        return self._light_port

    def _is_light_trigger(self, trigger: TriggerKind, salience: float | None) -> bool:
        """判断本次触发是否走轻量路径。

        tick / 好奇心始终轻量；手动刷新始终完整；其余事件按显著性阈值决定。
        """
        if trigger in {"tick", "curiosity"}:
            return True
        if trigger == "manual":
            return False
        return salience is not None and salience < self._world.llm.light_below_salience

    def _port_for(self, trigger: TriggerKind, salience: float | None) -> WorldReasoningPort:
        if self._is_light_trigger(trigger, salience):
            return self._ensure_light_port()
        return self._ensure_port()

    def set_link_provider(self, provider: Callable[[], LinkState]) -> None:
        """注入链路状态读取器，避免与 TerminalService 构造器循环依赖。"""
        self._link_provider = provider

    def set_link_since_provider(self, provider: Callable[[], int]) -> None:
        """注入「当前链路状态已持续多少分钟」读取器。"""
        self._link_since_provider = provider

    def set_queue_provider(self, provider: Callable[[], tuple[int, int]]) -> None:
        """注入积压条数读取器：(用户消息数, Aliya 待发消息数)。"""
        self._queue_provider = provider

    def set_last_aliya_provider(self, provider: Callable[[], datetime | None]) -> None:
        """注入 Aliya 最近发消息时间读取器。"""
        self._last_aliya_provider = provider

    def set_history_provider(self, provider: Callable[[], HistoryPattern]) -> None:
        """注入历史画像读取器；由装配层接 `TerminalService.history_pattern`。"""
        self._history_provider = provider

    def history_window_days(self) -> int:
        """世界推理侧希望的历史窗口，由装配层传给终端统计。"""
        return self._world.history.window_days

    @override
    async def start(self) -> None:
        """关闭时不建端口、不注册定时器；开启时装配 LLM 推理端口。"""
        if self._active or not self._world.enabled:
            return
        self._apply_calibration_report()
        port = self._ensure_port()
        if isinstance(port, LLMWorldReasoningPort):
            fields: dict[str, object] = {
                "模型": port.model_name or self._llm.chat_model,
                "地址": self._llm.chat_base_url,
                "轻量阈值": self._world.llm.light_below_salience,
            }
            if self._llm.available("chat"):
                self.log.info("世界推理使用 LLM", face=None, **fields)
            else:
                self.log.warning(
                    "世界推理使用 LLM，但 llm.chat 未配置 api_key；推演会失败并按降级策略处理",
                    face=None,
                    **fields,
                )
        self._active = True
        # 结果文件可能到 2MB，放到线程里读；赋值回主线程，避免与 record_outcome 竞争
        restored = await asyncio.to_thread(self._read_pending_outcomes)
        if restored:
            self._pending_outcomes = restored
            self.log.info("已恢复待判定的世界行动", 数量=len(restored))
        # 可靠度在线程里恢复；阈值始终以本次配置为准，旧文件不能覆盖
        restored_predictor = await asyncio.to_thread(
            PredictionReliability.from_path, self._predictor_path
        )
        restored_predictor.decay = self._predictor.decay
        restored_predictor.min_reliability = self._predictor.min_reliability
        restored_predictor.min_samples = self._predictor.min_samples
        self._predictor = restored_predictor
        restored_predictions, restored_sent = await asyncio.to_thread(self._read_prediction_state)
        if restored_predictions:
            self._pending_predictions = restored_predictions
        if restored_sent:
            self._recent_sent = restored_sent
        if restored_predictions or restored_sent:
            self.log.info(
                "已恢复预测核对状态",
                待核对预测=len(restored_predictions),
                发送记录=len(restored_sent),
            )
        try:
            self._trace_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log.warning("推演轨迹目录创建失败", 原因=str(exc))
        self._spawn(self._tick_loop())
        self._spawn(self._silence_loop())
        self._spawn(self._curiosity_loop())
        self._spawn(self._consume_events())

    @override
    async def stop(self) -> None:
        if not self._active:
            return
        self._active = False
        if self._pending_handle is not None:
            self._pending_handle.cancel()
            self._pending_handle = None
        tasks = list(self._tasks)
        for task in tasks:
            _ = task.cancel()
        if tasks:
            _ = await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        await self._persist_predictor()
        await self._persist_prediction_state()

    def _apply_calibration_report(self) -> None:
        """读取离线校准报告，回填温度与显著性阈值。

        报告不存在、字段非法、样本不足或标签来源不可信时保持配置原值，
        不阻断启动。
        """
        raw_path = self._world.calibration.report_path
        if not raw_path:
            return
        path = Path(raw_path)
        if not path.exists():
            return
        try:
            raw: object = cast(object, json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as exc:
            self.log.warning("世界校准报告读取失败", 路径=raw_path, 原因=str(exc))
            return
        if not isinstance(raw, dict):
            self.log.warning("世界校准报告结构非法", 路径=raw_path)
            return
        data = cast(dict[str, object], raw)
        labeled = data.get("labeled")
        if (
            isinstance(labeled, bool)
            or not isinstance(labeled, (int, float))
            or int(labeled) < self._world.calibration.report_min_samples
        ):
            self.log.info(
                "世界校准报告样本不足，暂不回填",
                路径=raw_path,
                已标注=labeled,
                至少需要=self._world.calibration.report_min_samples,
            )
            return
        label_source = data.get("label_source")
        if label_source != "verified_prediction":
            self.log.info(
                "世界校准报告标签来源不可信，暂不回填",
                路径=raw_path,
                标签来源=label_source,
            )
            return
        temperature = data.get("temperature")
        min_salience = data.get("min_salience")
        # 只接受安全范围内的数值：异常报告不应把配置改成 0 温度或负阈值。
        applied: list[str] = []
        if (
            isinstance(temperature, (int, float))
            and not isinstance(temperature, bool)
            and 0.1 <= float(temperature) <= 10
        ):
            self._world.calibration.temperature = float(temperature)
            applied.append(f"temperature={temperature}")
        if (
            isinstance(min_salience, (int, float))
            and not isinstance(min_salience, bool)
            and MIN_CALIBRATED_SALIENCE <= float(min_salience) <= 1
        ):
            self._world.triggers.min_salience = float(min_salience)
            applied.append(f"min_salience={min_salience}")
        if applied:
            self.log.info("世界推理校准已应用", 字段="、".join(applied))

    # ---------- 读写 ----------

    async def set_aliya_context(self, ctx: AliyaContext | None) -> None:
        """只存不解读；None 表示清除。"""
        self._aliya_context = ctx

    async def record_outcome(self, report: WorldOutcomeReport) -> None:
        """记录一次已执行的行动；是否得到回应由下一轮观测判定。

        Aliya 只报「我执行了哪个建议」，不自报效果：自我评价会把
        「发出去了」误当成「起作用了」，学出来的权重只会自我强化。
        """
        if not self._world.enabled or not self._world.outcome.enabled or not report.executed:
            return
        duplicate = any(
            item.inference_id == report.inference_id
            and item.action == report.action
            and item.sent_at == report.sent_at
            for item in self._pending_outcomes
        )
        if duplicate:
            return
        # 无论是否还在等待判定，只要确实发出过就保留下来：预测核对 reply_prob
        # 需要知道窗口内有没有实际开口，而不只是「有没有未判定的行动」。
        self._recent_sent.append(report)
        if len(self._pending_outcomes) >= self._world.outcome.max_pending:
            # deque 会自动丢最旧的一条；至少让运维看到「样本正在失衡」。
            self.log.warning(
                "待判定行动已满，最旧记录将被挤出",
                上限=self._world.outcome.max_pending,
            )
        self._pending_outcomes.append(report)
        record: dict[str, object] = {
            "schema_version": 1,
            "kind": "sent",
            "inference_id": report.inference_id,
            "action": report.action,
            "origin": report.origin,
            "at": report.sent_at.isoformat(),
        }
        try:
            await asyncio.to_thread(self._append_outcomes, [record])
        except Exception as exc:
            self.log.warning("行动结果写盘失败", 原因=str(exc))
        await self._persist_prediction_state()
        self.log.info(
            "世界行动已执行，等待回应判定",
            行动=report.action,
            来源=report.origin,
            推演=report.inference_id,
        )

    def _restore_pending_outcomes(self) -> None:
        """重启后恢复「已发送但未判定」的行动；测试与同步入口用。"""
        pending = self._read_pending_outcomes()
        if pending:
            self._pending_outcomes = pending
            self.log.info("已恢复待判定的世界行动", 数量=len(pending))

    def _read_pending_outcomes(self) -> deque[WorldOutcomeReport]:
        """从结果文件重建待判定队列；纯读，不修改实例。

        pending 只在内存里，重启会让 JSONL 中的 sent 永远等不到 judged；
        从最近两倍回应窗口内恢复，太旧的记录不再判定，避免拿今天的状态
        去评价几天前的行动。
        """
        limit = self._world.outcome.max_pending
        path = self._outcome_path
        window = self._world.outcome.reply_window_minutes * 60
        now = self._clock.now()
        sent: dict[tuple[str, str, str], str] = {}
        # judged 的 at 是判定时间，和 sent 的发送时间不同；只能按前两项配对
        judged: set[tuple[str, str]] = set()
        lines: list[str] = []
        # 轮转后的 .1 里可能有刚发送、还没判定的记录，重启时一起读
        for candidate in (path.with_name(f"{path.name}.1"), path):
            if not candidate.exists():
                continue
            try:
                lines.extend(candidate.read_text(encoding="utf-8").splitlines())
            except OSError as exc:
                self.log.warning(
                    "行动结果读取失败，跳过恢复",
                    路径=str(candidate),
                    原因=str(exc),
                )
        if not lines:
            return deque(maxlen=limit)
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                raw: object = cast("object", json.loads(text))
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            data = cast("dict[str, object]", raw)
            key = (
                str(data.get("inference_id", "")),
                str(data.get("action", "")),
                str(data.get("at", "")),
            )
            if data.get("kind") == "sent" and key[0]:
                sent[key] = str(data.get("origin") or "proactive")
            elif data.get("kind") == "judged":
                judged.add((key[0], key[1]))
        restored: list[WorldOutcomeReport] = []
        for (inference_id, action, at), origin in sent.items():
            if (inference_id, action) in judged:
                continue
            try:
                sent_at = datetime.fromisoformat(at)
            except ValueError:
                continue
            if sent_at.tzinfo is None:
                sent_at = sent_at.replace(tzinfo=UTC)
            if (now - sent_at).total_seconds() > window * 2:
                continue
            try:
                restored.append(
                    WorldOutcomeReport.model_validate(
                        {
                            "inference_id": inference_id,
                            "action": action,
                            "origin": origin,
                            "sent_at": sent_at,
                        }
                    )
                )
            except ValueError:
                continue
        restored.sort(key=lambda item: item.sent_at)
        return deque(restored[-limit:], maxlen=limit)

    def view(self) -> WorldInference | None:
        """缓存视图；过期或上次失败时标 `stale=True`。"""
        if self._inference is None:
            return None
        age = (self._clock.now() - self._inference.generated_at).total_seconds()
        stale = self._degraded or age > self._inference.ttl_seconds
        if stale == self._inference.stale:
            return self._inference
        return self._inference.model_copy(update={"stale": stale})

    async def refresh(
        self,
        *,
        force: bool = False,
        trigger: TriggerKind | None = None,
        salience: float | None = None,
        features: dict[str, float] | None = None,
        reuse: bool = False,
    ) -> WorldInference | None:
        """触发一次推演；未启用或处于合并窗口时返回缓存。

        `force` 只绕过节流与退避；`reuse` 才表示允许命中指纹缓存。
        事件触发应传 `reuse=True`，显式刷新可保持 `False` 以拿到新结果。
        """
        if not self._world.enabled:
            return None
        if not force and (self._in_window(salience) or self._in_backoff()):
            return self.view()
        if self._running:
            self._dirty = True
            if trigger is not None:
                self._dirty_trigger = trigger
            if features is not None:
                self._dirty_features = features
            return self.view()

        self._running = True
        resolved: TriggerKind = trigger or ("manual" if force else "tick")
        # 非强制刷新默认允许复用；强制刷新默认拿新结果，只有调用方显式
        # 传 reuse=True（事件链路 / refresh_world）时才复用。
        allow_reuse = reuse or not force
        try:
            input_payload = self._with_trend(self._assemble())
            # 每轮都推进账本：即使端口随后失败，世界变化也已被记录，
            # 下一轮不会把「失败期间消失的实体」误判成一次性丢失。
            state_delta = self._ledger.observe(input_payload)
            # 推演前先结算上一批行动：这一轮观测正好用来判断「有没有被回应」。
            await self._judge_and_flush(input_payload)
            fingerprint = _fingerprint(input_payload)

            if allow_reuse:
                cached = self._cache_get(fingerprint)
                if cached is not None and not self._has_due_prediction(input_payload.generated_at):
                    # 同指纹的旧结论不能把 revision/generated_at 回退，否则下一轮
                    # 预测对账会以更老的实例为基准，年龄变大后直接跳过误差计算。
                    if self._inference is None or cached.revision >= self._inference.revision:
                        self._inference = cached
                    # 命中缓存说明输入没变、结论仍可用；上次调用的失败不再影响新鲜度。
                    # 失败计数与退避不清：缓存命中不代表端点已经恢复。
                    self._degraded = False
                    return self.view()

            light = self._is_light_trigger(resolved, salience)
            self._last_route = "light" if light else "full"
            port = self._port_for(resolved, salience)
            try:
                async with asyncio.timeout(self._world.infer_timeout_seconds):
                    raw = await port.infer(input_payload)
            except Exception as exc:
                self._on_failure(exc)
                return self.view()

            inference = self._validate(raw)
            if inference is None:
                self._on_failure(ValueError("返回结构非法"))
                return self.view()

            enriched = self._enrich(inference, input_payload, state_delta)
            enriched = enriched.model_copy(
                update={"revision": self._next_revision(), "stale": False}
            )
            await self._commit(
                enriched,
                resolved,
                fingerprint,
                salience=salience,
                features=features,
            )
            await self._persist_prediction_state()
            self._degraded = False
            self._failures = 0
            self._backoff_until = None
            return enriched
        finally:
            self._running = False
            self._last_run_perf = asyncio.get_running_loop().time()
            if salience is not None:
                self._last_salience = salience
            if self._dirty:
                self._dirty = False
                dirty_features = self._dirty_features
                self._dirty_features = None
                # stop() 取消任务时 finally 仍会走到这里：不能再派生孤儿任务
                if self._active:
                    self._spawn(
                        self.refresh(
                            force=True,
                            trigger=self._dirty_trigger,
                            salience=self._last_salience,
                            features=dirty_features,
                            reuse=True,
                        )
                    )

    # ---------- 内部：触发门控 ----------

    async def on_event(self, kind: TriggerKind, payload: dict[str, object] | None = None) -> bool:
        """事件入口：打分、去重、窗口合并，再决定是否推演。

        返回本次是否真正发起了一次推演；被门控/合并/退避吞掉时返回 False，
        好奇心预算只对真正发起的推演计费。
        """
        if not self._active:
            return False
        score = self._policy.score(kind, payload)
        if score is None:
            return False
        if self._is_duplicate(kind, score, payload):
            return False
        features = self._policy.features(kind, payload)
        if self._running:
            self._dirty = True
            self._dirty_trigger = kind
            self._dirty_features = features
            return False
        if self._in_backoff():
            return False

        remaining = self._window_remaining(score.salience)
        if remaining > 0:
            self._schedule_pending(kind, score.salience, remaining, features)
            return False
        _ = await self.refresh(
            force=True,
            trigger=kind,
            salience=score.salience,
            features=features,
            reuse=True,
        )
        return True

    def _is_duplicate(
        self,
        kind: TriggerKind,
        score: TriggerScore,
        payload: dict[str, object] | None,
    ) -> bool:
        now = asyncio.get_running_loop().time()
        key = self._policy.dedupe_key(kind, payload)
        last = self._recent_triggers.get(key)
        # 去重冷却取合并窗口的一半，最少 5 秒：既吸收同一次状态抖动的连锁事件，
        # 又不会把真正的连续翻转（在线→离线→在线）吞掉。
        cooldown = max(5.0, self._policy.window_seconds(score.salience) / 2)
        if last is not None and now - last < cooldown:
            return True
        self._recent_triggers[key] = now
        if len(self._recent_triggers) > 128:
            cutoff = now - max(300.0, cooldown)
            self._recent_triggers = {
                item: stamp for item, stamp in self._recent_triggers.items() if stamp >= cutoff
            }
        return False

    def _window_remaining(self, salience: float) -> float:
        if self._last_run_perf is None:
            return 0.0
        window = self._policy.window_seconds(salience)
        return max(0.0, window - (asyncio.get_running_loop().time() - self._last_run_perf))

    def _schedule_pending(
        self,
        kind: TriggerKind,
        salience: float,
        delay: float,
        features: dict[str, float] | None,
    ) -> None:
        """合并窗口内的事件：只保留最早的一次补发。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + delay
        if (
            self._pending_handle is not None
            and self._pending_deadline is not None
            and self._pending_deadline <= deadline
        ):
            return
        if self._pending_handle is not None:
            self._pending_handle.cancel()
        self._pending_trigger = kind
        self._pending_salience = salience
        self._pending_features = features
        self._pending_deadline = deadline
        self._pending_handle = loop.call_later(delay, self._flush_pending)

    def _flush_pending(self) -> None:
        self._pending_handle = None
        self._pending_deadline = None
        kind = self._pending_trigger
        salience = self._pending_salience
        features = self._pending_features
        self._pending_features = None
        self._spawn(self.refresh(force=True, trigger=kind, salience=salience, features=features))

    def _in_window(self, salience: float | None = None) -> bool:
        if self._last_run_perf is None:
            return False
        window = self._policy.window_seconds(
            self._world.triggers.min_salience if salience is None else salience
        )
        elapsed = asyncio.get_running_loop().time() - self._last_run_perf
        return elapsed < window

    def _in_backoff(self) -> bool:
        if self._backoff_until is None:
            return False
        return asyncio.get_running_loop().time() < self._backoff_until

    def _on_failure(self, exc: BaseException) -> None:
        self._failures += 1
        self._degraded = True
        self.log.warning(
            "世界推理失败，保留旧结果",
            错误类型=type(exc).__name__,
            连续失败=self._failures,
        )
        if self._failures >= FAILURE_LIMIT:
            self._backoff_until = (
                asyncio.get_running_loop().time() + self._world.failure_backoff_seconds
            )
            self._failures = 0

    # ---------- 内部：缓存与提交 ----------

    def _next_revision(self) -> int:
        return max(self._revision, self._inference.revision if self._inference else 0) + 1

    def _cache_get(self, fingerprint: str) -> WorldInference | None:
        cached = self._cache.get(fingerprint)
        if cached is None:
            return None
        inference, created = cached
        # 缓存与结果 TTL 保持一致：过期缓存不应被当成新鲜结论返回。
        if asyncio.get_running_loop().time() - created > self._world.ttl_seconds:
            _ = self._cache.pop(fingerprint, None)
            return None
        return inference

    def _cache_put(self, fingerprint: str, inference: WorldInference) -> None:
        self._cache[fingerprint] = (
            inference,
            asyncio.get_running_loop().time(),
        )
        if fingerprint in self._cache_order:
            self._cache_order.remove(fingerprint)
        self._cache_order.append(fingerprint)
        while len(self._cache_order) > CACHE_SIZE:
            stale = self._cache_order.popleft()
            _ = self._cache.pop(stale, None)

    async def _commit(
        self,
        inference: WorldInference,
        trigger: TriggerKind,
        fingerprint: str,
        *,
        salience: float | None,
        features: dict[str, float] | None,
    ) -> None:
        self._inference = inference
        self._revision = max(self._revision, inference.revision)
        self._cache_put(fingerprint, inference)
        event = WorldInferenceEvent(
            inference=inference,
            stale=False,
            age_seconds=0.0,
            trigger=trigger,
        )
        previous_action = self._last_action
        _ = await self._bus.events.publish("world.inference", event)
        await self._trace(
            inference,
            trigger,
            fingerprint,
            salience or 0.0,
            features or {},
            previous_action=previous_action,
        )
        self._last_action = inference.action_choice.action if inference.action_choice else None

    # ---------- 内部：校验、校准与信念 ----------

    def _validate(self, raw: object) -> WorldInference | None:
        """校验结构、截断文本，并要求假设能落到 signals_used 上。"""
        if not isinstance(raw, WorldInference):
            self.log.warning("世界推理返回非 WorldInference，已丢弃")
            return None
        snapshot = raw.snapshot
        if len(snapshot) > SNAPSHOT_MAX_CHARS:
            snapshot = _clip_text(snapshot, SNAPSHOT_MAX_CHARS)
            self.log.warning(
                "世界推理摘要超长，已截断",
                字段="snapshot",
                上限=SNAPSHOT_MAX_CHARS,
                原文长度=len(raw.snapshot),
            )

        signals = set(raw.signals_used)
        kept: list[Hypothesis] = []
        for hypothesis in raw.hypotheses:
            statement = hypothesis.statement
            if len(statement) > STATEMENT_MAX_CHARS:
                statement = _clip_text(statement, STATEMENT_MAX_CHARS)
                self.log.warning(
                    "世界推理假设超长，已截断",
                    字段="hypotheses.statement",
                    上限=STATEMENT_MAX_CHARS,
                    原文长度=len(hypothesis.statement),
                )
            valid = [signal for signal in hypothesis.basis_signals if signal in signals]
            if hypothesis.basis_signals and not valid:
                self.log.warning("假设缺少有效证据，已丢弃", 字段="hypotheses.basis_signals")
                continue
            if hypothesis.confidence < self._world.calibration.min_hypothesis_confidence:
                continue
            kept.append(
                hypothesis.model_copy(
                    update={
                        "statement": statement,
                        "basis_signals": valid
                        if hypothesis.basis_signals
                        else hypothesis.basis_signals,
                    }
                )
            )
        if not kept:
            self.log.warning("世界推理返回结构非法：没有可用假设，已丢弃")
            return None

        windows = list(raw.action_windows)
        if len(windows) > 3:
            windows = windows[:3]
            self.log.warning("世界推理行动窗口过多，已截断", 上限=3)
        return raw.model_copy(
            update={
                "snapshot": snapshot,
                "hypotheses": kept[: self._world.max_hypotheses],
                "action_windows": windows,
            }
        )

    def _enrich(
        self,
        inference: WorldInference,
        payload: WorldInput,
        state_delta: StateDelta | None = None,
    ) -> WorldInference:
        """合成校准后的置信度、紧迫度、可打扰度与信念更新。

        `state_delta` 由 `refresh` 在调用端口前算好；直接调用时退回现算，
        保证单测与外部调用仍可用。
        """
        breakdown = self._confidence_breakdown(inference, payload)
        model = breakdown["model"]
        evidence = sum(EVIDENCE_WEIGHTS[key] * breakdown[key] for key in EVIDENCE_WEIGHTS) / sum(
            EVIDENCE_WEIGHTS.values()
        )
        calibration = self._world.calibration
        raw = calibration.model_weight * model + calibration.evidence_weight * evidence
        confidence = _temperature_scale(raw, calibration.temperature)

        # 世界一致性：实体凭空消失或瞬移时，结论再漂亮也要打折。
        state_delta = state_delta if state_delta is not None else self._ledger.observe(payload)
        consistency = state_delta.consistency
        confidence = max(0.0, min(1.0, confidence * (0.7 + 0.3 * consistency)))

        urgency = self._urgency(payload)
        interruptibility = self._interruptibility(payload)
        expected = confidence * urgency * interruptibility

        belief, delta, belief_error = self._update_belief(
            inference, payload, confidence, evidence, consistency
        )
        # 世界模型闭环：先看上一轮说会发生什么，再和这一轮的观测对账。
        # 预测只在达到时域后核对；没有可核对预测时 prediction_error 保持 None，
        # 信念误差单独放在 belief_error，不混进校准标签。
        surprise, surprise_breakdown = self._prediction_surprise(payload)
        windows = [
            window.model_copy(
                update={
                    "expected_value": (
                        window.expected_value if window.expected_value is not None else expected
                    )
                }
            )
            for window in inference.action_windows
        ]
        choice = self._selector.select(
            inference.model_copy(update={"action_windows": windows}),
            belief,
            payload.presence,
            confidence,
            urgency,
            interruptibility,
            horizon=self._effective_horizon(belief),
        )
        choice = self._gate_choice(choice, confidence)
        # 把窗口上的目的地带到选择结果，Aliya 侧才不用再猜窗口文本；
        # 被门控降级为观察时不再指向任何舱室，避免她按猜测的结论移动。
        choice = choice.model_copy(
            update={
                "target": (
                    None if choice.gated else _target_for_window(inference.action_windows, choice)
                )
            }
        )
        enriched = inference.model_copy(
            update={
                "confidence": confidence,
                "confidence_breakdown": {
                    **breakdown,
                    "evidence": evidence,
                    "raw": raw,
                    "consistency": consistency,
                },
                "belief": belief,
                "belief_delta": delta,
                "prediction_error": surprise,
                "belief_error": belief_error,
                "prediction_breakdown": surprise_breakdown,
                "prediction_reliability": self._predictor.snapshot(),
                "state_consistency": consistency,
                "dropped_entities": list(state_delta.unexplained),
                "urgency": urgency,
                "interruptibility": interruptibility,
                "expected_value": expected,
                "action_windows": windows,
                "action_choice": choice,
            }
        )
        # 本轮结论里的预测进入待核对队列；它不会在本次调用里被立刻核对。
        self._remember_prediction(inference)
        return enriched

    def _confidence_breakdown(
        self, inference: WorldInference, payload: WorldInput
    ) -> dict[str, float]:
        days = payload.history.sample_days if payload.history is not None else 0
        presence = payload.presence
        online_known = presence is not None and presence.online_state != "unknown"
        tasks_known = bool(payload.tasks.running or payload.tasks.recent_outcomes)
        return {
            "model": max(0.0, min(1.0, inference.confidence)),
            "time": 0.9 if payload.time.period != "unknown" else 0.3,
            "presence": 0.9 if online_known else 0.25,
            "tasks": 0.8 if tasks_known else 0.4,
            "history": min(1.0, days / 7) if days else 0.0,
        }

    @staticmethod
    def _urgency(payload: WorldInput) -> float:
        scores: list[float] = [0.25]
        presence = payload.presence
        if presence is not None:
            if presence.awaiting_result:
                scores.append(0.8)
            if presence.silence_minutes is not None:
                if presence.silence_minutes >= 360:
                    scores.append(0.8)
                elif presence.silence_minutes >= 120:
                    scores.append(0.6)
                elif presence.silence_minutes >= 30:
                    scores.append(0.45)
        if payload.agents.abnormal:
            scores.append(0.7)
        if payload.tasks.running:
            scores.append(0.5)
        return max(scores)

    @staticmethod
    def _interruptibility(payload: WorldInput) -> float:
        presence = payload.presence
        if presence is None:
            return 0.3
        if presence.is_typing:
            return 0.2
        return {
            "online": 0.9,
            "busy": 0.4,
            "away": 0.5,
            "offline": 0.1,
            "unknown": 0.3,
        }.get(presence.online_state, 0.3)

    def _update_belief(
        self,
        inference: WorldInference,
        payload: WorldInput,
        confidence: float,
        evidence: float,
        consistency: float,
    ) -> tuple[BeliefState | None, dict[str, float], float | None]:
        if not self._world.belief.enabled:
            return None, {}, None
        old = payload.belief or self._belief or BeliefState()
        presence = payload.presence
        state = presence.online_state if presence is not None else "unknown"
        # 在线状态按明确二值观测：只有 online 记为 1，其余已知状态记为 0；
        # unknown 表示看不见，用 0.5 表示没有信息，而不是当成离线。
        observed_online = 1.0 if state == "online" else (0.5 if state == "unknown" else 0.0)
        messages = presence.messages_last_15m if presence is not None else 0
        typing_bonus = 0.15 if presence is not None and presence.is_typing else 0.0
        engagement_obs = min(1.0, 0.2 + messages * 0.12 + typing_bonus)
        readiness_obs = confidence if inference.action_windows else max(0.2, confidence * 0.6)
        # 不确定性只看可度量的来源：证据缺口、模型自报把握不足、历史预测不可靠。
        # 并列假设的 confidence 不是概率分布，不能拿来反推不确定性。
        evidence_gap = 1.0 - max(0.0, min(1.0, evidence))
        model_gap = 1.0 - max(0.0, min(1.0, inference.confidence))
        reliability_gap = 1.0 - self._prediction_reliability()
        uncertainty_obs = max(
            0.0,
            min(1.0, 0.4 * evidence_gap + 0.3 * model_gap + 0.3 * reliability_gap),
        )

        weight = self._world.belief.observation_weight
        uncertainty = _blend(old.uncertainty, uncertainty_obs, weight)
        # 世界对不上时直接抬高不确定性：这是本轮账本的硬事实，不应被观测权重稀释。
        if consistency < 1.0:
            uncertainty = min(1.0, uncertainty + (1.0 - consistency) * 0.3)
        belief = BeliefState(
            online_prob=_blend(old.online_prob, observed_online, weight),
            engagement=_blend(old.engagement, engagement_obs, weight),
            readiness=_blend(old.readiness, readiness_obs, weight),
            uncertainty=uncertainty,
            evidence_count=old.evidence_count + len(inference.signals_used),
            updated_at=payload.generated_at,
        )
        delta = {
            "online_prob": belief.online_prob - old.online_prob,
            "engagement": belief.engagement - old.engagement,
            "readiness": belief.readiness - old.readiness,
            "uncertainty": belief.uncertainty - old.uncertainty,
        }
        error = abs(old.online_prob - observed_online) if old.evidence_count > 0 else None
        self._belief = belief
        return belief, delta, error

    def _prediction_reliability(self) -> float:
        """按 surprise 权重汇总四个预测维度的可靠度；没有样本时用先验。"""
        total = sum(SURPRISE_WEIGHTS.values())
        if total <= 0:
            return self._predictor.reliability("online")
        return (
            sum(
                self._predictor.reliability(name) * weight
                for name, weight in SURPRISE_WEIGHTS.items()
            )
            / total
        )

    def _prediction_surprise(self, payload: WorldInput) -> tuple[float | None, dict[str, float]]:
        """核对已到预测时域的预测，返回加权 surprise 与分项误差。

        「先说会发生什么、再看有没有发生」是世界模型可被证伪的前提。
        预测只在达到 `horizon_minutes` 后的第一次推演核对；同一时域内可能
        已有多次新推演，所以待核对预测单独排队，不依赖「上一轮就是来源」。
        有观测的维度才计分，缺失维度直接跳过。
        """
        if self._inference is not None:
            self._remember_prediction(self._inference)
        self._last_verified_predictions = ()

        now = payload.generated_at
        cutoff = now - timedelta(
            minutes=PREDICTION_MAX_AGE_MINUTES + self._world.outcome.reply_window_minutes
        )
        self._recent_sent = deque(
            (report for report in self._recent_sent if report.sent_at >= cutoff),
            maxlen=RECENT_SENT_SIZE,
        )

        due: list[_PendingPrediction] = []
        pending: deque[_PendingPrediction] = deque(maxlen=PREDICTION_QUEUE_SIZE)
        for item in self._pending_predictions:
            age_minutes = (now - item.generated_at).total_seconds() / 60
            horizon = item.prediction.horizon_minutes
            max_age = max(horizon * 2, SURPRISE_MIN_WINDOW_MINUTES)
            if age_minutes > max_age:
                # 隔得太久，观测变化不能归因于这条预测；宁可不算，也不制造假误差。
                self._consumed_predictions.append(item.inference_id)
                continue
            pending.append(item)
            if age_minutes >= horizon:
                due.append(item)
        if not due:
            self._pending_predictions = pending
            return None, {}

        # 一次只核对最早到时的预测：每条轨迹的 prediction_error 只对应一个
        # 来源，校准才能精确配对；其余到时的预测留在队列里，下一轮继续核对。
        # 必须按到期时间而不是入队顺序选择，否则短时域预测会被长时域预测挡住。
        due.sort(
            key=lambda item: (
                item.generated_at + timedelta(minutes=item.prediction.horizon_minutes),
                item.generated_at,
                item.inference_id,
            )
        )
        target = due[0]
        self._pending_predictions = deque(
            (item for item in pending if item.inference_id != target.inference_id),
            maxlen=PREDICTION_QUEUE_SIZE,
        )
        self._consumed_predictions.append(target.inference_id)
        self._last_verified_predictions = (target.inference_id,)
        errors = self._evaluate_prediction(target, payload)
        if not errors:
            return None, {}

        # 先用观测更新可靠度，再决定哪些维度还值得计分：
        # 若用过滤后的样本更新，某个维度一旦变差就再也回不来。
        self._predictor.update(errors)
        self._predictor_dirty = True
        usable = {name: value for name, value in errors.items() if self._predictor.usable(name)}
        if not usable:
            # 四个维度都被判定不可信：这一轮没有可用的 surprise，不硬凑一个。
            return None, {}
        weights = {
            name: SURPRISE_WEIGHTS[name] * self._predictor.reliability(name) for name in usable
        }
        total_weight = sum(weights.values())
        score = sum(usable[name] * weights[name] for name in usable) / total_weight
        return round(score, 4), {name: round(value, 4) for name, value in usable.items()}

    def _has_due_prediction(self, now: datetime) -> bool:
        """是否存在到期、且还在允许核对窗口内的预测。"""
        candidates = list(self._pending_predictions)
        inference = self._inference
        if (
            inference is not None
            and inference.prediction is not None
            and inference.inference_id not in self._consumed_predictions
            and not any(item.inference_id == inference.inference_id for item in candidates)
        ):
            candidates.append(
                _PendingPrediction(
                    prediction=inference.prediction,
                    generated_at=inference.generated_at,
                    inference_id=inference.inference_id,
                )
            )
        for item in candidates:
            age_minutes = (now - item.generated_at).total_seconds() / 60
            horizon = item.prediction.horizon_minutes
            max_age = max(horizon * 2, SURPRISE_MIN_WINDOW_MINUTES)
            if horizon <= age_minutes <= max_age:
                return True
        return False

    def _remember_prediction(self, inference: WorldInference) -> None:
        """把一条预测放进待核对队列；同来源或已核对过的直接跳过。"""
        if inference.prediction is None:
            return
        identifier = inference.inference_id
        if identifier in self._consumed_predictions:
            return
        if any(item.inference_id == identifier for item in self._pending_predictions):
            return
        self._pending_predictions.append(
            _PendingPrediction(
                prediction=inference.prediction,
                generated_at=inference.generated_at,
                inference_id=identifier,
            )
        )

    def _evaluate_prediction(
        self, item: _PendingPrediction, payload: WorldInput
    ) -> dict[str, float]:
        """把一条到时的预测与当前观测对照，返回各维度绝对误差。

        online / link 用明确二值观测；reply 只有在窗口内确实发出过对外行动
        时才计分；task 只看窗口内结束的任务结果。
        """
        prediction = item.prediction
        start = item.generated_at
        end = start + timedelta(minutes=prediction.horizon_minutes)
        errors: dict[str, float] = {}

        presence = payload.presence
        if (
            prediction.online_prob is not None
            and presence is not None
            and presence.online_state != "unknown"
        ):
            observed = 1.0 if presence.online_state == "online" else 0.0
            errors["online"] = abs(prediction.online_prob - observed)

        if prediction.reply_prob is not None and payload.link.state == "up":
            last_user_seconds = payload.time.since_last_user_message_seconds
            if last_user_seconds is not None:
                last_user_at = payload.generated_at - timedelta(seconds=last_user_seconds)
                reply_window = timedelta(minutes=self._world.outcome.reply_window_minutes)
                sent_times = [
                    report.sent_at
                    for report in self._recent_sent
                    if report.action in SPEAKING_ACTIONS and start <= report.sent_at <= end
                ]
                if sent_times:
                    replied = any(
                        sent_at < last_user_at <= min(sent_at + reply_window, end)
                        for sent_at in sent_times
                    )
                    errors["reply"] = abs(prediction.reply_prob - (1.0 if replied else 0.0))

        if prediction.task_done_prob is not None:
            outcomes = [
                outcome
                for outcome in payload.tasks.recent_outcomes
                if start
                < payload.generated_at - timedelta(minutes=outcome.finished_minutes_ago)
                <= end
            ]
            if outcomes:
                observed = 1.0 if any(outcome.status == "ok" for outcome in outcomes) else 0.0
                errors["task"] = abs(prediction.task_done_prob - observed)

        if prediction.link_stable_prob is not None:
            observed = 1.0 if payload.link.state == "up" else 0.0
            errors["link"] = abs(prediction.link_stable_prob - observed)
        return errors

    async def _persist_predictor(self) -> None:
        """在主线程取快照，再交给线程写盘，避免与 update() 并发改 dict。"""
        if not self._predictor_dirty:
            return
        try:
            await asyncio.to_thread(self._predictor.save, self._predictor_path)
        except Exception as exc:
            # 落盘失败不能拖死定时对账；保持 dirty，下个周期重试
            self.log.warning("预测可靠度写盘失败", 原因=str(exc))
            return
        self._predictor_dirty = False

    def _prediction_state_payload(self) -> dict[str, object]:
        """在主线程构造预测核对状态快照，避免线程读取时被并发修改。"""
        return {
            "schema_version": 1,
            "pending_predictions": [
                {
                    "inference_id": item.inference_id,
                    "generated_at": item.generated_at.isoformat(),
                    "prediction": item.prediction.model_dump(mode="json"),
                }
                for item in self._pending_predictions
            ],
            "recent_sent": [report.model_dump(mode="json") for report in self._recent_sent],
        }

    async def _persist_prediction_state(self) -> None:
        """把待核对预测与最近发送记录落盘，重启后继续核对。"""
        async with self._prediction_state_async_lock:
            payload = self._prediction_state_payload()
            try:
                await asyncio.to_thread(self._write_prediction_state, payload)
            except Exception as exc:
                # 写盘失败不影响本轮推演；下次状态变化或 stop 时再试
                self.log.warning("预测核对状态写盘失败", 原因=str(exc))

    def _write_prediction_state(self, payload: dict[str, object]) -> None:
        path = self._prediction_state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._prediction_state_lock:
            tmp = path.with_name(f"{path.name}.tmp")
            _ = tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            _ = tmp.replace(path)

    def _read_prediction_state(
        self,
    ) -> tuple[deque[_PendingPrediction], deque[WorldOutcomeReport]]:
        """读取预测核对状态；坏文件或过期条目直接跳过，不阻断启动。"""
        pending: deque[_PendingPrediction] = deque(maxlen=PREDICTION_QUEUE_SIZE)
        sent: deque[WorldOutcomeReport] = deque(maxlen=RECENT_SENT_SIZE)
        path = self._prediction_state_path
        if not path.exists():
            return pending, sent
        try:
            raw: object = cast("object", json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            return pending, sent
        if not isinstance(raw, dict):
            return pending, sent
        data = cast("dict[str, object]", raw)
        now = self._clock.now()
        raw_pending = data.get("pending_predictions")
        if isinstance(raw_pending, list):
            for entry in cast("list[object]", raw_pending):
                if not isinstance(entry, dict):
                    continue
                item = cast("dict[str, object]", entry)
                identifier = item.get("inference_id")
                generated_raw = item.get("generated_at")
                if not isinstance(identifier, str) or not identifier:
                    continue
                if not isinstance(generated_raw, str):
                    continue
                try:
                    generated_at = datetime.fromisoformat(generated_raw)
                except ValueError:
                    continue
                if generated_at.tzinfo is None:
                    generated_at = generated_at.replace(tzinfo=UTC)
                try:
                    prediction = WorldPrediction.model_validate(item.get("prediction"))
                except ValueError:
                    continue
                age_minutes = (now - generated_at).total_seconds() / 60
                horizon = prediction.horizon_minutes
                max_age = max(horizon * 2, SURPRISE_MIN_WINDOW_MINUTES)
                if age_minutes < 0 or age_minutes > max_age:
                    continue
                if any(existing.inference_id == identifier for existing in pending):
                    continue
                pending.append(
                    _PendingPrediction(
                        prediction=prediction,
                        generated_at=generated_at,
                        inference_id=identifier,
                    )
                )
        raw_sent = data.get("recent_sent")
        if isinstance(raw_sent, list):
            cutoff = now - timedelta(
                minutes=PREDICTION_MAX_AGE_MINUTES + self._world.outcome.reply_window_minutes
            )
            for entry in cast("list[object]", raw_sent):
                if not isinstance(entry, dict):
                    continue
                try:
                    report = WorldOutcomeReport.model_validate(entry)
                except ValueError:
                    continue
                sent_at = report.sent_at
                if sent_at.tzinfo is None:
                    sent_at = sent_at.replace(tzinfo=UTC)
                    report = report.model_copy(update={"sent_at": sent_at})
                if sent_at < cutoff:
                    continue
                sent.append(report)
        return pending, sent

    def _gate_choice(self, choice: ActionChoice, confidence: float) -> ActionChoice:
        """选择性前瞻：整体置信不足时，不把侵入性行动递给 Aliya。

        研究上这叫「屏蔽低置信前瞻」：模型自己都没把握，让它去打断用户
        只会把误差放大成打扰。降级后仍保留观察意图，信息还能继续积累。
        """
        threshold = self._world.calibration.min_action_confidence
        if choice.gated or choice.action not in INTRUSIVE_ACTIONS or confidence >= threshold:
            return choice
        return choice.model_copy(
            update={
                "action": "observe",
                "target": None,
                "gated": True,
                "rationale": (
                    f"{choice.rationale}；置信度 {confidence:.2f} 低于 {threshold:.2f}，先观察"
                ),
            }
        )

    async def _judge_and_flush(self, payload: WorldInput) -> None:
        """结算待定行动；写盘成功后才移出队列，失败留待下轮重试。"""
        if not self._world.outcome.enabled or not self._pending_outcomes:
            return
        judged, settled = self._judge_outcomes(payload)
        if not judged:
            return
        try:
            await asyncio.to_thread(self._append_outcomes, judged)
        except Exception as exc:
            self.log.warning("行动结果写盘失败，保留待判定队列下轮重试", 原因=str(exc))
            return
        # 只移除这次判定掉的对象；写盘期间新上报的行动不能被一起删掉
        self._pending_outcomes = deque(
            (item for item in self._pending_outcomes if not any(item is done for done in settled)),
            maxlen=self._world.outcome.max_pending,
        )

    def _judge_outcomes(
        self, payload: WorldInput
    ) -> tuple[list[dict[str, object]], tuple[WorldOutcomeReport, ...]]:
        """用本轮观测判定待定行动，返回 (判定记录, 已判定报告)。

        只看「用户最后一条消息是否晚于行动时间」，不分析消息内容：
        参谋不经手原文，也不需要知道用户回了什么。
        调用方写盘成功后才把「已判定报告」移出队列，失败可下轮重试。
        """
        window = self._world.outcome.reply_window_minutes * 60
        last_user_seconds = payload.time.since_last_user_message_seconds
        last_user_at = (
            payload.generated_at - timedelta(seconds=last_user_seconds)
            if last_user_seconds is not None
            else None
        )
        judged: list[dict[str, object]] = []
        settled: list[WorldOutcomeReport] = []
        for report in tuple(self._pending_outcomes):
            age = (payload.generated_at - report.sent_at).total_seconds()
            if age < 0:
                continue
            replied: bool | None = None
            latency: float | None = None
            # 必须严格晚于行动时间：发消息前已有的用户活动不算回应
            if last_user_at is not None and last_user_at > report.sent_at:
                latency = max(0.0, (last_user_at - report.sent_at).total_seconds())
                if latency <= window:
                    replied = True
                elif age >= window:
                    # 用户在窗口外才回来：按配置算「没赶上」，不美化统计
                    replied = False
                    latency = float(window)
            elif last_user_seconds is None:
                if age < window * 2:
                    # 拿不到用户消息时间：先等，不把「看不见」当成「没回应」
                    continue
                # 超过两倍窗口仍拿不到：记为无法判定，归因时不计入分母
                judged.append(
                    {
                        "schema_version": 1,
                        "kind": "judged",
                        "inference_id": report.inference_id,
                        "action": report.action,
                        "origin": report.origin,
                        "replied": None,
                        "latency_seconds": None,
                        "reason": "signal_unavailable",
                        "at": payload.generated_at.isoformat(),
                    }
                )
                settled.append(report)
                continue
            elif age >= window:
                replied = False
                latency = float(window)
            if replied is None:
                continue
            judged.append(
                {
                    "schema_version": 1,
                    "kind": "judged",
                    "inference_id": report.inference_id,
                    "action": report.action,
                    "origin": report.origin,
                    "replied": replied,
                    "latency_seconds": round(latency, 1) if latency is not None else None,
                    "at": payload.generated_at.isoformat(),
                }
            )
            settled.append(report)
        return judged, tuple(settled)

    def _append_outcomes(self, records: list[dict[str, object]]) -> None:
        if not records:
            return
        with self._outcome_lock:
            path = self._outcome_path
            path.parent.mkdir(parents=True, exist_ok=True)
            max_bytes = self._world.outcome.max_bytes
            if max_bytes and path.exists() and path.stat().st_size >= max_bytes:
                _ = path.replace(path.with_name(f"{path.name}.1"))
            with path.open("a", encoding="utf-8") as handle:
                for record in records:
                    _ = handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _effective_horizon(self, belief: BeliefState | None) -> int:
        """按不确定性扩展前瞻深度：看不清时多看一步，稳定时不浪费计算。

        对应「自适应前瞻」：固定时域在复杂阶段要么看太浅、要么白算；
        这里以 `policy.horizon` 为下限、`max_horizon` 为上限做线性扩展。
        """
        config = self._world.policy
        if not config.adaptive:
            return config.horizon
        uncertainty = belief.uncertainty if belief is not None else 0.5
        span = max(0, config.max_horizon - config.horizon)
        return min(config.max_horizon, config.horizon + round(span * uncertainty))

    # ---------- 内部：组装输入 ----------

    def _assemble(self) -> WorldInput:
        now = self._clock.now()
        snapshot = self._presence.snapshot()
        presence_signal = self._presence_signal(snapshot) if self._presence_enabled() else None
        return WorldInput(
            generated_at=now,
            time=self._time_signal(now, snapshot),
            link=self._link_signal(),
            presence=presence_signal,
            tasks=self._task_signals(now),
            agents=self._agent_signals(),
            history=self._history(),
            aliya_context=self._aliya_context,
            self_state=(
                SelfState(
                    location=self._aliya_context.location,
                    location_name=self._aliya_context.location_name,
                    activity=self._aliya_context.activity,
                    since_minutes=self._aliya_context.since_minutes,
                    interruptibility=self._aliya_context.interruptibility,
                    energy=self._aliya_context.energy,
                    comms=self._aliya_context.comms,
                )
                if self._aliya_context is not None and self._aliya_context.location is not None
                else None
            ),
            ship=self._ship_signal(),
            belief=self._belief,
            last_inference=self._digest(),
            anchors=self._anchors(),
        )

    def _with_trend(self, payload: WorldInput) -> WorldInput:
        """记录本次观测并把最近的状态变化轨迹附到输入上。"""
        point = self._trend_point(payload)
        if self._trend and _trend_signature(self._trend[-1]) == _trend_signature(point):
            # 状态没变时只更新时间戳，避免轨迹被重复观测占满。
            self._trend[-1] = point
        else:
            self._trend.append(point)
        return payload.model_copy(update={"trend": list(self._trend)})

    @staticmethod
    def _trend_point(payload: WorldInput) -> WorldTrendPoint:
        presence = payload.presence
        last_outcome = None
        if payload.tasks.recent_outcomes:
            last_outcome = min(
                payload.tasks.recent_outcomes,
                key=lambda item: item.finished_minutes_ago,
            ).status
        return WorldTrendPoint(
            at=payload.generated_at,
            online_state=presence.online_state if presence is not None else None,
            link_state=payload.link.state,
            silence_minutes=presence.silence_minutes if presence is not None else None,
            messages_last_15m=presence.messages_last_15m if presence is not None else None,
            running_tasks=len(payload.tasks.running),
            queued_tasks=payload.tasks.queued,
            last_outcome=last_outcome,
        )

    def _ship_signal(self) -> ShipSignal | None:
        """把船图折成她此刻的舱室环境与附近可达去向。

        没有通信条件时不给这个信号；`reachable` 只列步行可达且值得去的舱室
        （走廊只用于通行），并带上到达后的信号、噪声与可做的事，避免推理侧
        把「去某个房间」当成瞬移或忽略路上的通信代价。
        """
        ctx = self._aliya_context
        if ctx is None or ctx.comms is None:
            return None
        ship = self._ship_graph()
        current = ship.place(ctx.location) if ctx.location is not None else None
        reachable: list[ReachablePlace] = []
        if ctx.location is not None:
            for place, seconds in ship.nearby(
                ctx.location, max_minutes=WORLD_REACHABLE_MINUTES
            ):
                reachable.append(
                    ReachablePlace(
                        place=place.id,
                        name=place.name,
                        minutes=max(1, round(seconds / 60)),
                        deck=place.deck,
                        zone=place.zone,
                        signal=place.signal,
                        noise=place.noise,
                        activities=place.activities,
                    )
                )
        # Aliya 上报的航次优先：她能控制飞船，船图里的 voyage 只是默认值
        voyage = ctx.voyage if ctx.voyage is not None else VoyageSignal.from_ship(ship.voyage)
        nearest: tuple[str, int] | None = None
        if ctx.location is not None and voyage.status != "curvature":
            nearest = ship.nearest_signal_place(
                ctx.location, level="strong", ignore_voyage=True
            )
        nearest_place = ship.place(nearest[0]) if nearest is not None else None
        # 曲率航行期间全船通信中断，不能沿用舱室布局上的 strong/weak
        comms = "none" if voyage.status == "curvature" else ctx.comms
        return ShipSignal(
            comms=comms,
            place=current.id if current is not None else ctx.location,
            place_name=current.name if current is not None else ctx.location_name,
            deck=current.deck if current is not None else None,
            zone=current.zone if current is not None else None,
            noise=current.noise if current is not None else None,
            hazard=current.hazard if current is not None else None,
            nearest_signal_place=nearest_place.id if nearest_place is not None else None,
            nearest_signal_name=nearest_place.name if nearest_place is not None else None,
            nearest_signal_minutes=(
                max(0, round(nearest[1] / 60)) if nearest is not None else None
            ),
            voyage=voyage,
            reachable=reachable,
        )

    def _ship_graph(self) -> ShipGraph:
        if self._ship is None:
            self._ship = load_ship()
        return self._ship

    def _presence_enabled(self) -> bool:
        return self._config.cosmos.presence.enabled

    def _time_signal(self, now: datetime, snapshot: PresenceSnapshot) -> TimeSignal:
        last_user = snapshot.fields.activity.last_message_at
        since_user = int((now - last_user).total_seconds()) if last_user else None
        last_aliya = self._last_aliya_provider() if self._last_aliya_provider is not None else None
        since_aliya = int((now - last_aliya).total_seconds()) if last_aliya else None
        return TimeSignal(
            now=now,
            timezone=self._clock.timezone,
            period=snapshot.fields.env.period,
            since_last_user_message_seconds=since_user,
            since_last_aliya_message_seconds=since_aliya,
            session_duration_seconds=snapshot.fields.activity.session_duration_seconds,
        )

    def _link_signal(self) -> LinkSignal:
        state = self._link_provider()
        queued_user, queued_aliya = self._queue_provider()
        return LinkSignal(
            state=state,
            since_minutes=self._link_since_provider() if self._link_since_provider else None,
            queued_user_messages=queued_user,
            queued_aliya_messages=queued_aliya,
        )

    def _presence_signal(self, snapshot: PresenceSnapshot) -> PresenceSignal:
        fields = snapshot.fields
        unavailable = [
            name
            for name, availability in snapshot.availability.items()
            if not availability.available
        ]
        return PresenceSignal(
            online_state=fields.online.state,
            online_since_minutes=(
                max(0, int((self._clock.now() - fields.online.since).total_seconds() / 60))
                if fields.online.since is not None
                else None
            ),
            silence_minutes=(
                int(fields.activity.silence_seconds / 60)
                if fields.activity.silence_seconds is not None
                else None
            ),
            is_typing=fields.typing.is_typing,
            typing_paused_seconds=fields.typing.typing_paused_seconds,
            messages_last_15m=fields.activity.messages_last_15m,
            awaiting_result=fields.task_context.awaiting_result,
            pending_count=fields.task_context.pending_count,
            device=fields.env.device,
            unavailable_fields=unavailable,
        )

    def _task_signals(self, now: datetime) -> TaskSignals:
        running: list[TaskSignal] = []
        queued = 0
        for card in self._registry.list():
            state = self._runtime.agent_state(card.id)
            queued += state.queued
            view = self._runtime.task_view(card.id)
            if state.status in {"running", "stalled"} and view is not None:
                running.append(
                    TaskSignal(
                        label=view.label,
                        agent_name=card.name,
                        elapsed_seconds=view.elapsed_seconds,
                        progress=view.progress,
                    )
                )

        outcomes: list[OutcomeSignal] = []
        for result, finished_at, elapsed, label in self._runtime.recent_results(limit=5):
            outcomes.append(
                OutcomeSignal(
                    status=result.status,
                    label=label,
                    finished_minutes_ago=max(0, int((now - finished_at).total_seconds() / 60)),
                    elapsed_seconds=elapsed,
                )
            )
        return TaskSignals(running=running, queued=queued, recent_outcomes=outcomes)

    def _agent_signals(self) -> AgentSignals:
        total = idle = busy = abnormal = 0
        abnormal_names: list[str] = []
        for card in self._registry.list():
            total += 1
            state = self._runtime.agent_state(card.id)
            if state.status in {"running", "queued", "stalled"}:
                busy += 1
            elif state.status == "abnormal":
                abnormal += 1
                abnormal_names.append(card.name)
            else:
                idle += 1
        return AgentSignals(
            total=total,
            idle=idle,
            busy=busy,
            abnormal=abnormal,
            abnormal_agents=abnormal_names,
        )

    def _history(self) -> HistoryPattern:
        if self._history_provider is None:
            return HistoryPattern(sample_days=0)
        pattern = self._history_provider()
        if pattern.sample_days < self._world.history.min_sample_days:
            # 样本不足时派生结论不可信，只保留事实计数
            return pattern.model_copy(
                update={
                    "active_hours": [],
                    "typical_session_minutes": None,
                    "response_latency_p50_seconds": None,
                }
            )
        return pattern

    def _digest(self) -> WorldInferenceDigest | None:
        if self._inference is None:
            return None
        return WorldInferenceDigest(
            inference_id=self._inference.inference_id,
            revision=self._inference.revision,
            generated_at=self._inference.generated_at,
            snapshot=self._inference.snapshot,
            confidence=self._inference.confidence,
            signals_used=self._inference.signals_used,
            prediction=self._inference.prediction,
        )

    def _anchors(self) -> list[str]:
        anchors: list[str] = []
        for card in self._registry.list():
            state = self._runtime.agent_state(card.id)
            if state.status in {"running", "stalled"}:
                view = self._runtime.task_view(card.id)
                if view is not None:
                    anchors.append(view.label)
        if self._aliya_context is not None:
            anchors.extend(self._aliya_context.open_topics)
        result: list[str] = []
        for anchor in anchors:
            if anchor and anchor not in result:
                result.append(anchor)
        return result[:6]

    # ---------- 内部：事件与循环 ----------

    async def _tick_loop(self) -> None:
        """定时兜底：绕过显著性门控，保证长时间无事件时仍有结论。"""
        while True:
            await asyncio.sleep(self._world.triggers.reconcile_seconds)
            try:
                # 定时兜底只绕过显著性门控，不绕过指纹缓存：输入没变且旧结论
                # 还在 TTL 内时直接复用，避免每 10 分钟无条件调用一次模型。
                _ = await self.refresh(
                    force=True,
                    trigger="tick",
                    salience=0.2,
                    reuse=True,
                )
                # 可靠度不需要每轮落盘：跟着定时对账一起保存，重启最多丢 10 分钟
                await self._persist_predictor()
            except Exception as exc:
                # 单轮失败不能让整条定时链路永久停摆
                self.log.warning(
                    "定时对账失败，下一周期重试",
                    错误类型=type(exc).__name__,
                    错误消息=str(exc),
                )

    async def _silence_loop(self) -> None:
        while True:
            await asyncio.sleep(SILENCE_TICK_SECONDS)
            try:
                await self._check_silence()
            except Exception as exc:
                # 单次巡检失败不能让静默检测永久停摆
                self.log.warning(
                    "静默巡检失败，下一周期重试",
                    错误类型=type(exc).__name__,
                    错误消息=str(exc),
                )

    async def _curiosity_loop(self) -> None:
        """不确定性高且久无观测时，主动补一次推演（认识性行动）。"""
        settings = self._world.curiosity
        if not settings.enabled:
            return
        while True:
            await asyncio.sleep(float(settings.interval_seconds))
            try:
                await self._check_curiosity()
            except Exception as exc:
                # 好奇心链路的异常不能中止整个循环
                self.log.warning(
                    "好奇心推演失败，下一周期重试",
                    错误类型=type(exc).__name__,
                    错误消息=str(exc),
                )

    async def _check_curiosity(self) -> None:
        """只在「不确定 + 没新事件」时补推演，且受每小时预算约束。

        这不是固定轮询：没有不确定性就没有好奇心；有外部事件时也不需要
        它来叫醒。指纹缓存会接住「其实什么都没变」的情况，不白花模型调用。
        """
        settings = self._world.curiosity
        if not self._active or self._running or self._in_backoff():
            return
        belief = self._belief
        if belief is None or belief.uncertainty < settings.uncertainty_threshold:
            return
        now = asyncio.get_running_loop().time()
        while self._curiosity_calls and now - self._curiosity_calls[0] >= CURIOSITY_WINDOW_SECONDS:
            _ = self._curiosity_calls.popleft()
        if len(self._curiosity_calls) >= settings.max_per_hour:
            return
        triggered = await self.on_event(
            "curiosity",
            {"uncertainty": belief.uncertainty, "entity": "curiosity"},
        )
        if not triggered:
            # 被去重/合并窗口吞掉的那次不算配额，下次仍可尝试
            return
        self._curiosity_calls.append(now)
        self.log.info(
            "好奇心触发：主动补一次推演",
            不确定性=round(belief.uncertainty, 3),
            阈值=settings.uncertainty_threshold,
        )

    async def _check_silence(self) -> None:
        """静默跨越阈值时补一次推演（30 / 120 / 360 分钟）。"""
        snapshot = self._presence.snapshot()
        seconds = snapshot.fields.activity.silence_seconds
        if seconds is None:
            return
        minutes = seconds // 60
        crossed = max(
            (
                value
                for value in self._world.triggers.silence_thresholds_minutes
                if minutes >= value
            ),
            default=0,
        )
        if crossed > self._last_silence_threshold:
            self._last_silence_threshold = crossed
            _ = await self.on_event("silence", {"minutes": crossed, "entity": "silence"})

    async def _consume_events(self) -> None:
        topics = [
            "presence.changed",
            "dispatch.finished",
            "link.state.changed",
            "user.active",
        ]
        async for event in self._bus.events.subscribe(topics):
            try:
                if event.topic == "presence.changed":
                    await self._on_presence_event(event.payload)
                elif event.topic == "dispatch.finished":
                    if not self._world.triggers.dispatch_finished:
                        continue
                    status = _payload_get(event.payload, "outcome", "status")
                    _ = await self.on_event(
                        "dispatch",
                        {"status": str(status or "ok"), "entity": "dispatch"},
                    )
                elif event.topic == "link.state.changed":
                    state = _payload_get(event.payload, "state")
                    if isinstance(state, str):
                        _ = await self.on_event("link", {"state": state, "entity": "link"})
                elif event.topic == "user.active":
                    self._last_silence_threshold = 0
                    if self._world.triggers.user_message:
                        session = _payload_get(event.payload, "session_id")
                        _ = await self.on_event("user_message", {"entity": str(session or "")})
            except Exception as exc:
                # 单个事件处理失败不应终止整个订阅循环
                self.log.warning(
                    "世界事件处理失败，继续消费后续事件",
                    主题=event.topic,
                    错误类型=type(exc).__name__,
                    错误消息=str(exc),
                )

    async def _on_presence_event(self, payload: dict[str, object]) -> None:
        changed = payload.get("changed")
        changed_fields: set[str] = set()
        if isinstance(changed, list):
            for item in cast(list[object], changed):
                changed_fields.add(str(item))
        online = _payload_get(payload, "snapshot", "fields", "online", "state")
        if (
            self._world.triggers.presence_change
            and "online" in changed_fields
            and isinstance(online, str)
            and online != self._last_online
        ):
            self._last_online = online
            _ = await self.on_event("presence", {"state": online, "entity": "online"})

    # ---------- 内部：轨迹 ----------

    async def _trace(
        self,
        inference: WorldInference,
        trigger: TriggerKind,
        fingerprint: str,
        salience: float,
        features: dict[str, float],
        *,
        previous_action: str | None = None,
    ) -> None:
        if not self._world.trace_enabled:
            return
        belief: dict[str, object] | None = None
        if inference.belief is not None:
            source = inference.belief
            belief = {
                "online_prob": source.online_prob,
                "engagement": source.engagement,
                "readiness": source.readiness,
                "uncertainty": source.uncertainty,
                "evidence_count": source.evidence_count,
                "updated_at": (source.updated_at.isoformat() if source.updated_at else None),
            }
        hypotheses: list[dict[str, object]] = [
            {
                "statement": item.statement,
                "confidence": item.confidence,
                "basis": item.basis,
                "basis_signals": item.basis_signals,
            }
            for item in inference.hypotheses
        ]
        windows: list[dict[str, object]] = [
            {
                "window": item.window,
                "suggestion": item.suggestion,
                "rationale": item.rationale,
                "kind": item.kind,
                "expected_value": item.expected_value,
            }
            for item in inference.action_windows
        ]
        choice: dict[str, object] | None = None
        if inference.action_choice is not None:
            selected = inference.action_choice
            choice = {
                "action": selected.action,
                "window": selected.window,
                "expected_value": selected.expected_value,
                "pragmatic": selected.pragmatic,
                "epistemic": selected.epistemic,
                "cost": selected.cost,
                "efe": selected.efe,
                "lookahead": selected.lookahead,
                "total_efe": selected.total_efe,
                "rationale": selected.rationale,
            }
        payload: dict[str, object] = {
            "schema_version": 1,
            "at": self._clock.now().isoformat(),
            "inference_id": inference.inference_id,
            "revision": inference.revision,
            "trigger": trigger,
            "salience": salience,
            "trigger_features": features,
            "fingerprint": fingerprint,
            "confidence": inference.confidence,
            "confidence_breakdown": inference.confidence_breakdown,
            "urgency": inference.urgency,
            "interruptibility": inference.interruptibility,
            "expected_value": inference.expected_value,
            "prediction_error": inference.prediction_error,
            "belief_error": inference.belief_error,
            "verified_predictions": list(self._last_verified_predictions),
            "route": self._last_route,
            "belief": belief,
            "belief_delta": inference.belief_delta,
            "signals_used": inference.signals_used,
            "hypotheses": hypotheses,
            "action_windows": windows,
            "action_choice": choice,
            "prediction": (
                inference.prediction.model_dump(mode="json")
                if inference.prediction is not None
                else None
            ),
            "prediction_breakdown": inference.prediction_breakdown,
            "prediction_reliability": inference.prediction_reliability,
            "state_consistency": inference.state_consistency,
            "dropped_entities": inference.dropped_entities,
            "action_gated": bool(inference.action_choice and inference.action_choice.gated),
            "previous_action": previous_action,
        }
        try:
            await asyncio.to_thread(self._append_trace, payload)
        except OSError as exc:
            self.log.warning("推演轨迹写盘失败", 原因=str(exc))

    def _append_trace(self, payload: dict[str, object]) -> None:
        path = self._trace_path
        path.parent.mkdir(parents=True, exist_ok=True)
        max_bytes = self._world.trace_max_bytes
        if max_bytes and path.exists() and path.stat().st_size >= max_bytes:
            _ = path.replace(path.with_name(f"{path.name}.1"))
        with path.open("a", encoding="utf-8") as handle:
            _ = handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def _spawn(self, coro: Coroutine[object, object, object]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


def _target_for_window(windows: list[ActionWindow], choice: ActionChoice) -> str | None:
    """选出行动对应的目的地；窗口没标或选择没带窗口时返回 None。"""
    if choice.window is None:
        return None
    return next((item.target for item in windows if item.window == choice.window), None)


def _fingerprint(payload: WorldInput) -> str:
    """输入指纹：去掉时间戳，只保留「语义上是否变了」。"""
    data: dict[str, object] = cast(dict[str, object], cast(object, payload.model_dump(mode="json")))
    # 只保留「语义输入」：时间戳、上一轮结论、信念本身都会随每次推演变化，
    # 放进指纹会让缓存永远命中不了。
    for key in ("generated_at", "time", "belief", "last_inference", "trend"):
        _ = data.pop(key, None)
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _trend_signature(point: WorldTrendPoint) -> tuple[object, ...]:
    """判断两次观测是否同一状态；时间戳不参与比较。"""
    return (
        point.online_state,
        point.link_state,
        point.silence_minutes,
        point.messages_last_15m,
        point.running_tasks,
        point.queued_tasks,
        point.last_outcome,
    )


def _temperature_scale(probability: float, temperature: float) -> float:
    """温度缩放：把模型自报的过度置信往 0.5 拉。"""
    bounded = min(1.0 - 1e-6, max(1e-6, probability))
    logit = math.log(bounded / (1.0 - bounded))
    return 1.0 / (1.0 + math.exp(-logit / max(1e-6, temperature)))


def _blend(old: float, observed: float, weight: float) -> float:
    return max(0.0, min(1.0, weight * observed + (1.0 - weight) * old))


def _as_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[str, object], value)


def _payload_get(payload: dict[str, object], *path: str) -> object:
    """按路径取事件载荷里的字段，缺失返回 None。"""
    current: object = payload
    for key in path:
        mapping = _as_dict(current)
        if mapping is None:
            return None
        current = mapping.get(key)
    return current


__all__ = [
    "FAILURE_LIMIT",
    "SNAPSHOT_MAX_CHARS",
    "WorldBridgeService",
    "WorldTriggerPolicy",
]
