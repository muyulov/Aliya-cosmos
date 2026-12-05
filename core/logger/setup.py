"""日志装配与门面。

职责：
- 暴露 log 对象：调用 log.info("消息", face=..., 任意字段=值) 时字段自动成树，
  并把 context.py 里的上下文自动并入字段。
- 编排 sink 装配（委托给 sinks.py）。
- 桥接标准库 logging（sqlalchemy、httpx 等）到 loguru，统一格式。

导入关系：setup 依赖 sinks / context / config，反向不成立，不存在导入环。
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import tzinfo
from pathlib import Path
from types import FrameType, ModuleType
from typing import override
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger

import core.logger.context as context_module
import core.logger.faces as faces_module
from core.config import LogSettings, get_settings
from core.logger.sinks import LogFiles, add_console_sink, add_file_sinks
from core.logger.types import Record

_INTERCEPTED_LOGGERS = (
    "sqlalchemy",
    "asyncio",
    "httpx",
    "httpcore",
)

#: 本文件所在目录：用于把「来源」定位到业务调用点，而不是日志门面内部
_LOGGER_DIR = Path(__file__).resolve().parent


def _caller_depth() -> int:
    """计算 loguru 的 depth：跳过本模块内的门面帧，落在真正的业务调用点。

    固定写 depth=2 不够用：`Service.log_error` 这类包装层会再套一层，来源就
    停在包装函数上。这里按文件名判断——只要还在 `core/logger/` 里就继续往上走，
    第一个外部帧就是调用点。包装层可用 `log.stacklevel()` 再多跳一层。
    """
    frame = sys._getframe(1)  # pyright: ignore[reportPrivateUsage]
    depth = 0
    while frame is not None and Path(frame.f_code.co_filename).parent == _LOGGER_DIR:
        frame = frame.f_back
        depth += 1
    return depth


class Log:
    """日志门面：把 kwargs 收集为结构化字段并注入 loguru。

    类型注解约定：face 为颜文字字符串，fields 为任意键值的结构化字段，
    因此这里必须宽松（object），这也是 loguru 自身的签名风格。

    门面可派生：bind 追加基础字段，prefix 追加消息前缀，两者互不干扰，
    各自返回新实例，互不修改原对象。
    """

    #: 颜文字常量表，便于 log.face.CHEER 这样取用
    face: ModuleType = faces_module

    def __init__(
        self, base: dict[str, object] | None = None, prefix: str = "", offset: int = 0
    ) -> None:
        self._base: dict[str, object] = dict(base) if base else {}
        self._prefix: str = prefix
        #: 来源定位的额外跳层数，由 stacklevel() 派生，见 _caller_depth
        self._offset: int = offset

    def bind(self, **kv: object) -> Log:
        """返回带基础字段的派生门面。

        字段优先级为「基础字段 → 上下文 → 调用点」，调用点最高，
        因此服务里临时覆盖 服务= 这类字段是可行的。

        与既有基础字段同名时同样以后一次为准：bind(服务="x").bind(服务="y")
        的结果是 服务=y。
        """
        return Log({**self._base, **kv}, self._prefix, self._offset)

    def prefix(self, text: str) -> Log:
        """返回带消息前缀的派生门面，渲染为 [text] 消息。

        多次调用时以后一次为准（覆盖而非追加）：prefix("A").prefix("B")
        渲染为 [B] 消息。
        """
        return Log(self._base, text, self._offset)

    def stacklevel(self, levels: int = 1) -> Log:
        """返回「来源再上跳 levels 层」的派生门面。

        供包装函数使用：`Service.log_error` 调 `self.log.stacklevel().error(...)`，
        来源才会落在调用 `log_error` 的业务代码上，而不是包装函数自己。
        做成派生实例而不是方法形参，是为了不给 info/error 增加命名参数——
        否则 `**fields` 展开时类型检查会认为字段可能撞上这个形参。
        """
        return Log(self._base, self._prefix, self._offset + levels)

    def _compose(self, message: str) -> str:
        return f"[{self._prefix}] {message}" if self._prefix else message

    def _emit(self, level: str, message: str, face: str | None = None, **fields: object) -> None:
        resolved = face or faces_module.DEFAULT_BY_LEVEL.get(level.upper(), "")
        merged = {**self._base, **context_module.current(), **fields}
        # 动态算 depth：跳过门面自身的帧，来源才落在业务调用点而不是 setup.py
        depth = _caller_depth() + self._offset
        logger.bind(face=resolved, fields=merged).opt(depth=depth).log(
            level.upper(), self._compose(message)
        )

    def debug(self, message: str, face: str | None = None, **fields: object) -> None:
        self._emit("DEBUG", message, face, **fields)

    def info(self, message: str, face: str | None = None, **fields: object) -> None:
        self._emit("INFO", message, face, **fields)

    def success(self, message: str, face: str | None = None, **fields: object) -> None:
        self._emit("SUCCESS", message, face, **fields)

    def warning(self, message: str, face: str | None = None, **fields: object) -> None:
        self._emit("WARNING", message, face, **fields)

    def error(self, message: str, face: str | None = None, **fields: object) -> None:
        self._emit("ERROR", message, face, **fields)

    def critical(self, message: str, face: str | None = None, **fields: object) -> None:
        self._emit("CRITICAL", message, face, **fields)

    def exception(self, message: str, face: str | None = None, **fields: object) -> None:
        """记录异常并附带 traceback。"""
        resolved = face or faces_module.DEFAULT_BY_LEVEL.get("ERROR", "")
        merged = {**self._base, **context_module.current(), **fields}
        depth = _caller_depth() + self._offset
        logger.bind(face=resolved, fields=merged).opt(depth=depth).exception(self._compose(message))

    @contextmanager
    def context(self, **kv: object) -> Generator[None, None, None]:
        """临时附加业务维度到日志上下文，退出时自动还原。

        返回类型写 Generator 而非 Iterator：@contextmanager 用 Iterator 标注
        已被类型检查器视为弃用。
        """
        token = context_module.bind(**kv)
        try:
            yield
        finally:
            context_module.reset(token)


#: 全局日志对象
log = Log()


class InterceptHandler(logging.Handler):
    """把标准库 logging 记录转发给 loguru。

    这里显式 `logger.bind` 而不是裸 `logger.log`：桥接路径绕过了 `Log._emit`，
    是「上下文自动携带」唯一的旁路，必须自己把 contextvars 里的业务维度
    （request_id 等）与颜文字合流，否则第三方库日志在并发场景无法归因。
    """

    @override
    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            # 未注册的级别名（某个库自定义的级别，如 NOTICE）：loguru 收数字级别，
            # 却不收未知的级别字符串（`log("25")` 会抛 ValueError），故退回 levelno。
            level = record.levelno

        # 从 emit 的调用者（logging 内部）起步往上走，跳过 logging 自己的每一帧。
        # 起点必须落在 logging 里——若从 emit 自己的帧起步，这个循环一次都不会执行，
        # 记出来的来源就是 logging:handle 而不是真正的调用点。
        frame: FrameType | None = logging.currentframe().f_back
        depth = 1
        while frame is not None and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1

        logger.bind(
            face=faces_module.DEFAULT_BY_LEVEL.get(record.levelname.upper(), ""),
            fields=context_module.current(),
        ).opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


def _resolve_timezone(name: str | None) -> tzinfo | None:
    """解析日志时区；未配置返回 None（跟随本机），非法值告警后同样跟本机。"""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("日志时区无法解析，按本机时区输出", 时区=name)
        return None


def _timezone_patcher(zone: tzinfo) -> Callable[[Record], None]:
    """把每条记录的时间戳换算到指定时区；渲染层无需再关心时区。"""

    def _patch(record: Record) -> None:
        record["time"] = record["time"].astimezone(zone)

    return _patch


def _noop_patcher(_record: Record) -> None:
    """清空时区时的替身。

    loguru 的 `configure(patcher=None)` 只判 `is not None`，传 None 不会清除
    上一次装的 patcher；必须换成一个空函数，才能让「不传时区 → 跟随本机」成立。
    """


def set_log_timezone(name: str | None) -> None:
    """只切换日志时间戳的时区，不重建 sink。

    供握手后对齐控制面时区；`None` 表示回到本机时区。
    """
    zone = _resolve_timezone(name)
    _ = logger.configure(
        patcher=_timezone_patcher(zone) if zone is not None else _noop_patcher
    )


def setup_logging(
    settings: LogSettings | None = None,
    *,
    console_level: str | None = None,
    timezone: str | None = None,
) -> LogFiles:
    """装配日志，返回本次启动实际写入的文件。可重复调用，会先移除已有 sink。

    `console_level` 只覆盖控制台 sink 的级别；两个文件 sink 仍跟随配置，
    因此交互式入口能在终端里只看错误，完整 INFO 日志照常落盘。

    `timezone` 是 IANA 时区名；入口传 `clock.tz` 时日志时间戳与业务时间统一，
    不传则跟随本机。轮转按记录时间判断，因此也与这里的时区一致。
    """
    # 同上：显式判 None，避免配置模型定义 __bool__ / __len__ 后静默回退
    cfg = settings if settings is not None else get_settings().log

    # 返回的 handler id 在运行期不需要，显式赋给 _ 表示有意忽略
    _ = logger.remove()

    add_console_sink(cfg, level=console_level)
    files = add_file_sinks(cfg)

    # 每次装配都重设 patcher：上一条用例/上一次启动留下的时区不能带到本次。
    set_log_timezone(timezone)

    _intercept_stdlib()

    log.info(
        "日志已就绪",
        face=faces_module.START,
        级别=cfg.level.upper(),
        主日志=str(files.app),
        错误日志=str(files.error),
    )
    return files


def _intercept_stdlib() -> None:
    """接管标准库与第三方库日志。"""
    logging.basicConfig(handlers=[InterceptHandler()], level=0, force=True)
    for name in _INTERCEPTED_LOGGERS:
        target = logging.getLogger(name)
        target.handlers = [InterceptHandler()]
        target.propagate = False


__all__ = ["InterceptHandler", "Log", "log", "set_log_timezone", "setup_logging"]
