# 模块功能总览

本页按代码层次列出各模块的职责，作为查阅入口；每个模块的详细规范见对应章节，链接在文中给出。

## 1. 层次与依赖

| 层次 | 目录 | 一句话职责 |
| --- | --- | --- |
| 通用能力层 | `core/` | 服务容器、配置、日志、LLM、向量、判断、Agent 工具零件库；不依赖 `agent` |
| 主 agent | `agent/cosmos/` | 契约模型、常驻服务、子 agent 注册、传输、世界推理、进程入口 |
| 对话主体 | `agent/aliya/` | 回合循环、记忆、生活状态机、自主行动、提示词、控制面客户端 |
| 数据 | `data/` | 配置、人设、技能、船图与运行时状态 |
| 测试与文档 | `tests/`、`docs/wiki/` | 按模块镜像的测试、wiki 站点源文件 |

依赖方向单向：`agent.aliya → agent.cosmos.contracts → core`，`agent.cosmos → core`；`core` 不认识 `agent`。详见[代码边界](../architecture/boundaries.md)。

## 2. core 通用能力层

### 2.1 core/service —— 服务容器

| 模块 | 职责 |
| --- | --- |
| `base.py` | `Service` 基类：状态机（`ServiceState`）、`HealthStatus`、`label` / `running` / `log_error`，可覆盖启停超时（`Unset`） |
| `manager.py` | `ServiceManager`：类型注册、惰性装配、按依赖分层启动、逆序回滚与停止、单服务超时、健康检查、`lifespan()` |
| `clock_service.py` | `ClockService`：统一、可替换的时间来源与时区 |
| `registry.py` | `build_manager()`：装配 core 的 4 个服务（Clock / Embedding / LLM / Decision） |

### 2.2 core/config —— 配置

| 模块 | 职责 |
| --- | --- |
| `loader.py` | 读取 `.env` 与 YAML、`${VAR}` / `${VAR:默认}` / `$$` 占位符插值、`ConfigError` |
| `settings.py` | pydantic 配置模型全量定义（应用、日志、服务、时钟、LLM、向量、判断、cosmos / Aliya 全部节点）、`load_settings()` / `get_settings()`、未知键告警 |

### 2.3 core/logger —— 日志

| 模块 | 职责 |
| --- | --- |
| `setup.py` | `Log` 门面（`bind` / `prefix` / `context` 等）、`setup_logging()`、标准库日志拦截、时区 |
| `sinks.py` | 控制台与文件 sink、过滤、按会话落盘 |
| `formatters.py` | 文本 / JSON / 异常格式化（纯函数） |
| `context.py` | 请求上下文绑定（`request_id`、`request_scope`） |
| `faces.py` | 颜文字常量表 |
| `types.py` | 日志类型定义 |

### 2.4 core/llm —— 模型调用

| 模块 | 职责 |
| --- | --- |
| `service.py` | `LLMService`：`chat`、`chat_structured`、`chat_tools`；chat / vision 两个端点；健康检查 |
| `client.py` | 客户端工厂 `build_client()` |
| `messages.py` | 消息、图片、工具构造器与 `ToolCall` |
| `errors.py` | 错误树（`LLMError` 及其子类） |

详见[LLM 层](../capabilities/llm.md)。

### 2.5 core/embedding —— 向量

| 模块 | 职责 |
| --- | --- |
| `service.py` | `EmbeddingService`：`embed`、`embed_many`、维度截断、批量切片 |
| `encoder.py` | `RemoteEncoder`、`EncodedVector` / `EncodeResult`、`build_encoder()` |
| `errors.py` | 错误树（`EmbeddingError` 及其子类） |

详见[向量层](../capabilities/embedding.md)。

### 2.6 core/decision —— 判断

| 模块 | 职责 |
| --- | --- |
| `service.py` | `DecisionService`：`predict` / `predict_many` / `choose` / `rate` / `ask`；laya / jev 两端点；按状态码退避重试 |
| `questions.py` | `choice` / `score` / `noul` 三原语构造器 |
| `client.py` | 客户端工厂 `build_client()` |
| `errors.py` | 错误树（`DecisionError` 及其子类） |

详见[判断层](../capabilities/decision.md)。

### 2.7 core/agent —— 工具零件库

| 模块 | 职责 |
| --- | --- |
| `tool.py` | `@tool` 装饰器与 `Tool` 模型：docstring → 描述、类型签名 → JSON Schema、执行与失败回填 |
| `registry.py` | `ToolRegistry`：显式注册、声明导出、按名执行 |
| `prompt.py` | `system_prompt()`：拼装系统提示各分段 |
| `skill.py` | `SkillLibrary`：扫描 `data/skills/*/SKILL.md`，只给索引、正文按需读取 |
| `mcp.py` | `MCPManager`：读 `data/mcp.json`，stdio / http 建连，把远端工具映射为本地 `Tool` |
| `workspace.py` | 工作区沙箱：`resolve_in_workspace()` 限制路径、拒绝敏感路径、读写文本 |
| `errors.py` | 错误树（`AgentError` 及其子类） |

详见[Agent 工具层](../capabilities/tools.md)。

### 2.8 入口与工具

| 模块 | 职责 |
| --- | --- |
| `core/main.py` | `run()`：装配 core 服务、驱动生命周期、信号处理、启动健康日志 |
| `core/timeutil.py` | `local_timezone()`：本机时区统一兜底 |

## 3. agent/cosmos 主 agent

定位见 [cosmos 定位与组件](../agents/cosmos/overview.md)。

### 3.1 contracts —— 跨边界契约（pydantic）

| 模块 | 主要模型 / 职责 |
| --- | --- |
| `agent.py` | `AgentCard`、`AgentRequest`、`AgentResult`、`AgentContext`、`AgentErrorInfo`、`AgentMetrics`、`Artifact`、`ExecutionPolicy`、`AgentPermissions`、`AgentMatch` |
| `runtime.py` | `AgentRuntimeState`、`AgentProgress`、`AgentAbnormal`、`DispatchFinished`、`RuntimeStats` |
| `desktop.py` | `DesktopEntry`、`DesktopGroup`、`DesktopSnapshot`、`DesktopLayoutPatch`、`AgentDetail`、`AgentTaskView`、`ReadableState` |
| `dispatch.py` | `DispatchIntent`、`PlannedTask`、`DispatchPlan`、`TaskHandle`、`RejectedTask`、`DispatchHandle`、`DispatchOutcome` |
| `presence.py` | `PresenceSnapshot`、`ReadablePresence`、`PresenceInput`、`PresenceChanged` 及各类状态字段模型 |
| `terminal.py` | `TerminalMessage`、`ConversationTurn`、`ConversationContext`、`InboundEnvelope`、`ProactiveReceipt`、`RedactionResult`、`CosmosEvent`、`TaskBrief`、`PinnedFact` |
| `control.py` | `CosmosCapabilities`（能力协商结果） |
| `rpc.py` | UDS + NDJSON 的 RPC 信封：`Hello` / `HelloOk` / `Subscribe` / `Inbound` / `Event` / `AckInbound` / `Ping` / `Pong`、`parse_rpc_line()` |
| `ship.py` | 船图契约：`ShipPlace` / `ShipEdge` / `ShipGraph`、`load_ship()` |
| `world.py` | 世界推理契约：`WorldInput`、`WorldInference`、`Hypothesis`、`ActionWindow`、`WorldOutcomeReport`、`AliyaContext` 等 |

### 3.2 services —— 常驻服务

| 模块 | 职责 |
| --- | --- |
| `registry.py` | `AgentRegistryService`：子 agent 卡片注册、查询、能力匹配 |
| `runtime.py` | `AgentRuntimeService`：任务生命周期、并发槽位、超时、取消、幂等、进度 / 结果 / 异常事件 |
| `desktop.py` | `DesktopService`：桌面布局、分组、排序、可见性、可解读状态、快照与布局事件 |
| `presence.py` | `PresenceService`：用户状态采集、`readable` 派生、去抖、隐私字段与推送 |
| `conversation.py` | `ConversationService`：对话上下文、分段（按字素簇）、脱敏 |
| `dispatch.py` | `DispatchService`：`plan` / `execute` / `dispatch` / `cancel` / `outcome`，统一调度管线、并行、降级、supersede |
| `world.py` | `WorldBridgeService`：世界推理桥，组装 `WorldInput`、调用推理端口、缓存与事件、记录结果 |
| `world_trigger.py` | `WorldTriggerPolicy`：推理触发打分、去重、窗口 |
| `world_policy.py` | `WorldActionSelector`：有限时域 EFE 行动选择、动作效用 |
| `terminal.py` | `TerminalService`：用户 ↔ Aliya 唯一出入口，`ingest` / `deliver` / `notify` / `send_proactive`、链路状态、历史、死信、主动消息节流 |
| `ws_channel.py` | `WebSocketChannelService`：浏览器用户通道，WebSocket JSON 收发、握手、输入状态上报、按会话推送 |
| `control.py` | `ControlService`：控制面门面（握手、桌面、调度、状态、世界、投递、历史） |
| `control_server.py` | `ControlServerService`：UDS + NDJSON 服务端，多客户端会话、RPC 分发、入站与事件推送 |

cosmos 注册的 12 个服务：`BusService` + 上表 11 个 `Service` 子类。组件依赖链与职责详见[架构总览](../architecture/overview.md)。

### 3.3 registry —— 子 agent 与内置工具

| 模块 | 职责 |
| --- | --- |
| `bootstrap.py` | 从配置装配子 agent 卡片与 handler（`load_agents`、`to_card`） |
| `echo.py` | 回声：原样返回文本 |
| `edit.py` | 编辑台：在工作区内新建、追加、精确替换文本文件 |
| `search.py` | 检索台：在工作区内按文件名或内容查找，只读 |
| `run.py` | 运行台：在工作区内执行白名单命令，捕获输出并限时 |
| `web.py` | 联网台：调用 DeepSeek 联网搜索与链接阅读能力 |

### 3.4 transport —— 传输层

| 模块 | 职责 |
| --- | --- |
| `ports.py` | `MessageBusPort`、`EventBusPort`、`UserChannelPort`、`WorldReasoningPort` 协议 |
| `memory.py` | 进程内 `MemoryMessageBus` / `MemoryEventBus` |
| `channel.py` | `MemoryUserChannel`：默认内存用户通道 |
| `bus_service.py` | `BusService`：总线生命周期宿主 |

### 3.5 world —— 世界推理实现与离线工具

| 模块 | 职责 |
| --- | --- |
| `reasoning.py` | `LLMWorldReasoningPort`：基于 LLM 的世界推理端口（假设、行动窗口、预测等） |
| `classifier.py` | `TriggerClassifier`：轻量触发分类器 |
| `calibration.py` | 离线校准：触发阈值、温度与分类器，产出报告 |
| `ledger.py` | `WorldStateLedger`：跨轮世界状态一致性账本 |
| `outcomes.py` | 行动结果归因、行动效用计算与权重写回 |
| `predictor.py` | `PredictionReliability`：按维度维护 EWMA 预测误差与可靠度 |
| `rules.py` | 从推演轨迹提炼证据规则 |
| `trace.py` | `TraceRecord`：读取 `world_trace.jsonl` |

### 3.6 装配与入口

| 模块 | 职责 |
| --- | --- |
| `assembly.py` | `build_cosmos_manager()`：装配 core 4 个 + cosmos 12 个服务并做跨服务注入 |
| `app.py` | cosmos 进程入口，等待 Aliya 连接 |
| `cli.py` | 终端通道入口：`ConsoleUserChannel` 把 stdin 接成用户通道 |
| `errors.py` | `CosmosError` 错误树 |
| `config/agent-settings.example.yaml` | cosmos 配置样例（并入 `data/config/cosmos.yaml` 的 `agent:` 节点） |
| `web/ws-test.html` | 浏览器 WebSocket 测试页 |

## 4. agent/aliya 对话主体

定位与人设见 [Aliya Agent](../agents/aliya.md)。

| 模块 | 职责 |
| --- | --- |
| `runtime.py` | `AliyaRuntime`：装配端口、记忆、生活层与主动性；用户 / 事件 / 主动 / 活动回合分派、消息合并、tick 与工具面 |
| `initiative.py` | 自主行动门控：`PreferenceGate` 语义条件匹配、`Initiative` 状态与冷却 / 退避 / 抖动 |
| `ports.py` | `ControlPort` 协议与 `InProcessControl`（测试用） |
| `transport.py` | `RemoteControl`：UDS + NDJSON 控制面客户端 |
| `app.py` | Aliya 进程入口 |
| `config/agent-settings.example.yaml` | Aliya 配置样例 |

### 4.1 turn —— 回合

| 模块 | 职责 |
| --- | --- |
| `burst.py` | `Burst`：用户连发消息的合并窗口（纯数据与时间判断） |
| `context.py` | `TurnContext`：一个回合的输入上下文；时间 / 间隔 / 状态格式化 |
| `runner.py` | `TurnRunner`：LLM → tool_calls → 回填 → 再问的工具循环 |
| `tools.py` | `build_tools()`：普通 16 / 主动 12 / 活动 7 个工具；`RuntimePort`；`calculate` 的 AST 白名单求值 |
| `postcheck.py` | 出站检查：命中规则先重写，仍不通过则遮蔽后发送 |

### 4.2 memory —— 长期记忆

| 模块 | 职责 |
| --- | --- |
| `store.py` | `MemoryStore`：JSONL 回合、锚点、未收尾话题、未说出口的话、事实、摘要、游标、意图（followup）的读写与原子落盘 |

### 4.3 life —— 生活层

| 模块 | 职责 |
| --- | --- |
| `models.py` | 生活层数据契约：`Activity`、`Move`、`PendingActivity`、`ActivityState` |
| `loop.py` | `LifeLoop`：零 LLM 状态机（到点结束、移动到达、取下一个活动） |
| `planner.py` | `LifePlanner`：低频规划，一次产出 1–3 个活动，失败走兜底池 |
| `reflection.py` | `maybe_reflect()`：日终反思，把当天活动沉淀为可进记忆的短句 |
| `ship.py` | `ShipAdapter`：Aliya 侧船图只读查询 |
| `store.py` | `ActivityStore`：小 JSON 原子替换、流水追加、分别加锁 |

### 4.4 prompt —— 提示词

| 模块 | 职责 |
| --- | --- |
| `builder.py` | `PromptBuilder`：系统层只放准则、人格与技能索引，动态上下文拼成独立消息 |
| `loader.py` | `load_charter()` / `load_persona()`：章程只取可见区，人格整份读取 |

## 5. 数据目录

| 路径 | 内容 |
| --- | --- |
| `data/config/cosmos.yaml` | 配置唯一来源 |
| `data/prompt/Aliya.md`、`Aliya.charter.md` | 人设与人格章程 |
| `data/skills/<name>/SKILL.md` | 技能目录 |
| `data/world/ship.json` | 船图（舱室、相邻、步行秒数、信号等级） |
| `data/mcp.json` | MCP server 清单 |
| `data/state/` | cosmos 本地运行时状态（终端统计、世界预测、推演轨迹等） |
| `data/Aliya/` | Aliya 的记忆、生活状态与工具区（`workspace/`） |
| `data/memory/`、`data/models/` | 外部记忆与模型文件预留目录 |

完整清单与入库约定见[数据目录](data-dirs.md)。

## 6. 测试与文档

| 目录 / 文件 | 内容 |
| --- | --- |
| `tests/agent/` | `core.agent` 的工具、注册表、Skill、MCP、工作区 |
| `tests/config/`、`tests/logger/`、`tests/service/`、`tests/test_main.py` | core 基础设施 |
| `tests/llm/`、`tests/embedding/`、`tests/decision/` | core 能力层 |
| `tests/cosmos/` | cosmos 契约、服务、传输、世界推理与流程 |
| `tests/aliya/` | Aliya 回合、记忆、生活层、主动性、提示词、端口 |
| `docs/wiki/` + `mkdocs.yml` | 文档站点源文件与配置 |
| `site/` | 文档构建产物 |
| `logs/` | 运行日志 |
| `pyproject.toml`、`uv.lock` | 依赖与工具配置 |
