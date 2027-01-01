# 模块功能总览

本页按「目录 → 模块 → 职责」重新梳理项目：先给模块地图与依赖关系，再逐个层次列出模块功能，最后给出运行链路、扩展点与文档对照。每个模块的详细规范见文中链接。

## 1. 模块地图

```text
core/                   通用能力层（不依赖 agent）
  service/              Service 基类、ServiceManager、ClockService、core 装配表
  config/               .env / YAML 加载、占位符插值、pydantic 配置模型
  logger/               日志门面、上下文、sink、格式化
  llm/                  LLMService 与消息 / 工具 / 图片构造器
  agent/                工具、注册表、Skill、MCP、路径解析（零件库，不含循环）
  main.py               基础服务入口
  timeutil.py           本机时区兜底

agent/cosmos/           主 agent：通信终端 + 调度中枢 + 状态感知
  contracts/            跨边界 pydantic 契约（agent / 桌面 / 调度 / 状态 / 终端 / RPC / 船图 / 世界）
  services/             11 个常驻服务 + 2 个策略类（世界触发、EFE 行动选择）
  registry/             配置驱动的子 agent 装配与 5 个内置子 agent
  transport/            总线 / 用户通道 / 世界推理端口与进程内实现
  world/                世界推理 LLM 端口、分类器、校准、账本、归因、预测可靠度、规则
  assembly.py           装配 core 2 个 + cosmos 12 个服务并做跨服务注入
  app.py / cli.py       进程入口 / 终端对话入口
  config/               配置样例；web/ 浏览器 WebSocket 测试页

agent/aliya/            对话主体：回合、记忆、生活、自主行动
  runtime.py            回合分派、事件缓存、tick、工具运行时
  initiative.py         主动开口门控（语义条件、冷却、退避、抖动）
  ports.py / transport.py  控制面协议（测试用进程内实现 / 生产 UDS 客户端）
  turn/                 连发合并、回合上下文、工具循环、工具面、出站检查
  memory/               长期记忆存储
  life/                 活动状态机、规划、反思、船图适配、存储
  prompt/               提示词分层拼装、人设 / 章程加载
  app.py                进程入口；config/ 配置样例

data/                   配置、人设、技能、船图与运行时产物
docs/wiki/              wiki 源文件；tests/ 按模块镜像的测试
```

## 2. 依赖与分层

```text
agent.aliya ──► agent.cosmos.contracts / ControlPort ──► core.*
agent.cosmos ──► core.*
core 不 import agent；agent.aliya 不 import agent.cosmos.services.*
```

| 约束 | 说明 |
| --- | --- |
| 生产通信 | Aliya 与 cosmos 通过 UDS + NDJSON 控制面交互，`ControlServerService` 是 cosmos 侧端点 |
| 契约优先 | 跨边界数据一律 pydantic 模型（`agent.cosmos.contracts`），不接受裸 dict |
| 测试替身 | Aliya 侧 `InProcessControl` 直接委托 `ControlService`，仅测试使用 |
| 时间统一 | 业务时间取 `ClockService.now()`，不直接 `datetime.now()` |

详见[代码边界](../architecture/boundaries.md)与 [cosmos 通信拓扑](../architecture/cosmos-topology.md)。

## 3. core 通用能力层

### 3.1 core/service —— 服务容器

| 模块 | 关键对象 | 功能 |
| --- | --- | --- |
| `base.py` | `Service`、`ServiceState`、`HealthStatus`、`Unset` | 服务基类与状态机、健康检查、`label` / `running` / `log_error`、按服务覆盖启停超时 |
| `manager.py` | `ServiceManager` | 类型注册、惰性装配、按依赖分层启动、失败逆序回滚、逆序停止、单服务超时、`lifespan()` |
| `clock_service.py` | `ClockService` | 统一、可替换的时间来源与时区 |
| `registry.py` | `build_manager()` | 装配 core 的 2 个服务：`ClockService`、`LLMService` |

新增服务的约定见[新增一个服务](../development/services.md)。

### 3.2 core/config —— 配置

| 模块 | 功能 |
| --- | --- |
| `loader.py` | 读取 `.env` 与 YAML；`${VAR}` / `${VAR:默认}` / `$$` 占位符插值；`ConfigError` |
| `settings.py` | 全量 pydantic 配置模型：`app`、`log`、`service`、`clock`、`llm`、`agent`（cosmos / Aliya 全部节点）；`load_settings()` / `get_settings()`；未知键告警 |

### 3.3 core/logger —— 日志

| 模块 | 功能 |
| --- | --- |
| `setup.py` | `Log` 门面（`bind` / `prefix` / `context` 等）、`setup_logging()`、标准库日志拦截、时区 |
| `sinks.py` | 控制台与文件 sink、过滤、按会话落盘 |
| `formatters.py` | 文本 / JSON / 异常格式化（纯函数） |
| `context.py` | 请求上下文绑定（`request_id`、`request_scope`） |
| `faces.py`、`types.py` | 颜文字常量表、日志类型定义 |

### 3.4 core/llm —— 模型调用

| 模块 | 功能 |
| --- | --- |
| `service.py` | `LLMService`：`chat`、`chat_structured`、`chat_tools`；chat / vision 双端点；健康检查 |
| `client.py` | 客户端工厂 `build_client()` |
| `messages.py` | 消息、图片、工具构造器与 `ToolCall` |
| `errors.py` | 错误树（`LLMError` 及其子类） |

详见[LLM 层](../capabilities/llm.md)。

### 3.5 core/agent —— 工具零件库

| 模块 | 功能 |
| --- | --- |
| `tool.py` | `@tool` 装饰器与 `Tool` 模型：docstring → 描述、类型签名 → JSON Schema、执行与失败回填 |
| `registry.py` | `ToolRegistry`：显式注册、声明导出、按名执行 |
| `prompt.py` | `system_prompt()`：拼装系统提示各分段 |
| `skill.py` | `SkillLibrary`：扫描 `data/skills/*/SKILL.md`，只给索引，正文按需读取 |
| `mcp.py` | `MCPManager`：读 `data/mcp.json`，stdio / http 建连，把远端工具映射为本地 `Tool` |
| `workspace.py` | 路径解析：`resolve_path()` 按根解析相对路径、支持绝对路径，`read_text()` 读取文本 |
| `errors.py` | 错误树（`AgentError` 及其子类） |

详见[Agent 工具层](../capabilities/tools.md)。

### 3.6 入口与工具

| 模块 | 功能 |
| --- | --- |
| `core/main.py` | `run()`：装配 core 服务、驱动生命周期、信号处理、启动健康日志 |
| `core/timeutil.py` | `local_timezone()`：本机时区统一兜底 |

## 4. agent/cosmos 主 agent

定位见 [cosmos 定位与组件](../agents/cosmos/overview.md)。

### 4.1 服务与依赖

cosmos 注册 12 个服务（`BusService` + 11 个 `Service` 子类），连同 core 的 2 个共 14 个。依赖层由 `ServiceManager` 按 `dependencies` 计算，同层并发、层间串行；下表的层次是当前依赖关系的推导结果。

| 服务 | 依赖层 | 依赖的服务 | 职责 |
| --- | --- | --- | --- |
| `ClockService`（core） | 0 | — | 统一时间源 |
| `LLMService`（core） | 0 | — | 模型调用 |
| `AgentRegistryService` | 0 | — | 子 agent 卡片注册、查询、能力匹配 |
| `BusService` | 1 | Clock | 进程内消息 / 事件总线生命周期 |
| `ConversationService` | 1 | LLM、Clock | 对话上下文、按字素簇分段、脱敏 |
| `PresenceService` | 2 | Clock、Bus | 用户状态采集、`readable` 派生、去抖、隐私字段与推送 |
| `AgentRuntimeService` | 2 | Registry、Bus、Clock | 任务生命周期、并发槽位、超时、取消、幂等、进度 / 结果 / 异常事件 |
| `DesktopService` | 3 | Registry、Runtime、Bus、Clock | 桌面布局、分组、排序、可见性、可解读状态、快照与布局事件 |
| `DispatchService` | 3 | Registry、Runtime、Conversation、Presence、LLM、Bus、Clock | `plan` / `execute` / `dispatch` / `cancel` / `outcome`；统一调度管线、并行、降级、supersede |
| `WorldBridgeService` | 3 | Clock、Presence、Runtime、Registry、Bus、LLM | 世界推理桥：组装 `WorldInput`、调用推理端口、缓存与事件、记录结果 |
| `TerminalService` | 3 | Conversation、Presence、Runtime、Bus、Clock | 用户 ↔ Aliya 唯一出入口：`ingest` / `deliver` / `notify` / `send_proactive`、链路状态、历史、死信、主动消息节流 |
| `ControlService` | 4 | Terminal、Desktop、Dispatch、Presence、World、Runtime、Bus、Clock | 控制面门面：握手、桌面、调度、状态、世界、投递、历史 |
| `WebSocketChannelService` | 4 | Terminal | 浏览器用户通道：WebSocket JSON 收发、握手、输入状态上报、按会话推送 |
| `ControlServerService` | 5 | Control、Clock | UDS + NDJSON 服务端：多客户端会话、RPC 分发、入站与事件推送 |

`services/` 中的 `world_trigger.py`（`WorldTriggerPolicy`：触发打分、去重、窗口）与 `world_policy.py`（`WorldActionSelector`：有限时域 EFE 行动选择、动作效用）是 `WorldBridgeService` 使用的策略类，不是常驻服务。

注册顺序（同层内的启动先后）见 `assembly.py`：`BusService`、`AgentRegistryService`、`AgentRuntimeService`、`DesktopService`、`PresenceService`、`ConversationService`、`DispatchService`、`WorldBridgeService`、`TerminalService`、`ControlService`、`ControlServerService`、`WebSocketChannelService`。

### 4.2 contracts —— 跨边界契约

| 模块 | 主要模型 / 职责 |
| --- | --- |
| `agent.py` | `AgentCard`、`AgentRequest`、`AgentResult`、`AgentContext`、`AgentErrorInfo`、`AgentMetrics`、`Artifact`、`ExecutionPolicy`、`AgentPermissions`、`AgentMatch` |
| `runtime.py` | `AgentRuntimeState`、`AgentProgress`、`AgentAbnormal`、`DispatchFinished`、`RuntimeStats` |
| `desktop.py` | `DesktopEntry`、`DesktopGroup`、`DesktopSnapshot`、`DesktopLayoutPatch`、`AgentDetail`、`AgentTaskView`、`ReadableState` |
| `dispatch.py` | `DispatchIntent`、`PlannedTask`、`DispatchPlan`、`TaskHandle`、`RejectedTask`、`DispatchHandle`、`DispatchOutcome` |
| `presence.py` | `PresenceSnapshot`、`ReadablePresence`、`PresenceInput`、`PresenceChanged` 与五类状态字段模型（在线、活动、输入、任务、环境） |
| `terminal.py` | `TerminalMessage`、`ConversationTurn`、`ConversationContext`、`InboundEnvelope`、`ProactiveReceipt`、`RedactionResult`、`CosmosEvent`、`TaskBrief`、`PinnedFact` |
| `control.py` | `CosmosCapabilities`（能力协商结果） |
| `rpc.py` | UDS + NDJSON 的 RPC 信封：`Hello` / `HelloOk` / `Subscribe` / `Inbound` / `Event` / `AckInbound` / `Ping` / `Pong`、`parse_rpc_line()` |
| `ship.py` | 船图契约：`ShipPlace` / `ShipEdge` / `ShipGraph` / `ShipVoyage`、`load_ship()`；最短路径、可达舱室、最近强信号舱室与功能支持查询 |
| `world.py` | 世界推理契约：`WorldInput`、`WorldInference`、`Hypothesis`、`ActionWindow`、`WorldOutcomeReport`、`AliyaContext` 等 |

### 4.3 registry —— 子 agent 与内置工具

| 模块 | 职责 |
| --- | --- |
| `bootstrap.py` | 从配置装配子 agent 卡片与 handler（`load_agents`、`to_card`） |
| `echo.py` | 回声：原样返回文本 |
| `edit.py` | 编辑台：新建、追加、精确替换文本文件 |
| `search.py` | 检索台：按文件名或内容查找，只读 |
| `run.py` | 运行台：执行 shell 命令，捕获输出并限时 |
| `web.py` | 联网台：调用 DeepSeek 联网搜索与链接阅读能力 |

### 4.4 transport —— 传输层

| 模块 | 职责 |
| --- | --- |
| `ports.py` | `MessageBusPort`、`EventBusPort`、`UserChannelPort`、`WorldReasoningPort` 协议 |
| `memory.py` | 进程内 `MemoryMessageBus` / `MemoryEventBus` |
| `channel.py` | `MemoryUserChannel`：默认内存用户通道 |
| `bus_service.py` | `BusService`：总线生命周期宿主 |

### 4.5 world —— 世界推理实现与离线工具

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

### 4.6 装配与入口

| 模块 | 职责 |
| --- | --- |
| `assembly.py` | `build_cosmos_manager()`：装配 core 2 个 + cosmos 12 个服务并做跨服务注入（链路状态、队列深度、历史模式等） |
| `app.py` | cosmos 进程入口，等待 Aliya 连接 |
| `cli.py` | 终端通道入口：`ConsoleUserChannel` 把 stdin 接成用户通道 |
| `errors.py` | `CosmosError` 错误树 |
| `config/agent-settings.example.yaml` | cosmos 配置样例（并入 `data/config/cosmos.yaml` 的 `agent:` 节点） |
| `web/ws-test.html` | 浏览器 WebSocket 测试页 |

## 5. agent/aliya 对话主体

定位与人设见 [Aliya Agent](../agents/aliya.md)。

| 模块 | 职责 |
| --- | --- |
| `runtime.py` | `AliyaRuntime`：装配端口、记忆、生活层与主动性；用户 / 事件 / 主动 / 活动回合分派、消息合并、tick 与工具运行时 |
| `initiative.py` | 自主行动门控：`PreferenceGate` 语义条件匹配、`Initiative` 状态与冷却 / 退避 / 抖动 |
| `ports.py` | `ControlPort` 协议与 `InProcessControl`（测试用） |
| `transport.py` | `RemoteControl`：UDS + NDJSON 控制面客户端 |
| `app.py` | Aliya 进程入口 |
| `config/agent-settings.example.yaml` | Aliya 配置样例 |

### 5.1 turn —— 回合

| 模块 | 职责 |
| --- | --- |
| `burst.py` | `Burst`：用户连发消息的合并窗口（纯数据与时间判断） |
| `context.py` | `TurnContext`：一个回合的输入上下文；时间 / 间隔 / 状态格式化 |
| `runner.py` | `TurnRunner`：LLM → tool_calls → 回填 → 再问的工具循环 |
| `tools.py` | `build_tools()`：普通/主动 18 / 活动 8 个工具（`life.workspace_writes=false` 时活动 6 个）；`RuntimePort`；`control_ship` 飞船控制；`calculate` 的 AST 白名单求值 |
| `postcheck.py` | 出站检查：命中规则先重写，仍不通过则遮蔽后发送 |

### 5.2 memory —— 长期记忆

| 模块 | 职责 |
| --- | --- |
| `store.py` | `MemoryStore`：JSONL 回合、锚点、未收尾话题、未说出口的话、事实、摘要、游标、意图（followup）的读写与原子落盘 |

### 5.3 life —— 生活层

| 模块 | 职责 |
| --- | --- |
| `models.py` | 生活层数据契约：`Activity`、`Move`、`PendingActivity`、`ActivityState` |
| `loop.py` | `LifeLoop`：零 LLM 状态机（到点结束、按路线经过/到达、作息锚点、取下一个活动） |
| `planner.py` | `LifePlanner`：低频规划，一次产出 1–3 个活动（按舱室功能与步行距离校验），失败走舱室感知的兜底池 |
| `routine.py` | `due_routine()`：睡眠、三餐、洗漱、锻炼的作息锚点，优先于 LLM 规划 |
| `reflection.py` | `maybe_reflect()`：日终反思，把当天活动沉淀为可进记忆的短句 |
| `ship.py` | `ShipAdapter`：Aliya 侧船图只读查询（路线、步行时间、可达舱室、功能支持、所在舱室通信）与可变的当前航次 |
| `voyage.py` | `apply_ship_action()` / `VoyageStore`：Aliya 控制飞船的动作校验、航次持久化与一句话描述 |
| `store.py` | `ActivityStore`：小 JSON 原子替换、流水追加、分别加锁 |

### 5.4 prompt —— 提示词

| 模块 | 职责 |
| --- | --- |
| `builder.py` | `PromptBuilder`：系统层只放准则、人格与技能索引，动态上下文拼成独立消息 |
| `loader.py` | `load_charter()` / `load_persona()`：章程只取可见区，人格整份读取 |

## 6. 关键运行链路

| 链路 | 经过的模块 |
| --- | --- |
| 用户消息 → Aliya | 用户通道 → `TerminalService.ingest()`（刷新活跃度、记录消息、更新状态）→ `ConversationService` 组装信封 → 总线 → Aliya `inbound()` → `Burst` 合并 → `TurnRunner` |
| Aliya 回复 → 用户 | `send_message` 工具 → `AliyaRuntime.send()` → `ControlService.deliver()` → `TerminalService.deliver()` → `ConversationService` 格式化 / 脱敏 → 用户通道 |
| 调度子 agent | `dispatch_task` → `AliyaRuntime.dispatch()` → `ControlService` → `DispatchService.plan()` → `AgentRuntimeService.submit()` → 子 agent handler → 进度 / 结果事件 → `TerminalService` / Aliya 事件流 |
| 世界推理 | `PresenceService` / `AgentRuntimeService` / `TerminalService` 信号 → `WorldBridgeService` 组装 `WorldInput` → `WorldReasoningPort`（`LLMWorldReasoningPort`）→ `WorldInference` 缓存与事件 → Aliya 按需消费 |
| 主动与生活 | Aliya ticker（取 `initiative.tick_seconds` 与 `life.tick_seconds` 较小值）→ `LifeLoop` 推进活动 → `Initiative` 判断是否开口 → 主动回合（受 cosmos `terminal.proactive` 节流） |
| 事件处理 | `ControlServerService` 推送事件 → `RemoteControl` 订阅 → `AliyaRuntime._consume_events()` 缓存 / 开汇报回合 / 取消待发主动消息 |

## 7. 扩展点速查

| 要做的事 | 改动位置 | 文档 |
| --- | --- | --- |
| 新增 core 服务 | `core/service/` 定义，`core/service/registry.py` 注册 | [新增一个服务](../development/services.md) |
| 新增 cosmos 服务 | `agent/cosmos/services/` 定义，`assembly.py` 注册并注入跨服务依赖 | [cosmos 扩展性](../agents/cosmos/extension.md) |
| 新增子 agent | `agent/cosmos/registry/` 写 handler，配置 `agent.cosmos.agents` | [注册机制](../agents/cosmos/registry.md) |
| 新增 LLM 工具 | `core/agent/tool.py` 的 `@tool`，在 `agent/aliya/turn/tools.py` 注册 | [工具开发](../development/tools.md) |
| 新增 Skill | `data/skills/<name>/SKILL.md` | [提示与 Skill](../development/prompt-skill.md) |
| 接入 MCP | `data/mcp.json` | [MCP 接入](../development/mcp.md) |
| 调整世界推理 | `agent/cosmos/world/` 与 `services/world*.py` | [世界推理接入](../agents/cosmos/world-reasoning.md) |
| 新增配置项 | `core/config/settings.py` 对应节点与 `data/config/cosmos.yaml` | [配置](../config.md) |

## 8. 数据目录

| 路径 | 内容 |
| --- | --- |
| `data/config/cosmos.yaml` | 配置唯一来源 |
| `data/prompt/Aliya.md`、`Aliya.charter.md` | 人设与人格章程 |
| `data/skills/<name>/SKILL.md` | 技能目录 |
| `data/world/ship.json` | 船图与航次（双层甲板舱室、噪声/危险、功能支持、相邻、步行秒数、信号等级、`voyage` 航次状态） |
| `data/mcp.json` | MCP server 清单 |
| `data/state/` | cosmos 本地运行时状态（终端统计、世界预测、推演轨迹等） |
| `data/Aliya/` | Aliya 的记忆与生活状态 |
| `Aliya/workspace/` | Aliya 的资料区，文件与命令工具的默认工作区 |
| `data/memory/`、`data/models/` | 外部记忆与模型文件预留目录 |

完整清单与入库约定见[数据目录](data-dirs.md)。

## 9. 测试与文档

| 目录 / 文件 | 内容 |
| --- | --- |
| `tests/agent/` | `core.agent` 的工具、注册表、Skill、MCP、工作区 |
| `tests/config/`、`tests/logger/`、`tests/service/`、`tests/test_main.py` | core 基础设施 |
| `tests/llm/` | core LLM 能力层 |
| `tests/cosmos/` | cosmos 契约、服务、传输、世界推理与流程 |
| `tests/aliya/` | Aliya 回合、记忆、生活层、主动性、提示词、端口 |
| `docs/wiki/` + `mkdocs.yml` | 文档站点源文件与配置 |
| `site/` | 文档构建产物 |
| `logs/` | 运行日志 |
| `pyproject.toml`、`uv.lock` | 依赖与工具配置 |

| 模块 | 详细文档 |
| --- | --- |
| core 服务 / 日志 / 配置 | [服务开发](../development/services.md)、[日志](../operations/logging.md)、[配置](../config.md) |
| core LLM / 工具层 | [LLM 层](../capabilities/llm.md)、[Agent 工具层](../capabilities/tools.md) |
| cosmos 契约 / 服务 / 流程 | [架构总览](../architecture/overview.md)、[通信拓扑](../architecture/cosmos-topology.md)、[流程示例](../agents/cosmos/flows.md) |
| Aliya 回合 / 人设 / 生活 | [Aliya Agent](../agents/aliya.md) |
| 数据与隐私 | [数据目录](data-dirs.md)、[隐私边界](../operations/privacy.md) |
