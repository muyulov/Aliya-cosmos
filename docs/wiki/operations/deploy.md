# 部署

## 1. 部署形态

| 形态 | 适用 | 差异点 |
| --- | --- | --- |
| 同进程（默认） | 单机部署、开发调试 | `MessageBus` / `EventBus` 用 asyncio 队列；时间戳统一 `ClockService`；无序列化开销 |
| 独立进程（Aliya） | Aliya 独立迭代、崩溃隔离 | 控制面走 Unix 域套接字 + NDJSON；首行握手，之后请求-响应、入站与事件共用一条连接 |
| 分进程 / 跨机 | 多客户端、远程部署 | 换成 IPC / WebSocket 适配器；所有契约必须可 JSON 序列化；事件需要重连与补偿 |

设计要求：**契约模型一律可 JSON 序列化**，不使用只有同进程能传的对象（future、生成器、闭包）。这样换传输层时不用改契约。

传输层是端口（`MessageBus` / `EventBus`），不是组件：`TerminalService` 只依赖端口，不知道背后是队列还是 WebSocket。

### 1.1 为什么端口要由一个 Service 承载

端口是接口，接口本身没有生命周期，但进程内实现有：队列要创建、要关闭、要取消订阅者。因此默认实现交给 `BusService` 托管——它只做三件事：

| 职责 | 说明 |
| --- | --- |
| 持有实现 | 内部构造 `MemoryMessageBus` / `MemoryEventBus` |
| 暴露端口 | `bus.messages` / `bus.events` 返回 `MessageBusPort` / `EventBusPort` |
| 管理生命周期 | `start()` 初始化、`stop()` 关闭所有队列并唤醒等待者 |

其他服务把 `BusService` 当普通依赖注入，再通过属性拿端口；换 WebSocket / IPC 时只换 `BusService` 内部的实现，服务代码与端口签名不动。

`UserChannelPort` / `WorldReasoningPort` 这类部署方端口不走容器注入（容器只认 Service 与配置节点），而是用 setter 注入：

```python
terminal.set_user_channel(channel)
world.set_port(port)
```

内置的 `WebSocketChannelService` 在自己的 `start()` 里注入自己，停止时把通道交还给内存兜底；CLI 则在 `lifespan()` 之后接管，因此 CLI 与 WebSocket 通道只能二选一。

链路状态这类「反向读取」也用 setter 解耦：`assembly` 把 `TerminalService.link_state` 注册给 `WorldBridgeService`，两个服务的构造器因此没有循环依赖。

## 2. 分进程形态的必答题

同进程下可以不做，跨进程必须处理：

- 断线重连后的事件补偿：按 `event_id` 与 `sequence` 拉取缺口。
- 投递语义：默认至少一次（at-least-once），消费方按 `event_id` 去重。
- 时钟偏差：以 cosmos 侧时间戳为准，Aliya 侧不自行生成排序依据。

## 3. 生产注意事项

| 项 | 建议 |
| --- | --- |
| 控制面令牌 | `ALIYA_CONTROL_TOKEN` 只从进程环境变量读，`.env` 不会注入 `os.environ`；服务端与客户端必须同值 |
| 日志 | 按天轮转，默认保留 7 天；长期采集请另接 sink |
