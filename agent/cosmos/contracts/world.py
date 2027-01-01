"""世界推理契约（设计 07 章）。

世界推理 agent 是参谋不是执行者：输入是聚合信号（不含用户消息原文），
输出是带置信度与依据的可能性，不构成指令。
"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent.cosmos.contracts.ship import (
    HazardLevel,
    NoiseLevel,
    ShipVoyage,
    SignalLevel,
    VoyageStatus,
    Zone,
)

#: 时段
type DayPeriod = Literal["morning", "afternoon", "evening", "night", "unknown"]

#: 链路状态
type WorldLinkState = Literal["up", "unstable", "down"]

#: 世界推理给出的行动类型：只描述「做什么」，执行由 Aliya 决定
type ActionKind = Literal["wait", "observe", "check_in", "offer_help", "notify", "act"]


class TimeSignal(BaseModel):
    """时间信号：一律取 ClockService.now()。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    now: datetime
    timezone: str
    period: DayPeriod = "unknown"
    since_last_user_message_seconds: int | None = None
    since_last_aliya_message_seconds: int | None = None
    session_duration_seconds: int | None = None


class LinkSignal(BaseModel):
    """通讯链路信号。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    state: WorldLinkState = "up"
    since_minutes: int | None = None
    queued_user_messages: int = Field(default=0, ge=0)
    queued_aliya_messages: int = Field(default=0, ge=0)


class PresenceSignal(BaseModel):
    """扁平化后的用户状态信号。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    online_state: Literal["online", "away", "busy", "offline", "unknown"] = "unknown"
    online_since_minutes: int | None = None
    silence_minutes: int | None = None
    is_typing: bool = False
    typing_paused_seconds: int | None = None
    messages_last_15m: int = 0
    awaiting_result: bool = False
    pending_count: int = 0
    device: str | None = None
    #: 哪些字段拿不到，推理时要考虑不确定性
    unavailable_fields: list[str] = Field(default_factory=list)


class TaskSignal(BaseModel):
    """一条正在执行的任务信号（不含 task_id）。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    label: str
    agent_name: str
    elapsed_seconds: float = 0.0
    progress: float | None = None


class OutcomeSignal(BaseModel):
    """最近一次任务结果信号。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    status: Literal["ok", "partial", "failed", "cancelled"]
    #: 任务标签；一致性账本靠它把「消失的任务」与「结束的结果」精确配对。
    #: 旧轨迹没有这个字段时留空，此时不能用来解释具体任务的消失。
    label: str = ""
    finished_minutes_ago: int = Field(default=0, ge=0)
    elapsed_seconds: float = 0.0


class TaskSignals(BaseModel):
    """任务聚合信号。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    running: list[TaskSignal] = Field(default_factory=list)
    queued: int = Field(default=0, ge=0)
    recent_outcomes: list[OutcomeSignal] = Field(default_factory=list)


class AgentSignals(BaseModel):
    """工具聚合信号：只给数量与异常名单。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    total: int = 0
    idle: int = 0
    busy: int = 0
    abnormal: int = 0
    abnormal_agents: list[str] = Field(default_factory=list)


class HistoryPattern(BaseModel):
    """历史模式：样本天数不足时结论不可用。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    active_hours: list[int] = Field(default_factory=list)
    typical_session_minutes: int | None = None
    response_latency_p50_seconds: int | None = None
    proactive_sent: int = 0
    proactive_replied: int = 0
    last_proactive_minutes_ago: int | None = None
    sample_days: int = 0


class BeliefState(BaseModel):
    """对用户潜在状态的信念：只存概率，不存心理诊断标签。

    `uncertainty` 越高，行动选择应越偏向「先问清楚」而不是「直接推进」。
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    online_prob: float = Field(default=0.5, ge=0, le=1)
    engagement: float = Field(default=0.5, ge=0, le=1)
    readiness: float = Field(default=0.5, ge=0, le=1)
    uncertainty: float = Field(default=0.5, ge=0, le=1)
    evidence_count: int = Field(default=0, ge=0)
    updated_at: datetime | None = None


class WorldPrediction(BaseModel):
    """对下一时段的可验证预测。

    世界模型只有「先说会发生什么、再看有没有发生」才能被证伪。这里的每个
    概率都对应预测时域到达后能直接观测到的字段，桥接层据此计算 surprise：

    - `online_prob` ↔ `presence.online_state == "online"`（二值观测）
    - `reply_prob` ↔ 窗口内确实有对外行动发出后，是否有严格晚于行动的新用户消息
    - `task_done_prob` ↔ 窗口内结束的任务结果是否为 `ok`（二值观测）
    - `link_stable_prob` ↔ `link.state == "up"`（二值观测）

    预测只在达到 `horizon_minutes` 后的第一次推演核对；没有对应观测或没有
    实际开口记录时该项跳过。概率留空表示「这项没有判断」，不参与误差计算；
    不要用 0.5 伪装成有判断。
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    horizon_minutes: int = Field(default=30, ge=1, le=240)
    online_prob: float | None = Field(default=None, ge=0, le=1)
    reply_prob: float | None = Field(default=None, ge=0, le=1)
    task_done_prob: float | None = Field(default=None, ge=0, le=1)
    link_stable_prob: float | None = Field(default=None, ge=0, le=1)
    #: 一句话说明「接下来会发生什么」，供 Aliya 参考，不参与误差计算
    note: str = ""


class WorldInferenceDigest(BaseModel):
    """上一轮推演的摘要：只给结论，不给全文，避免上下文无限膨胀。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    inference_id: str
    revision: int = 0
    generated_at: datetime
    snapshot: str
    confidence: float = Field(default=0.0, ge=0, le=1)
    signals_used: list[str] = Field(default_factory=list)
    #: 上一轮承诺的预测；下一轮据此对账，而不是只看摘要
    prediction: WorldPrediction | None = None


class VoyageSignal(BaseModel):
    """当前航次：船在宇宙中飞行的状态。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    status: VoyageStatus = "cruise"
    destination: str | None = None
    eta_hours: float | None = Field(default=None, ge=0)
    gravity: float = Field(default=1.0, ge=0, le=2)
    note: str = ""

    @classmethod
    def from_ship(cls, voyage: ShipVoyage) -> VoyageSignal:
        return cls(
            status=voyage.status,
            destination=voyage.destination or None,
            eta_hours=voyage.eta_hours,
            gravity=voyage.gravity,
            note=voyage.note,
        )


class AliyaContext(BaseModel):
    """Aliya 主动提供的上下文：cosmos 只存不解读。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    relation_stage: str | None = None
    open_topics: list[str] = Field(default_factory=list)
    unspoken: list[str] = Field(default_factory=list)
    phase: Literal["daily", "maintenance", "crisis", "rest", "unknown"] = "unknown"
    last_intent: str | None = None
    #: 生活层上报的处境；cosmos 只存不解读
    location: str | None = None
    location_name: str | None = None
    activity: str | None = None
    comms: Literal["strong", "weak", "none"] | None = None
    free_minutes: int | None = None
    since_minutes: int | None = None
    interruptibility: Literal["high", "medium", "low"] | None = None
    energy: float | None = Field(default=None, ge=0, le=1)
    #: 她控制并上报的当前航次；cosmos 只用它解释船在宇宙中的状态
    voyage: VoyageSignal | None = None


class ReachablePlace(BaseModel):
    """步行可达、值得去的舱室（不含走廊等过道）。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    place: str
    name: str
    minutes: int = Field(ge=0)
    #: 甲板与功能区，帮她判断「下楼」「去工程区」这类空间关系
    deck: str | None = None
    zone: Zone | None = None
    #: 到了之后的通信条件与噪声
    signal: SignalLevel | None = None
    noise: NoiseLevel | None = None
    #: 到了之后适合做的事（舱室功能提示）
    activities: list[str] = Field(default_factory=list)


class SelfState(BaseModel):
    """她上报的自己；cosmos 存而不解读，不生成第二份状态。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    location: str | None = None
    location_name: str | None = None
    activity: str | None = None
    since_minutes: int | None = None
    interruptibility: Literal["high", "medium", "low"] | None = None
    energy: float | None = Field(default=None, ge=0, le=1)
    comms: Literal["strong", "weak", "none"] | None = None


class ShipSignal(BaseModel):
    """她所在舱室的通信条件、环境、航次与可达去向。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    comms: SignalLevel = "strong"
    #: 她此刻所在的舱室（移动中为正在经过的走廊）
    place: str | None = None
    place_name: str | None = None
    deck: str | None = None
    zone: Zone | None = None
    noise: NoiseLevel | None = None
    hazard: HazardLevel | None = None
    #: 最近能正常通信的舱室；已在其中时为当前位置
    nearest_signal_place: str | None = None
    nearest_signal_name: str | None = None
    nearest_signal_minutes: int | None = None
    #: 航次状态；曲率航行时全船通信中断，nearest_signal_* 为空
    voyage: VoyageSignal | None = None
    reachable: list[ReachablePlace] = Field(default_factory=list)


class SelfView(BaseModel):
    """世界推理对她处境的一句话判断；只给方向，不下命令。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    situation: str
    suggested_next: Literal["stay", "move", "interact"] | None = None
    reason: str = ""


class WorldTrendPoint(BaseModel):
    """一次观测的压缩快照：只保留状态变化与沉默/任务计数，供趋势推理。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    at: datetime
    online_state: Literal["online", "away", "busy", "offline", "unknown"] | None = None
    link_state: WorldLinkState | None = None
    silence_minutes: int | None = None
    messages_last_15m: int | None = None
    running_tasks: int = 0
    queued_tasks: int = 0
    last_outcome: Literal["ok", "partial", "failed", "cancelled"] | None = None


class WorldInput(BaseModel):
    """喂给世界推理的全部信号。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    generated_at: datetime
    time: TimeSignal
    link: LinkSignal = LinkSignal()
    #: 采集关闭时为 None，不是空对象
    presence: PresenceSignal | None = None
    tasks: TaskSignals = TaskSignals()
    agents: AgentSignals = AgentSignals()
    history: HistoryPattern | None = None
    aliya_context: AliyaContext | None = None
    #: 上一轮维护的信念；冷启动为 None
    belief: BeliefState | None = None
    #: 上一轮推演摘要，供「基于旧结论更新」而不是每次从零推断
    last_inference: WorldInferenceDigest | None = None
    #: 供推理侧锚定的实体短语（任务名、工具名、最近话题），不含消息原文
    anchors: list[str] = Field(default_factory=list)
    #: 生活层上报的自我状态与空间处境
    self_state: SelfState | None = None
    ship: ShipSignal | None = None
    #: 最近几次观测的压缩轨迹（含当前观测），供模型看趋势而不是单帧
    trend: list[WorldTrendPoint] = Field(default_factory=list)


class Hypothesis(BaseModel):
    """一条带依据的可能性。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    statement: str
    confidence: float = Field(ge=0, le=1)
    basis: str
    #: 这条假设用到了哪些输入信号；cosmos 侧会校验它必须落在 signals_used 内
    basis_signals: list[str] = Field(default_factory=list)


class ActionWindow(BaseModel):
    """行动窗口：给时机与方向，不下指令。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    window: str
    suggestion: str
    rationale: str
    #: 行动类型；端口不填时由 cosmos 按 suggestion 关键词推断
    kind: ActionKind = "wait"
    #: 期望价值：置信度 × 紧迫度 × 可打扰程度，由 cosmos 侧计算
    expected_value: float | None = Field(default=None, ge=0, le=1)
    #: 这一步指向的舱室；必须是 ship.reachable 中出现过的 id
    target: str | None = None


class ActionChoice(BaseModel):
    """一步 EFE 选择结果：给 Aliya 一个「现在最值得做什么」的排序依据。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    action: ActionKind
    window: str | None = None
    expected_value: float = Field(default=0.0, ge=0, le=1)
    #: 实用价值：推进目标 / 满足当前需求
    pragmatic: float = Field(default=0.0, ge=0, le=1)
    #: 认识价值：降低不确定性的信息增益
    epistemic: float = Field(default=0.0, ge=0, le=1)
    #: 打扰 / 误判成本
    cost: float = Field(default=0.0, ge=0, le=1)
    #: 一步 expected free energy：实用 + 认识 - 成本
    efe: float = Field(default=0.0, ge=-1, le=1)
    #: 有限时域前瞻的折扣后价值
    lookahead: float = Field(default=0.0, ge=-1, le=1)
    #: 选择依据：`efe + discount × lookahead`
    total_efe: float = Field(default=0.0, ge=-1, le=1)
    rationale: str = ""
    #: 由对应 ActionWindow 带过来的目的地
    target: str | None = None
    #: 因整体置信度不足被降级（侵入性行动 → observe）；Aliya 不应把降级结果当成方向
    gated: bool = False


class WorldInference(BaseModel):
    """世界推理结果。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    inference_id: str
    generated_at: datetime
    ttl_seconds: int = Field(default=600, ge=0)
    snapshot: str
    #: 1–3 条；不足由推理侧补「无明显信号」，超过截断并 WARNING
    hypotheses: list[Hypothesis] = Field(min_length=1, max_length=3)
    action_windows: list[ActionWindow] = Field(default_factory=list, max_length=3)
    signals_used: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0, le=1)
    #: cosmos 侧标记，不由推理侧写
    stale: bool = False
    #: 单调递增：并发推演靠它排序
    revision: int = Field(default=0, ge=0)
    #: 置信度分解：time / presence / tasks / history / model
    confidence_breakdown: dict[str, float] = Field(default_factory=dict)
    #: 本轮更新后的信念
    belief: BeliefState | None = None
    #: 信念各维度的变化量
    belief_delta: dict[str, float] = Field(default_factory=dict)
    #: 达到时域后的上一轮多维预测与本轮观测的加权 surprise（0–1）；
    #: 没有可核对预测时为 None，不再混入信念误差
    prediction_error: float | None = Field(default=None, ge=0, le=1)
    #: 上一轮信念的在线概率与本轮观测的误差（0–1）；只供诊断，不参与校准
    belief_error: float | None = Field(default=None, ge=0, le=1)
    #: 紧迫度与可打扰程度：给终端做打扰预算
    urgency: float = Field(default=0.0, ge=0, le=1)
    interruptibility: float | None = Field(default=None, ge=0, le=1)
    expected_value: float | None = Field(default=None, ge=0, le=1)
    #: 一步 EFE 选出的行动；没有可用候选时为 None
    action_choice: ActionChoice | None = None
    #: 对她处境的一句话判断；由 self_state / ship 信号推出
    self_view: SelfView | None = None
    #: 对下一时段的可验证预测；达到时域后据此计算 `prediction_error`
    prediction: WorldPrediction | None = None
    #: 本轮 surprise 的分项误差（online / reply / task / link），供轨迹归因
    prediction_breakdown: dict[str, float] = Field(default_factory=dict)
    #: 各预测维度当前的可靠度（0–1）；长期低的维度已退出 surprise
    prediction_reliability: dict[str, float] = Field(default_factory=dict)
    #: 与上一轮的世界自洽程度；低值表示有实体消失/瞬移且找不到证据
    state_consistency: float = Field(default=1.0, ge=0, le=1)
    #: 本轮找不到合理解释的丢失实体，如 `task:修复登录`
    dropped_entities: list[str] = Field(default_factory=list)


class WorldOutcomeReport(BaseModel):
    """Aliya 回写的行动结果。

    只报「我执行了哪个建议」这类行为事实，不含消息原文；`replied` 由 cosmos
    在下一轮观测里判定，Aliya 上报时留空。
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    inference_id: str
    action: ActionKind
    #: 行动来源：主动打扰 / 独立活动 / 其它回合
    origin: Literal["proactive", "activity", "user", "event", "manual"] = "proactive"
    executed: bool = True
    sent_at: datetime
    #: 判定字段：cosmos 填写，Aliya 不填
    replied: bool | None = None
    latency_seconds: float | None = Field(default=None, ge=0)


class WorldInferenceEvent(BaseModel):
    """`world.inference` 事件载荷。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    inference: WorldInference
    stale: bool = False
    #: 距生成时间
    age_seconds: float = Field(default=0.0, ge=0)
    trigger: Literal[
        "tick",
        "presence",
        "dispatch",
        "silence",
        "manual",
        "user_message",
        "link",
        "curiosity",
    ] = "tick"
