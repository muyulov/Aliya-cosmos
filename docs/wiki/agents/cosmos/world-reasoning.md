# 世界推理 Agent 接入规范

世界推理 agent 是 Aliya 的**后台参谋**：它不跟用户说话，只持续推演「现在世界是什么样、接下来可能发生什么、什么时候适合做什么」。

cosmos 对它的职责只有两件：**喂数据**、**搬结论**。

---

## 1. 定位：不是子 agent

| 维度 | 子 agent（如 Edit agent） | 世界推理 agent |
| --- | --- | --- |
| 注册 | 注册到 `AgentRegistryService` | **不注册** |
| 桌面 | 占一张卡片 | **不占桌面** |
| 调度 | 由 Aliya 通过 cosmos 启动 | **不可被调度**，只能被 cosmos 定时/事件触发推演 |
| 输入 | `AgentRequest`（结构化任务） | `WorldInput`（状态信号） |
| 输出 | `AgentResult`（业务结果） | `WorldInference`（参考结论） |
| 是否接触用户消息 | 否 | **否**（永不经手原始消息） |
| 是否有执行权 | 有（执行任务） | **无**（不触发任何调度） |
| 调用方 | cosmos（受 Aliya 指令） | cosmos（内部节奏） |
| 失败影响 | 单任务失败 | 丢弃本次推演，主链路不受影响 |

一句话：子 agent 是**手**，世界推理 agent 是**参谋**。参谋不签字，也不开枪。

### 1.1 三条硬约束

| 约束 | 含义 |
| --- | --- |
| 不占桌面 | `DesktopService` 不认识它，`describe_desktop()` 里不会出现 |
| 不触发调度 | 它的输出里即使写了「建议派 Edit agent」，cosmos 也不会执行；只有 Aliya 能启动任务 |
| 不经手消息 | 它拿不到原始用户消息，只拿到聚合后的信号（时间、活跃度、任务状态） |

---

## 2. 架构位置

```mermaid
flowchart LR
    subgraph SRC["信号源"]
        direction TB
        CLK["ClockService"]
        PRE["PresenceService"]
        RT["AgentRuntimeService"]
        REG["AgentRegistryService"]
        HIS["HistoryPattern"]
    end

    WB["WorldBridgeService<br/>组装 WorldInput"]
    PORT["WorldReasoningPort.infer()<br/>超时 30s"]
    WI["WorldInference<br/>校验 · 缓存 · 标 stale"]
    TS["TerminalService"]
    A["Aliya"]

    CLK --> WB
    PRE --> WB
    RT --> WB
    REG --> WB
    HIS --> WB
    WB --> PORT --> WI --> TS --> A

    style SRC fill:#f6f8fa,stroke:#d0d7de
    style A fill:#fff8e1,stroke:#e0c068
```

世界推理 agent 通过一个**端口**接入：

```python
class WorldReasoningPort(Protocol):
    async def infer(self, payload: WorldInput) -> WorldInference: ...
```

端口只有这一个方法。原因：

| 设计 | 理由 |
| --- | --- |
| 单方法 | 推演是纯函数式的「给状态 → 出结论」，不需要会话、不需要回调 |
| 无状态 | 状态由 cosmos 提供，推理侧不自行记忆，避免两份世界模型打架 |
| 可替换 | 换模型、换实现、换供应商不影响 cosmos；测试可注入假端口 |
| 可超时 | 单个 await 就能设超时，超时即丢弃 |

cosmos **不实现语义推理**，只做桥接。默认端口 `agent/cosmos/world/reasoning.py` 把聚合信号交给 `LLMService.chat_structured`，复用全局 `llm.chat` 端点做结构化推理；部署方仍可按同一协议注入自己的实现。

---

## 3. WorldInput

```python
class WorldInput(BaseModel):
    generated_at: datetime
    time: TimeSignal
    link: LinkSignal                       # 通讯链路状态
    presence: PresenceSignal | None
    tasks: TaskSignals
    agents: AgentSignals
    history: HistoryPattern | None
    aliya_context: AliyaContext | None    # 由 Aliya 选择性提供
    belief: BeliefState | None            # 上一轮维护的信念
    last_inference: WorldInferenceDigest | None  # 上一轮结论摘要
    anchors: list[str] = []               # 任务名/工具名/话题等实体短语
    self_state: SelfState | None = None   # 生活层上报的自我状态
    ship: ShipSignal | None = None        # 所在舱室环境、通信条件与步行可达去向
    trend: list[WorldTrendPoint] = []     # 最近几次观测的压缩轨迹
```

### 3.1 TimeSignal

```python
class TimeSignal(BaseModel):
    now: datetime
    timezone: str
    period: Literal["morning", "afternoon", "evening", "night", "unknown"]
    since_last_user_message_seconds: int | None
    since_last_aliya_message_seconds: int | None
    session_duration_seconds: int | None
```

时间一律取 `ClockService.now()`。推理侧不要自己 `datetime.now()`——测试要能冻结时间，多进程部署要避免时钟偏差。

### 3.1.1 LinkSignal

```python
class LinkSignal(BaseModel):
    state: Literal["up", "unstable", "down"]
    since_minutes: int | None
    queued_user_messages: int     # 中断期积压的用户消息数
    queued_aliya_messages: int    # 中断期她说了但没发出去的话
```

对应人设里的「曲率航行期间通讯中断」。cosmos 只知道链路状态与积压量，不知道也不需要知道航行细节——推演要用的是「现在说不了话，而且积压了几条」，而不是曲率公式。

### 3.2 PresenceSignal

```python
class PresenceSignal(BaseModel):
    online_state: Literal["online", "away", "busy", "offline", "unknown"]
    online_since_minutes: int | None
    silence_minutes: int | None
    is_typing: bool
    typing_paused_seconds: int | None
    messages_last_15m: int
    awaiting_result: bool
    pending_count: int
    device: str | None
    unavailable_fields: list[str]     # 哪些字段拿不到，推理时要考虑不确定性
```

要点：

| 要点 | 说明 |
| --- | --- |
| 扁平化 | 只给结论性信号，不给整份 `PresenceSnapshot`（避免推理侧复刻 cosmos 的状态模型） |
| 显式不可用 | `unavailable_fields` 让推理侧知道「哪些维度是盲的」，而不是把缺失当成 0 |
| 采集关闭时整体为 `None` | 不是空对象，避免把「没采」误读为「用户很安静」 |

### 3.3 TaskSignals

```python
class TaskSignals(BaseModel):
    running: list[TaskSignal]         # 正在执行
    queued: int
    recent_outcomes: list[OutcomeSignal]   # 最近 5 条，含成功/失败/耗时

class TaskSignal(BaseModel):
    label: str            # 一句话描述，不含 task_id
    agent_name: str
    elapsed_seconds: float
    progress: float | None

class OutcomeSignal(BaseModel):
    status: Literal["ok", "partial", "failed", "cancelled"]
    label: str            # 任务标签；账本据此把「消失的任务」与「结束的结果」精确配对
    finished_minutes_ago: int
    elapsed_seconds: float
```

### 3.4 AgentSignals

```python
class AgentSignals(BaseModel):
    total: int
    idle: int
    busy: int
    abnormal: int
    abnormal_agents: list[str]        # 展示名，用于"编辑台出问题了"这类表述
```

只给聚合结果与异常名单。**不给完整桌面快照**：参谋不需要知道第 4 张卡片叫什么，只需要知道「有没有工具可用」。

### 3.5 HistoryPattern

```python
class HistoryPattern(BaseModel):
    active_hours: list[int]              # 0–23，按历史互动频率排序的前 6 个
    typical_session_minutes: int | None
    response_latency_p50_seconds: int | None
    proactive_sent: int                  # 统计窗口内主动消息数（默认 14 天）
    proactive_replied: int               # 其中得到回应的数量
    last_proactive_minutes_ago: int | None
    sample_days: int                     # 统计覆盖天数，< 3 时结论不可用
```

`sample_days < 3` 时，推理侧应把 `active_hours` 视为不可用。**两天数据总结不出作息规律。** 默认 LLM 端口下发时若 `sample_days < history.min_sample_days`，会移除 `active_hours` 并标记 `sample_sufficient=false`；样本充足时标记 `true` 并保留活跃时段。

### 3.6 AliyaContext

```python
class AliyaContext(BaseModel):
    relation_stage: str | None = None      # 由 Aliya 定义含义，cosmos 不理解
    open_topics: list[str] = []            # 未收尾的话题，如 "上次没说完的排障"
    unspoken: list[str] = []               # 只对玩家说过、还没说完的话
    phase: Literal["daily", "maintenance", "crisis", "rest", "unknown"] = "unknown"
    last_intent: str | None = None         # 上一轮 Aliya 的意图标签
    # 生活层上报的处境；cosmos 只存不解读
    location: str | None = None            # 当前舱室 id，如 "engine"
    location_name: str | None = None       # 舱室展示名
    activity: str | None = None            # 正在做的事，可直接说出口的一句话
    comms: Literal["strong", "weak", "none"] | None = None  # 所在舱室的通信条件
    free_minutes: int | None = None        # 手上这件事还剩多少分钟
    since_minutes: int | None = None       # 这件事已经做了多久
    interruptibility: Literal["high", "medium", "low"] | None = None
    energy: float | None = None            # 0–1
    voyage: VoyageSignal | None = None     # 她控制并上报的当前航次（巡航/曲率/轨道/靠泊）
```

这一块是**由 Aliya 主动提供**的：`ControlService.set_aliya_context(ctx)`。cosmos 只存不解读。不给时字段为 `None`。

`voyage` 来自她自己的 `data/Aliya/voyage.json`：Aliya 用 `control_ship` 工具改航向、进出曲率、调人造重力后上报；cosmos 的 `_ship_signal()` 优先采用它，没有上报时才用船图里的默认航次。曲率航行时 `comms` 会被强制视为 `none`。

`location / location_name / activity / comms / free_minutes / since_minutes / interruptibility / energy` 来自 `data/Aliya/activity.json` 的真实生活状态，不是推测。`comms` 是**她所在舱室**的通信条件，和 Aliya↔cosmos 的心跳链路（`link`）是两件事；控制面收到 `comms` 时会同步给 `TerminalService.set_comms()`，由终端决定积压与延迟。

加这个字段的理由：世界推理不是纯看用户，也要知道 Aliya 手头有没有没收尾的事、现在处在什么处境。否则推演出来的建议会和她正在进行的话题冲突。

`phase` 对应她的日常：`daily` 闲聊、`maintenance` 在修东西、`crisis` 出事、`rest` 休整或失眠。她只对玩家说过的话放 `unspoken`，这部分不写进任何对外的摘要。

### 3.7 BeliefState

```python
class BeliefState(BaseModel):
    online_prob: float          # 0–1，用户此刻在线的概率
    engagement: float           # 0–1，当前参与对话的程度
    readiness: float            # 0–1，适合推进任务/话题的程度
    uncertainty: float          # 0–1，越高越应该先观察或确认
    evidence_count: int         # 已累积多少轮证据
    updated_at: datetime | None
```

这是**连续信念**，不是心理诊断标签。它只回答「有多确定」，不回答「用户是什么人」。`uncertainty` 直接参与 EFE：越高，观察/确认类行动的权重越大。

### 3.8 WorldInferenceDigest

```python
class WorldInferenceDigest(BaseModel):
    inference_id: str
    revision: int
    generated_at: datetime
    snapshot: str
    confidence: float
    signals_used: list[str]
    prediction: WorldPrediction | None = None   # 上一轮承诺的预测，供本轮对账
```

只给上一轮结论的摘要，不给全文。目的是让推理侧能「在旧结论上更新」，又不会把历史推演全文塞进上下文。

### 3.9 SelfState

```python
class SelfState(BaseModel):
    location: str | None = None            # 当前舱室 id
    location_name: str | None = None       # 舱室展示名
    activity: str | None = None            # 正在做的事
    since_minutes: int | None = None       # 这件事已经做了多久
    interruptibility: Literal["high", "medium", "low"] | None = None
    energy: float | None = None            # 0–1
    comms: Literal["strong", "weak", "none"] | None = None
```

由 Aliya 上报，cosmos **只存不解读**，不据此生成第二份生活状态。缺字段表示未知，不是「正常」。

### 3.10 ShipSignal

```python
class ShipSignal(BaseModel):
    comms: Literal["strong", "weak", "none"] = "strong"
    place: str | None = None              # 当前舱室 id（移动中为经过的走廊）
    place_name: str | None = None
    deck: str | None = None               # A 居住科研 / B 工程
    zone: Literal["command", "habitation", "lab", "engineering",
                  "utility", "access", "transit"] | None = None
    noise: Literal["quiet", "moderate", "loud"] | None = None
    hazard: Literal["none", "noise", "vacuum", "radiation"] | None = None
    nearest_signal_place: str | None = None   # 最近的强信号舱室（不含走廊）
    nearest_signal_name: str | None = None
    nearest_signal_minutes: int | None = None
    voyage: VoyageSignal | None = None        # 当前航次（宇宙巡航 / 曲率航行 / 轨道 / 靠泊）
    reachable: list[ReachablePlace] = []
```

描述她所在位置的通信条件、环境与可达去向。`place / place_name / deck / zone / noise / hazard / comms`
来自她上报的位置与船图；`nearest_signal_place` 按步行时间计算最近的强信号非走廊舱室；
`location` 或 `comms` 缺失时 `reachable` 为空、`nearest_signal_*` 为空。

`VoyageSignal` 描述船在宇宙中飞行的状态：`status` 取 `docked / orbit / cruise / curvature`，
`destination / eta_hours / gravity / note` 给出目的地、预计到达小时数、人造重力与一句话说明。
它优先取 Aliya 上报的航次（她可以控制飞船），没有上报时才回退到船图的默认 `voyage`。
`status == "curvature"` 时曲率航行导致全船通信中断：`comms` 强制为 `none`、`nearest_signal_*` 为空，
提示词要求模型不要再建议「去有信号的舱室」，而是等待或做船上维护；`cruise` 为正常宇宙巡航。

### 3.11 ReachablePlace

```python
class ReachablePlace(BaseModel):
    place: str    # 舱室 id，必须来自 data/world/ship.json
    name: str     # 展示名
    minutes: int  # 真实步行分钟数
    deck: str | None = None
    zone: Literal["command", "habitation", "lab", "engineering",
                  "utility", "access", "transit"] | None = None
    signal: Literal["strong", "weak", "none"] | None = None
    noise: Literal["quiet", "moderate", "loud"] | None = None
    activities: list[str] = []   # 到了之后环境里可做的事的例子，不是固定清单
```

船图是共享只读事实（`agent/cosmos/contracts/ship.py` + `data/world/ship.json`），cosmos 与 Aliya 都只读。
世界推理把「4 分钟步行范围内、值得去的非走廊舱室」放进 `reachable`，按耗时排序，并带上到达后的信号、
噪声与可做的事：这样模型能判断「去食堂再回消息」要花 2 分钟、到了信号才满格，而不是把移动当成瞬移。
走廊（`zone=transit`）只用于通行，不进入 `reachable`，也不能作为 `target`。

### 3.12 WorldPrediction

```python
class WorldPrediction(BaseModel):
    horizon_minutes: int = 30                 # 预测时域
    online_prob: float | None                 # 届时用户在线概率
    reply_prob: float | None                  # 若开口，用户会回应的概率
    task_done_prob: float | None              # 运行中任务顺利结束的概率
    link_stable_prob: float | None            # 通讯链路保持可用的概率
    note: str = ""                            # 一句话：接下来会发生什么（默认 LLM 端口 ≤ 60 字）
```

世界模型只有「先说会发生什么、再看有没有发生」才能被证伪。预测只在达到 `horizon_minutes` 后的第一次推演核对：`online_prob` 对照 `presence.online_state == "online"`，`link_stable_prob` 对照 `link.state == "up"`，`task_done_prob` 只看窗口内结束的任务是否为 `ok`；`reply_prob` 只有在窗口内确实有对外行动（`check_in / offer_help / notify / act`）发出记录时才计分，且用户消息必须严格晚于该行动。待核对预测单独排队，高频推演不会把未到时的预测冲掉；超过 `horizon_minutes × 2`（最少 10 分钟）的旧预测不再归因。留 `null` 表示这项没判断，不允许用 `0.5` 伪装成有判断。

### 3.13 WorldTrendPoint

```python
class WorldTrendPoint(BaseModel):
    at: datetime
    online_state: Literal["online", "away", "busy", "offline", "unknown"] | None
    link_state: WorldLinkState | None
    silence_minutes: int | None
    messages_last_15m: int | None
    running_tasks: int = 0
    queued_tasks: int = 0
    last_outcome: Literal["ok", "partial", "failed", "cancelled"] | None
```

桥接层保留最近 8 次观测的压缩轨迹，状态未变时只更新时间戳，不重复占位；`trend` 作为可用信号下发，模型可用它判断变化趋势而不是只看单帧。趋势字段不参与输入指纹缓存，避免每次时间戳变化都让缓存失效。

---

## 4. WorldInference

```python
class WorldInference(BaseModel):
    inference_id: str
    generated_at: datetime
    ttl_seconds: int = 600
    snapshot: str                                   # 状态摘要，1–3 句
    hypotheses: list[Hypothesis]                    # 1–3 条
    action_windows: list[ActionWindow]              # 0–3 条
    signals_used: list[str]                         # 用到了哪些信号
    confidence: float                               # 端口自报置信度
    stale: bool = False                             # cosmos 侧标记，不由端口写
    revision: int = 0                               # 单调递增，并发推演排序用
    confidence_breakdown: dict[str, float] = {}     # cosmos 侧校准分解
    belief: BeliefState | None = None               # 更新后的信念
    belief_delta: dict[str, float] = {}             # 各维度变化量
    prediction_error: float | None = None           # 达到时域后的多维预测 surprise；无预测时为 None
    belief_error: float | None = None               # 信念在线概率误差；只作诊断，不参与校准
    urgency: float = 0.0                            # 紧迫度
    interruptibility: float | None = None           # 当前可打扰程度
    expected_value: float | None = None             # 置信度×紧迫度×可打扰度
    action_choice: ActionChoice | None = None       # 有限时域 EFE 选出的行动
    self_view: SelfView | None = None               # 对她处境的一句话判断
    prediction: WorldPrediction | None = None       # 对下一时段的可验证预测
    prediction_breakdown: dict[str, float] = {}     # 本轮 surprise 分项（online/reply/task/link）
    prediction_reliability: dict[str, float] = {}   # 各预测维度的当前可靠度（0–1）
    state_consistency: float = 1.0                  # 与上一轮的世界自洽程度（0–1）
    dropped_entities: list[str] = []                # 找不到解释的丢失实体（如 task:修复登录）

class Hypothesis(BaseModel):
    statement: str        # "你可能在忙别的，稍后会回来"
    confidence: float     # 0–1
    basis: str            # "最近 15 分钟无消息，但设备仍在线"
    basis_signals: list[str] = []  # 依据落在哪些输入信号上

class ActionWindow(BaseModel):
    window: str           # "接下来的 30 分钟"
    suggestion: str       # "适合发一条轻松的问候"
    rationale: str        # "用户在晚间活跃，且当前无未完成任务"
    kind: ActionKind = "wait"  # wait/observe/check_in/offer_help/notify/act
    expected_value: float | None = None  # cosmos 侧按置信度/紧迫度补
    target: str | None = None  # 目的地舱室 id，必须来自 ship.reachable

class ActionChoice(BaseModel):
    action: ActionKind
    window: str | None = None
    expected_value: float = 0.0
    pragmatic: float = 0.0    # 实用价值
    epistemic: float = 0.0    # 认识价值（降低不确定性）
    cost: float = 0.0         # 打扰/误判成本
    efe: float = 0.0          # 实用 + 认识 - 成本
    lookahead: float = 0.0    # 折扣后的前瞻价值
    total_efe: float = 0.0    # efe + discount × lookahead
    rationale: str = ""
    target: str | None = None # 由对应 ActionWindow 带过来的目的地
    gated: bool = False       # 置信不足被降级为 observe；Aliya 不应把它当方向

class SelfView(BaseModel):
    situation: str        # 用「你」称呼她，≤ 40 字
    suggested_next: Literal["stay", "move", "interact"] | None = None
    reason: str = ""
```

`ActionKind` 取值为 `wait / observe / check_in / offer_help / notify / act`。端口负责写 `inference_id / snapshot / hypotheses / action_windows / signals_used / confidence / self_view / prediction`（`action_windows` 内可带 `target`）；`revision / confidence_breakdown / belief / prediction_error / belief_error / prediction_breakdown / urgency / action_choice` 由 cosmos 侧补齐，端口不写也不会被拒绝。

### 4.1 格式约束

| 约束 | 规则 |
| --- | --- |
| `snapshot` | 1–3 句，契约上限 200 字；默认 LLM 端口按 120 字约束并裁剪；写事实与推断，不写指令 |
| `hypotheses` | 1–3 条；一条都没有时补「无明显信号」；超过 3 条截断并 WARNING |
| `confidence` | 与 `basis` 同时给；无依据的假设不允许出现 |
| `basis_signals` | 出现时必须落在 `signals_used` 内；不接地的假设会被丢弃 |
| `action_windows` | 是「什么时机适合做什么」，不是「你应该做什么」；`kind` 缺省时由 cosmos 推断 |
| `self_view.situation` | 用她能理解的第二人称口吻，≤ 40 字；空串视为没给 |
| `self_view.suggested_next` | 只能是 `stay / move / interact`；其它值丢弃为 `None` |
| `target` | 必须是 `ship.reachable` 中出现的舱室 id；不在名单内的一律丢弃 |
| 空间约束 | 提示词说明她独自在船上、没有别的船员；信号不足而需要说话时优先考虑去 `nearest_signal_place`；夜里或精力低时不建议去吵闹、真空或辐射舱室久留 |
| 正文长度 | 默认 LLM 端口约束：`statement` ≤ 40 字、`basis` ≤ 50 字、`window / suggestion / rationale` 各 ≤ 40 字、`self_view.situation / reason` 各 ≤ 40 字、`prediction.note` ≤ 60 字；超长按句界裁剪 |
| 不写用户消息原文 | 只允许聚合指标 |
| 不写 agent 内部标识 | 用展示名 |
| 不越信息差 | 不解释时间同步、不提装置、不提 Doll 与寿命；建议里也不能出现「告诉她真相」这类方向 |
| 不用工程词 | 写「工作台在忙」不写「agent 并发已满」；写「你」不写「用户/玩家」；正文里泄漏的内部字段名由端口替换为自然中文，清洗不干净的条目直接丢弃，不转发给 Aliya |
| 不替她决定说什么 | 只给时机与方向，措辞是她的 |

### 4.2 反例

| 反例 | 问题 |
| --- | --- |
| `suggestion: "立即给用户发消息"` | 变成指令，侵蚀 Aliya 的决策权 |
| `basis: "用户 19:01 说'今天好累'"` | 引用消息原文，违反「不经手消息」 |
| `hypothesis: "用户 87% 概率在加班"` | 无依据的精确概率，伪科学 |
| `suggestion: "建议向她解释时间同步的原理"` | 直接踩信息差，属于设定禁区 |
| `snapshot: "Aliya 的 agent 空闲"` | 工程词混进世界观，她看不懂也不该看到 |
| `suggestion: "趁她现在心软，提那个要求"` | 把状态当成操纵手段，人设与产品都不允许 |

---

## 5. 触发时机

| 触发 | 条件 | 说明 |
| --- | --- | --- |
| 定时对账 | 每 `triggers.reconcile_seconds`（默认 600s） | 兜底路径强制刷新但复用指纹缓存；输入未变且旧结论仍在 TTL 内时不调模型；`tick` 的 0.2 只用于轨迹标注，不再被显著性门控拦掉 |
| 在线状态变化 | `online.state` 值变化 | 最重要的一类：离线↔在线直接改变「能不能说话」 |
| 任务批次结束 | `dispatch` 完成（ok / partial / failed） | 用户可能正在等结果；`triggers.dispatch_finished=false` 可关闭 |
| 链路状态变化 | 重点是 `link.state` 从 `down` 恢复为 `up` | 中断期积压的话要不要现在说，是重要判断 |
| 静默跨越阈值 | `silence_minutes` 跨越 30 / 120 / 360 分钟 | 越久越需要重新评估 |
| Aliya 主动请求 | `ControlService.refresh_world()` | 拉模式，Aliya 想立刻要一份新推演 |
| 好奇心 | 信念不确定性 ≥ `curiosity.uncertainty_threshold`，且距上次满足 `interval_seconds` | 没有外部事件时的认识性行动；受每小时 `max_per_hour` 约束，输入未变时命中指纹缓存不调模型 |
| 用户消息到达 | **默认不触发** | 用户正在对话，此时 Aliya 有实时上下文，推演反而添乱；可用 `triggers.user_message` 显式打开 |

### 5.1 节流

```text
候选触发 → 规则/分类器打分
        → 低于 min_salience 丢弃
        → 按「事件类型 + 实体」去重（半个窗口内只算一次）
        → 动态窗口（高显著 30s / 低显著最长 300s）
        → 窗口内只补发一次，用最新信号
        → 正在推演时不叠加新任务（标记 dirty，结束后补一次）
```

有训练好的 `world.triggers.model_path` 时，打分由 `sigmoid(w·x)` 接管；文件缺失、损坏或只有单一类别样本时自动退回规则。手动触发始终放行。

节流的意义：一次在线状态抖动会连带 `activity`、`typing` 多个事件，不合并就会连环触发。

### 5.2 超时

| 项 | 默认 | 行为 |
| --- | --- | --- |
| `infer_timeout_seconds` | 30 | 单次推演总预算：首次调用最多占一半（默认 15s），修复共享剩余预算且不放大 `max_tokens`；超时取消本次，有旧结果时保留并标 `stale=true`，冷启动时返回 `None` |
| 连续失败 | 3 次 | 暂停自动触发 5 分钟（指数退避），期间只响应 `refresh_world()` |
| 首次推演失败 | —— | 不发事件；Aliya 侧 `get_world_view()` 返回 `None` |

**推演失败绝不能阻塞对话与调度**：它在独立的异步任务里跑，主链路的 `await` 只有 `EventBus.publish`。

---

## 6. 转发给 Aliya

### 6.1 事件

```python
class WorldInferenceEvent(BaseModel):
    inference: WorldInference
    stale: bool                     # 是否基于过期信号
    age_seconds: float              # 距生成时间
    trigger: Literal[
        "tick", "presence", "dispatch", "silence", "manual",
        "user_message", "link", "curiosity",
    ]
```

事件名 `world.inference`，订阅方只有 Aliya。

### 6.2 呈现给 Aliya 的形态

端口返回的 `hypothesis.statement`、`action_window.suggestion` 与顺序**原样保留**；cosmos 只追加校验与校准字段，不改写文本。以下约束在 LLM 提示词里声明，并在端口归一化与桥接层各校验一次。理由：

- 概括会丢失置信度与依据，而这两项正是 Aliya 判断该不该采纳的关键。
- cosmos 一旦开始「总结」，就等于在替推理侧下结论，违反「不改写」原则。

cosmos 允许做的处理：

| 处理 | 说明 |
| --- | --- |
| Schema 校验 | 字段缺失、类型错误、`hypotheses` 为空 → 丢弃并 WARNING |
| 证据接地 | `basis_signals` 不在 `signals_used` 内 → 丢弃该假设 |
| 置信度校准 | 拆成 `confidence_breakdown`，温度缩放后再与证据权重融合 |
| 信念更新 | 写入 `belief / belief_delta / belief_error`；预测核对写入 `prediction_error`，两者分开，供下一轮使用 |
| 行动选择 | 按 `urgency / interruptibility / belief` 计算 `action_choice`，只作排序建议 |
| 截断 | 单条文本超长按字符截断并标注（不改语义） |
| 标记过期 | `stale` / `age_seconds` / `revision` 由 cosmos 填 |
| 排序 | `hypotheses / action_windows` **不改**；`action_choice` 是 cosmos 侧的 EFE 排序 |
| 自我视角 | `self_view` 原样交给 Aliya；`ActionWindow.target` 会带到 `ActionChoice.target` |
| 选择性前瞻 | 整体置信度低于 `calibration.min_action_confidence` 时，侵入性行动降级为 `observe` 并标 `gated=True`，同时清空 `target` |

`action_choice` 现在会被 Aliya 侧消费：`AliyaRuntime._world_action()` 把 `action / observe / check_in / …` 映射成 `stay / move / interact`，作为**生活层的方向输入**（例如「去有信号的地方」），不直接替她排活动、也不替她决定说什么。真正的活动仍由 `LifeLoop` 与规划器决定。

### 6.3 拉取

```python
await control.get_world_view(force=False)
# → WorldInference | None
```

`force=True` 会立即触发一次推演并等待（受 `infer_timeout_seconds` 约束）。默认走缓存，超过 `ttl_seconds` 则返回 `stale=True` 的旧结果，而不是 `None`——**旧的参考比没有参考好**。

`force=True` 只绕过节流/退避，不一定绕开缓存：事件触发与 `refresh_world()` 带 `reuse=True`，显式 `get_world_view(force=True)` 默认不复用，以拿到新结果。

---

## 7. 与用户状态、自主行动的关系

```mermaid
flowchart LR
    PS["PresenceSnapshot"]
    AR["AgentRuntimeState"]
    CK["ClockService"]
    TSK["TaskSignals"]
    HP["HistoryPattern"]
    CC["ConversationContext"]

    PS --> WI["WorldInput"]
    AR --> WI
    CK --> WI
    TSK --> WI
    HP --> WI
    WI --> WR["世界推理"] --> INF["WorldInference"]

    PS --> DEC["Aliya 决策<br/>是否主动说话"]
    AR --> DEC
    CC --> DEC
    INF --> DEC
    DEC --> OUT["deliver / notify / send_proactive"]

    style DEC fill:#fff8e1,stroke:#e0c068
```

三份数据各司其职，**不能互相替代**：

| 数据 | 回答的问题 | 时效 |
| --- | --- | --- |
| `PresenceSnapshot` | 用户**现在**什么状态 | 秒级 |
| `DesktopSnapshot` | 工具**现在**能不能用 | 秒级 |
| `WorldInference` | **接下来**可能发生什么 | 分钟级 |

Aliya 判断「要不要主动说话」时三者都要看：状态说「合适」，工具说「空闲」，推演说「30 分钟内用户可能回来」→ 更倾向于等；推演说「用户不会回来了」→ 更倾向于留消息。

**cosmos 不替她做这个权衡。** 它只保证三份数据都准时、准确、可解读地送到。

---

## 8. 失败与降级

| 场景 | 行为 |
| --- | --- |
| 默认端口 | 内置 LLM 实现，复用 `llm.chat`；`world.enabled=false` 时完全不触发 |
| `llm.chat` 未配密钥 | 启动期 WARNING（带模型与地址）；推演调用失败，按下面的抛错路径降级；进程照常启动 |
| 端点不可达 / 模型名错误 | 启动期不做网络探测，首次推演失败后才暴露并降级 |
| `infer()` 抛错 | 丢弃本次，WARNING，不影响其它事件；有旧结果则继续用旧结果 |
| `infer()` 超时 | 取消；有旧结果保留并标 `stale`，冷启动时返回 `None` |
| 返回非法结构 | 先补一次更严格的 JSON 指令并共享剩余超时预算（不放大 `max_tokens`）；仍失败则丢弃，WARNING，记录字段路径（不记内容） |
| 输入信号缺失 | 用 `None` 与 `unavailable_fields` 表达，**不填默认值伪装完整** |
| `HistoryPattern.sample_days < 3` | 照常传，由推理侧自行判断可用性 |
| 事件订阅方离线 | 缓存最新一份，重连后补发 |

---

## 9. 测试

端口是注入点，测试不需要真实推理服务：

```python
class FakeWorldReasoning:
    async def infer(self, payload: WorldInput) -> WorldInference:
        return WorldInference(
            inference_id="inf_test",
            generated_at=payload.generated_at,
            snapshot="你离线 2 小时了，这个点你通常在线",
            hypotheses=[
                Hypothesis(
                    statement="你可能在忙别的事",
                    confidence=0.5,
                    basis="没有消息，但设备还连着",
                    basis_signals=["presence"],
                ),
                Hypothesis(
                    statement="你可能已经休息了",
                    confidence=0.3,
                    basis="已经过了 22 点",
                    basis_signals=["time"],
                ),
            ],
            action_windows=[
                ActionWindow(
                    window="接下来 30 分钟",
                    suggestion="适合留一句轻松的话",
                    rationale="你习惯在 22 点前后回来",
                )
            ],
            signals_used=["time", "presence"],
            confidence=0.6,
        )

bridge = WorldBridgeService(clock, presence, runtime, registry, bus, llm, settings.agent)
bridge.set_port(FakeWorldReasoning())
```

生产代码不传 `port` 时默认构造 `LLMWorldReasoningPort`（复用 `llm.chat`）；测试可注入假端口。

---

## 10. 配置

```yaml
agent:
  cosmos:
    world:
      enabled: true
      infer_timeout_seconds: 30
      ttl_seconds: 600
      failure_backoff_seconds: 300
      max_hypotheses: 3
      llm:
        model: null        # null = 沿用 llm.chat.model
        light_below_salience: 0.5 # 低显著/定时/好奇心走轻量短提示，模型不变
        temperature: 0.4
        max_tokens: 2400
      history:
        window_days: 14
        min_sample_days: 3
      triggers:
        presence_change: true
        dispatch_finished: true
        silence_thresholds_minutes: [30, 120, 360]
        user_message: false
```

`enabled=false` 时 `WorldBridgeService` 仍启动（保持依赖图稳定），但不注册定时器与事件订阅，`get_world_view()` 恒返回 `None`。

上面只是最小配置；显著性门控、信念、EFE 前瞻、校准与轨迹的完整调参项见 11.3。

### 10.1 换成更便宜的模型

世界推理默认复用 `llm.chat` 的模型。只把后台推演换成同一端点上的便宜模型，不影响 Aliya 主对话：

```yaml
agent:
  cosmos:
    world:
      llm:
        # 填 llm.chat.base_url 这个端点实际提供的模型名，例如更小的 flash / mini 档
        model: <同一端点上的便宜模型名>
        light_below_salience: 0.5 # 低于该显著性的事件走轻量短提示路径
        temperature: 0.3 # 推演是归纳任务，0.2–0.5 足够
        max_tokens: 2400 # 过小会截断 JSON；先约束输出长度再考虑下调
```

| 项 | 说明 |
| --- | --- |
| `model` | 必须是 `llm.chat.base_url` 提供的模型名；`null` 表示沿用 `llm.chat.model` |
| `light_below_salience` | 普通事件显著性低于该值时走轻量短提示路径；`tick` 与好奇心始终轻量，手动刷新始终完整；模型保持不变 |
| `base_url` / `api_key` | 世界推理不单独配置，始终复用 `llm.chat` |
| 验证 | 重启后看日志 `LLM 调用完成` 的「模型」字段；首次推演失败会 WARNING，并保留旧结果 |
| 省钱 | 推演由触发与指纹缓存控制；调大 `triggers.reconcile_seconds`、合并窗口可进一步减少调用 |

如果便宜模型在另一家供应商、需要另一个 `base_url`：当前世界推理只走 `llm.chat` 端点，无法单独指定地址。要么把 `llm.chat` 整体指向该供应商（Aliya 主对话也会一起换），要么先给 `LLMService` 增加独立端点，再把 `world.llm` 指过去。

---

## 11. 触发门控、信念与校准（实现补充）

当前实现把「何时推」与「推什么」拆开，并给结果加了三层保护。

### 11.1 显著性门控

`services/world_trigger.py` 用规则给事件打分，低于 `triggers.min_salience` 直接丢弃：

| 事件 | 显著性 | 说明 |
| --- | --- | --- |
| 在线状态翻转 | 0.6–0.95 | `offline` 最高，`online` 次之；`busy` 最低但仍可触发 |
| 静默跨阈值 | 0.7 + 分钟/900 | 30 / 120 / 360 分钟分别触发 |
| 任务结束 | 0.5–0.9 | 失败高于部分成功，成功也需要轻量收尾 |
| 链路状态变化 | 0.4–0.75 | `up` 最高（恢复后判断积压），`down` 最低 |
| 用户消息 | 0.7 | 默认关闭，避免对话中添乱 |
| 定时对账 | 0.2 | 只作轨迹标注；实际兜底由 `_tick_loop` 直接强制刷新，不经过门控，但仍走指纹缓存 |
| 好奇心 | 0.25 + 0.6 × 不确定性 | 低于 0.35 时不触发；不交给离线分类器打分，避免旧权重压掉自主探索 |

高显著事件用 `high_salience_window_seconds`（默认 30s），低显著事件用 `low_salience_window_seconds`（默认 300s）；同一实体在半个窗口内重复出现只算一次。静默巡检按 60s 检查阈值，不依赖定时对账。

### 11.2 信念与推演排序

- `WorldInput.belief` / `WorldInference.belief` 让推理基于上一轮信念更新，而不是每次从零推断；`belief_error` 记录上一轮在线信念与本轮观测的误差，`prediction_error` 只记录达到时域后的多维预测误差。
- `belief.observation_weight` 控制新旧信念混合比例（0=完全信旧信念，1=完全信本轮观测）；`belief.enabled=false` 时每轮从零推断。
- `belief.uncertainty` 不再由假设置信度平均反推，而由证据缺口（0.4）、模型自报把握不足（0.3）与历史预测不可靠（0.3）合成，再叠加世界不一致的直接惩罚 `(1 − consistency) × 0.3`；`belief_delta` 包含这次惩罚。
- `revision` 单调递增；Aliya 按它丢弃旧版本，并发推演不会回退到旧结论。
- 输入指纹缓存（去掉时间戳、信念、上一轮摘要）避免相同状态下重复调用端口；事件、好奇心与定时对账都走指纹缓存，命中缓存视为一次成功刷新，会清除上次失败的 `stale` 标记，但不清零失败计数与退避。
- 定时兜底与 `dispatch_finished` 分别由 `reconcile_seconds` 和 `triggers.dispatch_finished` 控制；历史窗口由 `world.history.window_days` 传给终端统计。

### 11.3 校准、证据与轨迹

- `confidence_breakdown` 把置信度拆成 `model / time / presence / tasks / history`，再用温度缩放抑制模型自报偏高。
- 假设带 `basis_signals`：出现时必须落在 `signals_used` 内，否则丢弃；低于 `min_hypothesis_confidence` 的假设也不进入决策。
- `urgency × interruptibility × confidence = expected_value`，给终端做打扰预算。
- 每次推演写一行 `data/state/world_trace.jsonl`（输入指纹、触发原因、结论、信念、置信度分解、预测与一致性、`belief_error`、`verified_predictions`、`route`），用于离线回放与阈值调参；超过 `trace_max_bytes` 轮转为 `.1`。
- `state_consistency` 由 `world/ledger.py` 产出：任务凭空消失、位置无证据跳变都会拉低一致度，进而折价置信度并抬高不确定性；采集关闭不算不一致。

```yaml
      triggers:
        min_salience: 0.35
        high_salience_window_seconds: 30
        low_salience_window_seconds: 300
        reconcile_seconds: 600
        dispatch_finished: true
      belief:
        enabled: true
        observation_weight: 0.6
      policy:
        horizon: 2
        discount: 0.8
      calibration:
        temperature: 1.5
        model_weight: 0.45
        evidence_weight: 0.55
        min_hypothesis_confidence: 0.2
        report_path: data/state/world_calibration.json
        report_min_samples: 20
      trace_enabled: true
      trace_max_bytes: 5000000
```

### 11.4 离线校准与轻量分类器

轨迹里的 `prediction_error` 可以当**代理标签**：误差低，说明被核对的那轮结论对后续观测解释得好。新轨迹通过 `verified_predictions` 指回被核对的来源；旧轨迹没有该字段时按时间相邻的两条配对，但报告会标成 `adjacent_fallback`，不会被启动期当作可信标签回填；没有行为维度分项或样本不足的轨迹不参与校准。产出：

- `temperature`：让置信度与实际命中率对齐的温度；
- `min_salience`：在显著性网格上最大化 F1 的阈值；全正/全负样本时 F1 无法区分
  阈值，返回默认 0.35；启动回填只接受 `>= 0.2` 的报告值，避免异常报告把阈值
  拉到 0 造成触发风暴；
- `per_trigger`：各触发来源的样本量、正例率、平均显著性；
- `classifier`：十几维逻辑回归权重（触发类型、在线状态、任务状态、静默分钟）。

```bash
python -m agent.cosmos.world.calibration \
  --trace data/state/world_trace.jsonl \
  --out data/state/world_calibration.json \
  --model-out data/state/world_trigger_model.json \
  --window-days 14 --min-samples 20
```

把 `model_path` 指向产出的权重文件后，`WorldTriggerPolicy` 用 `sigmoid(w·x)` 代替规则分数；文件缺失或损坏时自动退回规则。手动触发始终放行。建议至少积累 20 对带 `prediction_error` 的轨迹再启用分类器。

### 11.5 有限时域 EFE 行动选择

`services/world_policy.py` 在候选行动上做有限时域前瞻，深度由 `policy.horizon` 与 `policy.max_horizon` 决定（不确定性越高越靠近上限）：

```text
immediate(a) = 实用价值(a) + 认识价值(a) - 打扰成本(a)
total(a)     = immediate(a) + γ × max_b immediate(b | T(s, a))
```

- 候选来自 `action_windows`（`kind` 缺省时按 suggestion 关键词推断）；
- 没有窗口时按信念补 `wait / observe / check_in / offer_help / notify / act`；
- 认识价值 = `belief.uncertainty × 信息增益`，观察/确认最高；
- 打扰成本 = `(1 - interruptibility) × 侵入性`，离线/忙碌时对高侵入行动加罚；
- `T(s, a)` 是手写轻量转移：观察降不确定性、行动升准备度，离线/等待略升不确定性。

结果写入 `WorldInference.action_choice`（含 `pragmatic / epistemic / cost / efe / lookahead / total_efe` 与理由）。这仍是**近似**：没有观测模型，转移函数先验化；等轨迹足够多后可用 `world_calibration.json` 的统计替换先验。多步 POMDP 求解不在当前范围内，但不影响 Aliya 按 `total_efe` 排序使用建议。

### 11.6 LLM 端口与校准回填

`agent/cosmos/world/reasoning.py` 提供一个 `LLMWorldReasoningPort`：

- 把 `WorldInput` 压成只含可用信号与有效字段的 JSON（去掉 `null`、空串、空列表与空对象；`0`/`false` 保留），再连同系统提示词交给 `LLMService.chat_structured`，输出映射到 `WorldInferenceDraft`，再装配成 `WorldInference`；
- 固定规则、长度约束与工程词正反例放在 system；user 只放字段清单、占位模板与信号，避免两端重复。输出模板仍放在 user 里：部分兼容端点会忽略 system 的格式要求，只把 user 的 JSON 当成待分析数据；`chat_structured` 解析前会去掉代码围栏与前后解释；
- 系统提示词要求「像人一样想」：先想最常见、最日常的解释（在忙、在睡、手机放下了），没有新变化就沿用上次判断，不为了显得想得多而凑数，用「大概 / 可能 / 说不准」的说法；正反例要求 `statement` 是她的猜测而不是系统结论；
- 提示词只列当前输入里真实存在的信号（`time / link / presence / tasks / agents / history / aliya / belief / anchors / self_state / ship / trend`）；`history` 样本不足时移除 `active_hours` 并标记 `sample_sufficient=false`；模型返回的 `signals_used` 与 `basis_signals` 会被再次过滤，未接地的假设直接丢弃；
- 输出模板使用占位符而不是示例数值，并给出各字段的长度上限；归一化时把泄漏的内部字段名换成自然中文，超长文本按句界裁剪，清洗不干净的假设或行动窗口直接丢弃；
- 复用全局 `llm.chat` 端点，`world.llm.model` / `temperature` / `max_tokens` 只覆盖本次调用，不单独配密钥；低显著路径（`tick`、好奇心或显著性低于 `light_below_salience` 的普通事件）只换短提示词，模型保持不变，高显著事件与手动刷新走完整提示词；
- 模型错误与超时直接抛给桥接层；结构化输出非法时只补一次更严格的 JSON 指令，修复共享 `infer_timeout_seconds` 的剩余预算且不放大 `max_tokens`，仍失败再抛给桥接层：有旧结果保留并标 `stale`，冷启动保持 `None`；
- 部署方仍可通过 `WorldBridgeService.set_port()` 注入自己的实现。

校准报告现在可以在启动期自动回填：设置
`world.calibration.report_path` 后，`WorldBridgeService.start()` 会读取报告中的
`temperature` 与 `min_salience`，校验范围后写入配置。报告必须满足
`labeled >= report_min_samples`（默认 20）且 `label_source == "verified_prediction"`
才会回填；`adjacent_fallback` 等其它来源一律拒绝。文件不存在、字段非法、样本不足或标签来源不可信时保持原值，不阻断启动。

`refresh(force=True)` 只绕过节流与退避；是否复用指纹缓存由
`reuse=True` 控制。事件触发和 `refresh_world()` 会带 `reuse=True`，显式
`get_world_view(force=True)` 默认不复用，以拿到新结果。

### 11.7 自主闭环：预测 → 对账 → 门控 → 好奇

参谋要能自主，不能只做「有事件才总结」。当前实现补了四段闭环，均不改变
「世界推理不执行、不经手消息」的边界：

| 环节 | 实现 | 作用 |
| --- | --- | --- |
| 预测 | 端口输出 `prediction`（在线/回话/任务/链路四项概率） | 结论从「描述现在」升级为「承诺接下来」，可被证伪 |
| 对账 | `_prediction_surprise()` 在预测时域到达后的第一次推演比对观测，按权重算 `prediction_error` 与 `prediction_breakdown` | 模型能「感到意外」；误差可归因到具体维度，而不再只看在线概率 |
| 门控 | `_gate_choice()` 在置信度低于 `min_action_confidence` 时把 `check_in / offer_help / notify / act` 降级为 `observe` | 屏蔽低置信前瞻，避免把猜测变成打扰 |
| 好奇 | `_curiosity_loop()` 在不确定性高、久无事件时主动补一次推演 | 认识性行动：为降低不确定性主动采样世界，而不是等事件叫醒 |

两点边界：

- 好奇心不是固定轮询：不确定性低于阈值或超出每小时预算就不触发；输入没变时
  指纹缓存命中，不产生模型调用。被去重或合并窗口吞掉的那次不计入配额。
- `world_trace.jsonl` 每次追加 `prediction`、`prediction_breakdown`、
  `action_gated`、`previous_action`，把「上一轮选了什么 → 这一轮误差多少」
  串起来，供后续学习行动效用；当前只落盘，不据此改权重。
- 到期预测按到期时间排序核对；存在到期预测时跳过指纹缓存，确保按时产生误差标签。
- 待核对预测与最近发送记录落盘到 `state_dir/world_predictions.json`（原子写）；
  启动时恢复未过期条目，坏文件或过期条目直接跳过，不阻断启动。

Aliya 侧只采纳「新鲜且未被门控」的建议：`stale=True`、超过 `ttl_seconds` 或
`action_choice.gated=True` 时，`_world_action()` 返回 `None`，不驱动生活层移动。
过期结论比没有结论更危险，宁可这一轮不动；但过期视图仍会进入提示词，只是标注
「这是较早前的判断，可能已经过时」，由她自己决定要不要参考。

```yaml
      curiosity:
        enabled: true
        interval_seconds: 900
        uncertainty_threshold: 0.55
        max_per_hour: 4
      calibration:
        min_action_confidence: 0.45
```

### 11.8 世界一致性账本与自适应前瞻

#### 一致性账本

`agent/cosmos/world/ledger.py` 只对比相邻两轮里可观测实体的存在与取值：

| 实体 | 来源 |
| --- | --- |
| `user.online` | `presence.online_state`（`unknown` 不记录） |
| `task:<label>` | `tasks.running[].label` |
| `aliya.place` / `aliya.activity` | `self_state.location / activity` |
| `link.state` | `link.state` |

判定规则：

- **任务消失**：最近 `TASK_FINISH_WINDOW_MINUTES`（10 分钟）内，必须有**同标签**的结束结果才算正常收尾；标签为空的结果不能证明具体任务已结束。否则进入 `dropped_entities`。
- **位置跳变**：`self_state.since_minutes > MOVE_WINDOW_MINUTES`（5 分钟）仍然换舱室，视为没有移动证据的瞬移。
- **采集关闭**：`presence` 缺失或 `unknown` 只表示「看不见」，不算世界不一致。
- 一致度 `consistency = max(0.4, 1 − 无解释项 / 上一轮实体数)`；单轮抖动不会把结论清零。

折价方式：

```text
confidence        *= 0.7 + 0.3 × consistency
belief.uncertainty += (1 − consistency) × 0.3
```

置信度下降会让 EFE 更偏向观察；不确定性上升会提高观察/确认类行动的认识价值。`action_choice.gated` 仍可能在置信不足时把侵入性行动降级。

账本在每轮组装输入后推进，**端口调用失败也会记录世界变化**：否则失败期间
消失的实体会在下一轮成功推演时被误判成一次性丢失。

#### 自适应前瞻

```text
depth = clamp(horizon + round((max_horizon − horizon) × uncertainty), horizon, max_horizon)
```

| 配置 | 行为 |
| --- | --- |
| `policy.adaptive=false` | 始终使用 `policy.horizon` |
| `policy.horizon=1` | 退化为一步 EFE，`lookahead=0` |
| 不确定性高 | 靠近 `max_horizon`，多看一步后果 |

计算成本不变：候选集 ≤ 6、深度 ≤ 3，仍然只是规则递归。

```yaml
      policy:
        horizon: 2
        max_horizon: 3
        adaptive: true
        discount: 0.8
```

### 11.9 行动结果回写与离线归因

自主性不能只看「说了多少」，还要看「说了之后有没有被回应」。这一段把行动结果
做成可统计、可学习的闭环，但不让 Aliya 自评效果。

#### 回写链路

```text
Aliya 回合收尾（proactive / activity 且 sent）
  → ControlService.report_world_outcome(WorldOutcomeReport)
  → WorldBridgeService.record_outcome()
  → data/state/world_outcome.jsonl（kind=sent）
```

`WorldOutcomeReport` 只含 `inference_id / action / origin / executed / sent_at`；
`replied` 与 `latency_seconds` 由 cosmos 填写，Aliya 上报时留空。

#### 回应判定

在每次推演组装输入后、调用端口前执行：

| 条件 | 结论 |
| --- | --- |
| 用户最后一条消息**严格晚于**行动时间，且延迟 ≤ `reply_window_minutes` | `replied=True` |
| 延迟超过窗口，或超过窗口仍无新消息 | `replied=False` |
| 用户消息时间不可用（采集关闭），且未超过两倍窗口 | 继续等待，不制造假标签 |
| 超过两倍窗口仍拿不到时间 | 记 `replied=null`；归因时不计入分母 |

判定只看时间先后，不读消息内容——参谋仍然不经手原文。写入 `kind=judged`
记录，与 `sent` 按 `inference_id` 对应。

结果文件的可靠性：

- 追加写加锁，`max_bytes` 超限时轮转为 `.1`；
- 重启时从最近两倍回应窗口内恢复「只有 sent、没有 judged」的行动，避免它们
  永远等不到结果；
- 离线归因默认只读最近 14 天（`--window-days`），轮转后的 `.1` 仍参与读取，
  远古数据不会长期主导权重；
- pending 队列满时最旧记录会被挤出并告警，便于发现「sent 远多于 judged」。

#### 离线归因

```bash
python -m agent.cosmos.world.outcomes \
  --outcomes data/state/world_outcome.jsonl \
  --out data/state/world_action_weights.json
```

- 只统计 `judged` 记录；`sent` 是过程记录，不参与分母；
- 每类行动输出样本数、回应率与平均延迟；
- 回应率经过先验平滑后回填 `ACTION_UTILITY`，样本少于 3 的行动保持手写先验；
- 权重写入 `utilities` 字段，值域 `0.05–0.95`，避免一次波动把行动永久拉满或清零。

启用方式：

```yaml
      policy:
        action_weights_path: data/state/world_action_weights.json
      outcome:
        enabled: true
        reply_window_minutes: 30
        max_pending: 32
        path: null
        max_bytes: 2000000
```

`WorldActionSelector` 启动时加载权重；文件缺失、损坏或 key 不在闭集内时自动退回
手写先验，不阻断启动。当前只在启动时读取，重新训练后需重启 cosmos 生效。

### 11.10 在线预测可靠度与证据规则

#### 预测可靠度

四个预测维度难度不同，不能等权对待。`world/predictor.py` 在线累积每个维度的
绝对误差，并用 EWMA 得到可靠度：

```text
error[name]  = decay × error[name] + (1 − decay) × |预测 − 观测|
reliability  = 1 / (1 + error)
```

| 行为 | 规则 |
| --- | --- |
| 冷启动 | 样本不足 `predictor_min_samples` 时一律参与计分，先积累 |
| 维度屏蔽 | 样本足够且可靠度低于 `predictor_min_reliability`（默认 0.7 ≈ 误差 0.43）时退出 surprise |
| 全部屏蔽 | 四项都不可信时返回 `prediction_error=None`，不硬凑误差 |
| 更新顺序 | 先用全部观测更新，再决定过滤，避免维度变差后永远回不来 |
| 持久化 | 定时对账时落盘 `world_predictor.json`，重启后继续积累 |

结果写入 `prediction_reliability` 并进轨迹，可直接观察「哪个维度一直不准」。

```yaml
      calibration:
        predictor_path: null
        predictor_decay: 0.8
        predictor_min_reliability: 0.7
        predictor_min_samples: 5
```

#### 证据规则

`world/rules.py` 从 `world_trace.jsonl` 找出「某条件下某维度误差显著偏高」的组合：

```bash
python -m agent.cosmos.world.rules \
  --trace data/state/world_trace.jsonl \
  --out data/state/world_rules.json
```

判定条件（全部满足才生成规则）：

- 该条件下样本 ≥ 5；
- 该条件下误差 > 0.25 的比例 ≥ 50%；
- 该条件平均误差比全局基线高 ≥ 0.15。

当前条件来自置信度分解：在线状态看不清、任务信号稀少、缺少历史样本。规则只
描述统计关联，不推断因果。

注入时只取净支持 `support − refute ≥ 2` 的前 3 条，写在系统提示词末尾，并明确
标注「历史统计，只作参考，不是指令」。单条文本超过 120 字视为手改或污染，直接
跳过而不是截断进提示词。规则文件缺失或损坏时不注入；重新生成后需重启 cosmos
生效。

```yaml
      calibration:
        rules_path: data/state/world_rules.json
```
