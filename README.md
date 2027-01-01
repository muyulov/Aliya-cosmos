# Aliya-cosmos

> 把《彼方的她-Aliya》里跨越千年的对话，续成一场不会随通关结束的日常。

Aliya-cosmos 是一个以独立游戏[《彼方的她-Aliya》](https://store.steampowered.com/app/2704110/)为世界观背景的 **非官方 AI Vibe Coding 对话项目**。它不重演游戏剧本，而是把 Aliya 放进一个常驻运行的 Agent 系统：她有自己的生活与记忆，会主动开口，也能通过工具和子 agent 处理眼前的事。

技术栈：Python 3.12+、uv、pydantic、PyYAML、loguru、openai、httpx2、ruff、pytest。

## 关于《彼方的她-Aliya》

| 项目 | 信息 |
| --- | --- |
| 发行日期 | 2024 年 4 月 25 日 |
| 开发 / 发行 | TDGame Studio（瞳电游工作室）/ Anotherindie |
| 平台 / 类型 | Windows；独立、角色扮演 |
| 语言 | 简体中文、英语 |
| 商店页 | <https://store.steampowered.com/app/2704110/> |

游戏讲述玩家意外连接上千年以后一名在太空遇险的少女，一同解决危机并发现真相的故事。它通过现实时间同步机制模拟真实对话，营造一场沉浸的跨时空对话；在 Steam 上获得「好评如潮」的用户评价。

本仓库**不包含游戏本体**，也不包含游戏的美术与音频素材。

## 这个项目做了什么

- **Aliya 是对话主体**：她有独立进程、记忆、生活节奏与主动开口的判断，不是等待指令的问答机器人。
- **cosmos 是主 agent**：负责用户终端、子 agent 调度、状态感知与世界推理，不代替 Aliya 说话。
- **保留信息差**：Aliya 只知道自己与一个来自千年前的神秘信号建立了联系，不知道时间同步装置的存在。
- **双向感知**：游戏里是玩家单向感知 Aliya；这里 Aliya 也能通过通信中自然可见的线索感知用户，并有权要求关闭任一字段（如心率监测）。
- **可扩展**：工具、Skill、MCP、子 agent 与模型端点都通过配置接入。

```mermaid
flowchart LR
    U(["用户"]) -->|"消息"| C["cosmos<br/>终端 · 调度 · 感知"]
    C -->|"信封 / 事件"| A["Aliya<br/>对话主体 · 决策"]
    A -->|"回复 / 通知"| C
    C -->|"任务"| S["子 agent"]
    S -->|"进度 / 结果"| C
```

一句话：**Aliya 决策，cosmos 执行与呈现，子 agent 干活，用户通过 cosmos 说话。**

## 快速开始

```bash
# 安装依赖
uv sync

# 启动基础服务（Ctrl-C 优雅关闭）
uv run python -m core.main

# 启动主 agent（core 2 个服务 + cosmos 12 个服务）
ALIYA_CONTROL_TOKEN=dev uv run python -m agent.cosmos.app

# 另开终端，启动 Aliya（先 cosmos 后 Aliya）
ALIYA_CONTROL_TOKEN=dev uv run python -m agent.aliya.app

# 或者用终端通道直接对话（CLI 即 cosmos）
ALIYA_CONTROL_TOKEN=dev uv run python -m agent.cosmos.cli
```

启动 `agent.cosmos.app` 后，浏览器打开 <http://127.0.0.1:8780/> 即可使用自带的 WebSocket 测试页。

无需任何配置即可启动，所有配置项都有默认值。要自定义时改 `data/config/cosmos.yaml`；密钥类配置写在 `.env`（参考 `.env.example`）。

## 文档

完整文档已整理为 wiki 站点，源文件在 `docs/wiki/`：

| 我想…… | 入口 |
| --- | --- |
| 把项目跑起来 | [快速开始](docs/wiki/getting-started.md) |
| 看懂进程与组件怎么连 | [架构总览](docs/wiki/architecture/overview.md) |
| 快速了解各模块职责 | [模块功能总览](docs/wiki/reference/modules.md) |
| 改配置、接自己的模型端点 | [配置](docs/wiki/config.md) |
| 写一个工具给 agent 用 | [工具开发](docs/wiki/development/tools.md) |
| 了解 cosmos 的注册、调度、终端 | [cosmos 定位与组件](docs/wiki/agents/cosmos/overview.md) |
| 了解 Aliya 的人格与主循环 | [Aliya Agent](docs/wiki/agents/aliya.md) |
| 排查问题、看日志 | [日志](docs/wiki/operations/logging.md) |
| 全部章节 | [wiki 首页](docs/wiki/index.md) |

本地预览与构建：

```bash
uv run mkdocs serve            # 热重载预览
uv run mkdocs build --strict   # 校验链接与导航
```

## 目录结构

```text
core/           通用能力层：service / logger / config / llm / agent
agent/cosmos/   主 agent：契约、常驻服务、总线、装配、进程入口、终端通道
agent/aliya/    Aliya：独立进程、UDS 控制面客户端、回合循环、记忆与自主行动
data/           配置、人设与运行数据（config / prompt 可提交，Aliya / state / memory 为运行时产物）
docs/wiki/      文档站点源文件
tests/          测试
mkdocs.yml      文档站点配置
```

依赖方向单向：`agent.aliya → agent.cosmos.contracts → core`，`core` 不认识 `agent`。详见[代码边界](docs/wiki/architecture/boundaries.md)。

## 常用命令

| 目的 | 命令 |
| --- | --- |
| 跑测试 | `uv run pytest` |
| 覆盖率 | `uv run pytest --cov=core --cov=agent` |
| 代码检查 | `uv run ruff check .` |
| 代码格式化 | `uv run ruff format .` |

更多命令见[命令速查](docs/wiki/reference/commands.md)。

## 声明与许可

- 本项目是非官方粉丝项目，与 TDGame Studio、Anotherindie 没有隶属、合作或授权关系。
- 《彼方的她-Aliya》的名称、角色、剧情与相关素材的权利归其各自权利人所有。
- 本仓库代码以 [MIT License](LICENSE) 开源。
