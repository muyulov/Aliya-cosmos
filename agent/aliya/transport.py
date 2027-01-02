"""Aliya 侧 UDS + NDJSON 控制面客户端（设计 6.4）。"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta, tzinfo
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel

from agent.cosmos.contracts import (
    AgentDetail,
    AliyaContext,
    CosmosCapabilities,
    CosmosEvent,
    DesktopLayoutPatch,
    DesktopSnapshot,
    DispatchHandle,
    DispatchIntent,
    DispatchPlan,
    InboundEnvelope,
    LinkState,
    MessageKind,
    PresenceChanged,
    PresenceField,
    PresenceSnapshot,
    ProactiveReceipt,
    ReadablePresence,
    TaskBrief,
    TaskHandle,
    TerminalMessage,
    WorldInference,
    WorldOutcomeReport,
)
from agent.cosmos.contracts.rpc import (
    AckInbound,
    Event,
    Hello,
    HelloOk,
    Inbound,
    RpcRequest,
    RpcResponse,
    Subscribe,
    parse_rpc_line,
)
from core.logger import log
from core.timeutil import local_timezone

CONTRACT_VERSION = "1.0"


def _parse_timezone(name: str, fallback: tzinfo) -> tzinfo:
    """解析 IANA 时区名；非法时退回 fallback，不让时区问题拖垮连接。"""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("时区无法解析，沿用上一个时间来源", 时区=name, 回退=str(fallback))
        return fallback


class RemoteError(Exception):
    """控制面返回的业务错误。"""

    def __init__(self, code: str, message: str, *, retriable: bool = False) -> None:
        super().__init__(message)
        self.code: str = code
        self.retriable: bool = retriable


class RemoteControl:
    """生产环境客户端：一条连接、一个读循环、一个有界 outbox。"""

    def __init__(
        self,
        socket_path: str,
        *,
        token: str,
        timezone: str | None = None,
        request_timeout: float = 15.0,
        outbox_limit: int = 200,
    ) -> None:
        self._socket_path: str = socket_path
        self._token: str = token
        self._timeout: float = request_timeout
        self._outbox: deque[tuple[str, str, dict[str, object]]] = deque(maxlen=outbox_limit)
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[str, asyncio.Future[object]] = {}
        self._inbound: asyncio.Queue[InboundEnvelope] = asyncio.Queue()
        self._events: asyncio.Queue[CosmosEvent] = asyncio.Queue()
        self._presence: PresenceSnapshot | None = None
        self._capabilities: CosmosCapabilities | None = None
        self._topics: set[str] = set()
        self._cursors: dict[str, int] = {}
        self._event_ids: OrderedDict[str, None] = OrderedDict()
        self._connected: bool = False
        self._closed: bool = False
        self._backoff_seconds: float = 1.0
        self._clock_offset: timedelta = timedelta(0)
        #: 握手前的回退时区：优先用本地配置的 clock.tz，未配置时跟随本机。
        self._server_tz: tzinfo = (
            _parse_timezone(timezone, fallback=local_timezone()) if timezone else local_timezone()
        )
        self._server_timezone: str = str(self._server_tz)
        #: 握手时确定的时区；now() 必须按它还原，否则跨时区会差几个小时。
        self._read_task: asyncio.Task[None] | None = None
        #: 当前在跑的连接循环（断线重连或首次连接）。并发调用共享它，避免两条循环
        #: 各开一条真连接、互相挤占 max_clients=1 的名额。
        self._connect_task: asyncio.Task[None] | None = None

    # ---------- 连接 ----------

    async def connect(self, *, deadline: float | None = None) -> None:
        """确保已连接；deadline 秒内未建立则抛 ConnectionError（缺省一直重试）。

        并发调用共享同一条连接循环：第一个调用者启动循环，其余跟随它等待，
        避免两条循环各自握手出一条真连接。
        """
        if self._connected:
            return
        task = self._connect_task
        if task is not None and not task.done():
            # 已有连接循环在跑（断线重连或并发调用）：跟随它，deadline 只约束本次等待。
            # shield 防止跟随者超时把领导者的循环一起取消。
            shielded = asyncio.shield(task)
            try:
                if deadline is None:
                    await shielded
                else:
                    await asyncio.wait_for(shielded, timeout=deadline)
            except TimeoutError:
                raise ConnectionError(f"控制面在 {deadline} 秒内不可达") from None
            if not self._connected:
                raise ConnectionError("控制面连接循环已结束但未建立连接")
            return
        # 单线程事件循环内检查与抢占之间没有 await，并发调用只会产生一个领导者。
        self._connect_task = asyncio.create_task(self._connect_loop(deadline))
        await asyncio.shield(self._connect_task)

    async def _connect_loop(self, deadline: float | None) -> None:
        loop = asyncio.get_running_loop()
        expiry = None if deadline is None else loop.time() + deadline
        while not self._closed:
            try:
                reader, writer = await asyncio.open_unix_connection(self._socket_path)
            except OSError as exc:
                log.debug(
                    "连接控制面失败，准备重试",
                    端点=self._socket_path,
                    错误类型=type(exc).__name__,
                    错误消息=str(exc),
                )
                self._raise_if_expired(expiry, deadline, loop)
                remaining = None if expiry is None else max(expiry - loop.time(), 0.0)
                await self._sleep_backoff(cap=remaining)
                continue
            try:
                capabilities = await self._hello(reader, writer)
            except (ConnectionError, OSError, ValueError) as exc:
                log.warning(
                    "控制面握手失败，准备重试",
                    端点=self._socket_path,
                    错误类型=type(exc).__name__,
                    错误消息=str(exc),
                )
                writer.close()
                with contextlib.suppress(ConnectionResetError):
                    await writer.wait_closed()
                self._raise_if_expired(expiry, deadline, loop)
                remaining = None if expiry is None else max(expiry - loop.time(), 0.0)
                await self._sleep_backoff(cap=remaining)
                continue
            self._reader, self._writer = reader, writer
            self._capabilities = capabilities
            self._connected = True
            self._backoff_seconds = 1.0
            self._read_task = asyncio.create_task(self._read_loop())
            log.info(
                "已连接控制面",
                端点=self._socket_path,
                合约版本=CONTRACT_VERSION,
                服务端时区=self._server_timezone,
                待补发消息=len(self._outbox),
            )
            await self._resubscribe()
            await self._replay_outbox()
            return

    @staticmethod
    def _raise_if_expired(
        expiry: float | None, deadline: float | None, loop: asyncio.AbstractEventLoop
    ) -> None:
        if expiry is not None and loop.time() >= expiry:
            raise ConnectionError(f"控制面在 {deadline} 秒内不可达")

    async def close(self) -> None:
        self._closed = True
        if self._read_task is not None:
            _ = self._read_task.cancel()
            # 任务可能已带着异常结束（如连接循环超时）：gather 收尾，不让异常冒出 close。
            await asyncio.gather(self._read_task, return_exceptions=True)
            self._read_task = None
        if self._connect_task is not None:
            _ = self._connect_task.cancel()
            await asyncio.gather(self._connect_task, return_exceptions=True)
            self._connect_task = None
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(ConnectionResetError, TimeoutError):
                await asyncio.wait_for(self._writer.wait_closed(), timeout=1.0)
            self._writer = None
        self._connected = False
        log.info("控制面连接已关闭", 端点=self._socket_path)

    async def handshake(self) -> CosmosCapabilities:
        if self._capabilities is None:
            await self.connect()
        if self._capabilities is None:
            raise ConnectionError("控制面尚未握手")
        return self._capabilities

    @property
    def timezone(self) -> str:
        """握手确定的 IANA 时区名；调用方据此对齐日志时间戳。"""
        return self._server_timezone

    def now(self) -> datetime:
        """按握手时校准的偏移与服务端时区返回当前时间。

        偏移用本机钟与服务端时间求差，再用服务端时区还原墙钟，`now().hour`
        才是服务端时区里的钟点（主动时段的判断依赖它）。
        """
        return (datetime.now().astimezone() + self._clock_offset).astimezone(self._server_tz)

    async def call(self, method: str, params: dict[str, object]) -> object:
        if not self._connected:
            # 有界等待：控制面不可达时快速失败（可补发消息留在 outbox），
            # 而不是让调用方的回合管线无限挂起。
            await self.connect(deadline=self._timeout)
        request_id = uuid.uuid4().hex
        future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(RpcRequest(id=request_id, method=method, params=params))
            return await asyncio.wait_for(future, timeout=self._timeout)
        except TimeoutError:
            log.warning("控制面请求超时", 方法=method, 超时秒=self._timeout, 请求=request_id)
            raise
        finally:
            _ = self._pending.pop(request_id, None)

    async def _hello(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> CosmosCapabilities:
        writer.write(
            Hello(
                token=self._token,
                contract_version=CONTRACT_VERSION,
                client_id="aliya",
            )
            .model_dump_json()
            .encode()
            + b"\n"
        )
        await writer.drain()
        line = await reader.readline()
        if not line:
            raise ConnectionError("控制面在握手前断开")
        message = parse_rpc_line(line.decode())
        if isinstance(message, RpcResponse) and message.error is not None:
            raise RemoteError(
                message.error.code,
                message.error.message,
                retriable=message.error.retriable,
            )
        if not isinstance(message, HelloOk):
            raise ConnectionError("控制面握手响应非法")
        server_time = message.server_time
        if server_time.tzinfo is None:
            server_time = server_time.replace(tzinfo=UTC)
        self._clock_offset = server_time - datetime.now().astimezone()
        self._server_tz = _parse_timezone(message.timezone, fallback=self._server_tz)
        self._server_timezone = str(self._server_tz)
        log.debug(
            "控制面握手完成",
            合约版本=CONTRACT_VERSION,
            服务端时区=message.timezone,
            时钟偏移毫秒=round(self._clock_offset.total_seconds() * 1000),
        )
        return CosmosCapabilities.model_validate(message.capabilities)

    async def _read_loop(self) -> None:
        reader = self._reader
        if reader is None:
            return
        try:
            while True:
                line = await reader.readline()
                if not line:
                    return
                self._handle_line(line.decode())
        finally:
            self._connected = False
            pending = len(self._pending)
            self._fail_pending()
            if not self._closed:
                log.warning("控制面连接断开，准备重连", 未完成请求=pending)
                self._connect_task = asyncio.create_task(self._connect_loop(None))

    def _handle_line(self, line: str) -> None:
        message = parse_rpc_line(line)
        if isinstance(message, RpcResponse):
            future = self._pending.pop(message.id, None)
            if future is None or future.done():
                return
            if message.ok:
                future.set_result(cast("object", message.result))
            elif message.error is not None:
                future.set_exception(
                    RemoteError(
                        message.error.code,
                        message.error.message,
                        retriable=message.error.retriable,
                    )
                )
            else:
                future.set_exception(RemoteError("unknown", "控制面返回错误"))
        elif isinstance(message, Inbound):
            self._inbound.put_nowait(InboundEnvelope.model_validate(message.envelope))
        elif isinstance(message, Event):
            event = CosmosEvent.model_validate(message.event)
            if event.event_id in self._event_ids:
                return
            self._event_ids[event.event_id] = None
            while len(self._event_ids) > 1000:
                _ = self._event_ids.popitem(last=False)
            self._cursors[event.topic] = max(self._cursors.get(event.topic, 0), event.sequence)
            if event.topic == "presence.changed":
                changed = PresenceChanged.model_validate(event.payload)
                self._presence = changed.snapshot
            self._events.put_nowait(event)

    def _fail_pending(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError("控制面连接断开"))
                # 标记异常已读取，避免无人 await 时刷 "never retrieved"。
                _ = future.exception()
        self._pending.clear()

    async def _sleep_backoff(self, *, cap: float | None = None) -> None:
        delay = self._backoff_seconds
        if cap is not None:
            # 有 deadline 的循环不超时太深：退避不超过本次等待的剩余时间。
            delay = min(delay, cap)
        log.debug(
            "控制面暂不可用，退避后重试",
            端点=self._socket_path,
            退避秒=delay,
        )
        await asyncio.sleep(delay)
        self._backoff_seconds = min(self._backoff_seconds * 2, 30)

    async def _send(self, message: BaseModel) -> None:
        if self._writer is None:
            raise ConnectionError("控制面未连接")
        self._writer.write(message.model_dump_json().encode() + b"\n")
        await self._writer.drain()

    async def _resubscribe(self) -> None:
        if not self._topics:
            return
        await self._send(
            Subscribe(topics={topic: self._cursors.get(topic, 0) for topic in self._topics})
        )

    async def _replay_outbox(self) -> None:
        if not self._outbox:
            return
        log.info("重放未确认的出站消息", 数量=len(self._outbox))
        for client_msg_id, method, params in list(self._outbox):
            try:
                _ = await self.call(method, params)
            except RemoteError as exc:
                # 业务拒绝是终态：重放只会得到同样结果，继续重试会无限循环。
                self._remove_outbox(client_msg_id)
                log.warning(
                    "补发的出站消息被业务拒绝，已丢弃",
                    方法=method,
                    错误码=exc.code,
                    错误消息=str(exc),
                )
                continue
            except (ConnectionError, TimeoutError) as exc:
                log.debug(
                    "出站补发中断，等待下次重连",
                    方法=method,
                    错误类型=type(exc).__name__,
                    剩余数量=len(self._outbox),
                )
                return
            self._remove_outbox(client_msg_id)

    def _remove_outbox(self, client_msg_id: str) -> None:
        self._outbox = deque(
            (item for item in self._outbox if item[0] != client_msg_id),
            maxlen=self._outbox.maxlen,
        )

    async def _call_replayable(self, method: str, params: dict[str, object]) -> object:
        client_msg_id = uuid.uuid4().hex
        payload = {**params, "client_msg_id": client_msg_id}
        limit = self._outbox.maxlen
        if limit is not None and len(self._outbox) >= limit:
            log.warning("出站补发队列已满，将丢弃最旧消息", 上限=limit, 方法=method)
        self._outbox.append((client_msg_id, method, payload))
        try:
            result = await self.call(method, payload)
        except RemoteError as exc:
            # 服务端已明确拒绝，消息不再是「未确认」状态，不能留在补发队列。
            self._remove_outbox(client_msg_id)
            log.warning(
                "出站消息被业务拒绝，不再补发",
                方法=method,
                错误码=exc.code,
                错误消息=str(exc),
            )
            raise
        # 连接中断 / 超时：保留在队列里，等重连后由 _replay_outbox 补发。
        self._remove_outbox(client_msg_id)
        return result

    # ---------- 流 ----------

    async def inbound(self) -> AsyncIterator[InboundEnvelope]:
        if not self._connected:
            await self.connect()
        while True:
            yield await self._inbound.get()

    async def ack_inbound(self, message_id: str) -> None:
        if self._connected:
            await self._send(AckInbound(message_id=message_id))

    async def subscribe(
        self,
        topics: Sequence[str],
        *,
        since_sequence: int | None = None,
        cursors: Mapping[str, int] | None = None,
    ) -> AsyncIterator[CosmosEvent]:
        self._topics = set(topics)
        if cursors:
            for topic, sequence in cursors.items():
                if topic in self._topics:
                    self._cursors[topic] = max(self._cursors.get(topic, 0), sequence)
        if since_sequence is not None:
            for topic in topics:
                _ = self._cursors.setdefault(topic, since_sequence)
        if not self._connected:
            await self.connect()
        else:
            await self._resubscribe()
        log.debug(
            "已订阅控制面事件",
            主题数=len(self._topics),
            主题="、".join(sorted(self._topics)),
        )
        while True:
            event = await self._events.get()
            if event.topic in self._topics:
                yield event

    # ---------- 桌面 ----------

    async def describe_desktop(self) -> DesktopSnapshot:
        return DesktopSnapshot.model_validate(await self.call("describe_desktop", {}))

    async def get_agent(self, agent_id: str) -> AgentDetail:
        return AgentDetail.model_validate(await self.call("get_agent", {"agent_id": agent_id}))

    async def open_agent(self, agent_id: str) -> AgentDetail:
        return AgentDetail.model_validate(await self.call("open_agent", {"agent_id": agent_id}))

    async def patch_layout(self, patch: DesktopLayoutPatch) -> DesktopSnapshot:
        return DesktopSnapshot.model_validate(
            await self.call("patch_layout", {"patch": patch.model_dump(mode="json")})
        )

    # ---------- 调度 ----------

    async def plan(self, intent: DispatchIntent) -> DispatchPlan:
        return DispatchPlan.model_validate(
            await self.call("plan", {"intent": intent.model_dump(mode="json")})
        )

    async def invoke_agent(
        self, agent_id: str, params: dict[str, object], *, session_id: str
    ) -> TaskHandle:
        return TaskHandle.model_validate(
            await self.call(
                "invoke_agent",
                {"agent_id": agent_id, "params": params, "session_id": session_id},
            )
        )

    async def execute_plan(self, plan: DispatchPlan) -> DispatchHandle:
        return DispatchHandle.model_validate(
            await self.call("execute_plan", {"plan": plan.model_dump(mode="json")})
        )

    async def cancel_task(self, task_id: str) -> None:
        _ = await self.call("cancel_task", {"task_id": task_id})

    async def cancel_dispatch(self, dispatch_id: str) -> None:
        _ = await self.call("cancel_dispatch", {"dispatch_id": dispatch_id})

    async def retry_task(self, task_id: str) -> TaskHandle:
        return TaskHandle.model_validate(await self.call("retry_task", {"task_id": task_id}))

    async def list_tasks(self, agent_id: str | None = None, limit: int = 20) -> list[TaskBrief]:
        result = await self.call("list_tasks", {"agent_id": agent_id, "limit": limit})
        if not isinstance(result, list):
            raise RemoteError("invalid_response", "list_tasks 返回非列表")
        return [TaskBrief.model_validate(item) for item in cast("list[object]", result)]

    # ---------- 状态 ----------

    def get_presence(self) -> PresenceSnapshot:
        if self._presence is not None:
            return self._presence
        return PresenceSnapshot(
            captured_at=self.now(),
            readable=ReadablePresence(summary="暂时看不到状态", tone="unknown"),
        )

    async def fetch_presence(self) -> PresenceSnapshot:
        snapshot = PresenceSnapshot.model_validate(await self.call("get_presence", {}))
        self._presence = snapshot
        return snapshot

    async def set_presence_visibility(self, fields: Sequence[PresenceField]) -> None:
        _ = await self.call("set_presence_visibility", {"fields": list(fields)})

    async def get_link_state(self) -> LinkState:
        return cast("LinkState", await self.call("get_link_state", {}))

    async def get_world_view(self, force: bool = False) -> WorldInference | None:
        result = await self.call("get_world_view", {"force": force})
        return None if result is None else WorldInference.model_validate(result)

    async def refresh_world(self) -> WorldInference | None:
        result = await self.call("refresh_world", {})
        return None if result is None else WorldInference.model_validate(result)

    async def set_aliya_context(self, ctx: AliyaContext) -> None:
        _ = await self.call("set_aliya_context", {"context": ctx.model_dump(mode="json")})

    async def report_world_outcome(self, report: WorldOutcomeReport) -> None:
        _ = await self.call(
            "report_world_outcome",
            {"report": report.model_dump(mode="json")},
        )

    # ---------- 消息 ----------

    async def deliver(self, text: str, *, session_id: str, kind: MessageKind = "chat") -> None:
        _ = await self._call_replayable(
            "deliver", {"text": text, "session_id": session_id, "kind": kind}
        )

    async def notify(self, text: str, *, dispatch_id: str | None = None) -> ProactiveReceipt:
        result = await self._call_replayable("notify", {"text": text, "dispatch_id": dispatch_id})
        return ProactiveReceipt.model_validate(result)

    async def send_proactive(self, text: str) -> ProactiveReceipt:
        result = await self._call_replayable("send_proactive", {"text": text})
        return ProactiveReceipt.model_validate(result)

    async def history(self, session_id: str, limit: int = 20) -> list[TerminalMessage]:
        result = await self.call("history", {"session_id": session_id, "limit": limit})
        if not isinstance(result, list):
            raise RemoteError("invalid_response", "history 返回非列表")
        return [TerminalMessage.model_validate(item) for item in cast("list[object]", result)]
