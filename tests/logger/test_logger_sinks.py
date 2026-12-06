"""sink 装配测试。"""

from __future__ import annotations

import inspect
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

import pytest
from loguru import logger

from core.config import LogSettings
from core.logger import setup_logging
from core.logger.setup import InterceptHandler

if TYPE_CHECKING:
    from loguru import Message


@pytest.fixture(autouse=True)
def _restore_logger():
    """每个用例前后重置 loguru，避免 sink 泄漏到其他测试。"""
    yield
    _ = logger.remove()
    logging.getLogger().handlers = []


def _cfg(tmp_path: Path, **overrides: object) -> LogSettings:
    base: dict[str, object] = {
        "level": "INFO",
        "dir": str(tmp_path / "logs"),
        "retention": "1 day",
        # 这些用例断言的是「字段有没有被记下来」，钉住树形格式以免与默认布局耦合；
        # 默认布局与单行渲染各有专门用例覆盖。
        "layout": "tree",
    }
    base.update(overrides)
    # 覆盖项是动态拼进来的，**base 无法静态校验，这里显式抑制
    return LogSettings(**base)  # pyright: ignore[reportArgumentType]


class _Core(Protocol):
    """loguru 私有核心对象的最小形状，仅取用其中已注册的 sink 表。"""

    handlers: dict[int, object]


def _sink_count() -> int:
    """已注册 sink 的数量。

    loguru 未公开该信息，只能读私有属性 _core.handlers；该属性不在类型标注里，
    故对属性访问放宽一次，再用 _Core 承接出显式形状，避免未知类型一路扩散。
    """
    core = cast("_Core", logger._core)  # pyright: ignore[reportAttributeAccessIssue]
    return len(core.handlers)


def test_装配三个_sink(tmp_path: Path) -> None:
    _ = setup_logging(_cfg(tmp_path))
    assert _sink_count() == 3


def test_日志时区随装配切换并可回到本机(tmp_path: Path) -> None:
    """回归：loguru 的 `patcher=None` 不会清 patcher，再装配必须换回空实现。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from core.logger import log

    local_offset = datetime.now().astimezone().utcoffset()
    # 选一个与主机不同的时区，才能区分「上一次的 patcher 还在」与「已回到本机」
    zone_name = (
        "Pacific/Kiritimati"
        if local_offset != timedelta(hours=14)
        else "Pacific/Midway"
    )
    zone = ZoneInfo(zone_name)
    captured: list[datetime] = []

    def capture(message: Message) -> None:
        captured.append(message.record["time"])

    _ = setup_logging(_cfg(tmp_path), timezone=zone_name)
    handler = logger.add(capture, format="{message}")
    log.info("第一次")
    _ = logger.remove(handler)
    assert captured[-1].utcoffset() == zone.utcoffset(captured[-1])

    _ = setup_logging(_cfg(tmp_path))
    handler = logger.add(capture, format="{message}")
    log.info("第二次")
    _ = logger.remove(handler)
    assert captured[-1].utcoffset() == local_offset


def test_普通信息只进主日志(tmp_path: Path) -> None:
    files = setup_logging(_cfg(tmp_path))
    logger.info("普通信息")
    logger.remove()

    assert "普通信息" in files.app.read_text(encoding="utf-8")
    assert "普通信息" not in files.error.read_text(encoding="utf-8")


def test_错误同时进主日志与错误日志(tmp_path: Path) -> None:
    files = setup_logging(_cfg(tmp_path))
    logger.error("出错了")
    logger.remove()

    assert "出错了" in files.app.read_text(encoding="utf-8")
    assert "出错了" in files.error.read_text(encoding="utf-8")


def test_默认按天轮转() -> None:
    assert LogSettings().rotation == "00:00"


def test_默认文件名带启动时间模板() -> None:
    """文件名带 {time} 模板：每次启动一组新文件，且 retention 能跨启动识别同族文件。"""
    assert LogSettings().file_name == "cosmos-main-{time:%Y%m%d-%H%M%S}.log"
    assert LogSettings().error_file_name == "cosmos-error-{time:%Y%m%d-%H%M%S}.log"


def test_默认布局是单行() -> None:
    assert LogSettings().layout == "line"


def test_默认输出单行内联字段(tmp_path: Path) -> None:
    """默认布局即单行：不做任何配置时，字段就内联在同一条记录里。"""
    from core.logger import log

    cfg = LogSettings(level="INFO", dir=str(tmp_path / "logs"), retention="1 day")
    files = setup_logging(cfg)
    log.info("用户回合已入队", 参与者="qq:1")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "用户回合已入队 | 参与者=qq:1" in text
    assert "├─" not in text


def test_门面自动携带上下文字段(tmp_path: Path) -> None:
    """log.info 时，上下文里的键自动成为树形字段。"""
    from core.logger import context, log

    files = setup_logging(_cfg(tmp_path))
    with context.request_scope("rid-1"):
        log.info("带上下文")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "带上下文" in text
    assert "rid-1" in text
    assert "request_id" in text


def test_调用点字段覆盖上下文(tmp_path: Path) -> None:
    """kwargs 显式传值与上下文同名时，以调用点为准。"""
    from core.logger import context, log

    files = setup_logging(_cfg(tmp_path))
    with context.request_scope("ctx-id"):
        log.info("覆盖", request_id="explicit-id")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "explicit-id" in text
    assert "ctx-id" not in text


def test_log_context_上下文管理器(tmp_path: Path) -> None:
    from core.logger import log

    files = setup_logging(_cfg(tmp_path))
    with log.context(会话="s-9"):
        log.info("会话内")
    log.info("会话外")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    inside, _, outside = text.partition("会话外")
    assert "s-9" in inside
    assert "s-9" not in outside


def test_不再暴露_bind_request() -> None:
    from core.logger import log

    assert not hasattr(log, "bind_request")


def test_TTY_着色不污染日志文件(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """控制台着色不得写进文件：三 sink 共享 record，串用标记位就会串色。"""
    import core.logger.sinks as sinks_module

    monkeypatch.setattr(sinks_module, "_is_tty", lambda: True)
    files = setup_logging(_cfg(tmp_path))
    logger.info("着色检查")
    logger.error("着色错误检查")
    logger.remove()

    for path in (files.app, files.error):
        assert b"\x1b[" not in path.read_bytes(), f"{path.name} 不应包含 ANSI 转义序列"


def test_两个文件_sink_都能拿到堆栈(tmp_path: Path) -> None:
    """堆栈只提取一次并缓存，主日志与错误日志都要有，且各只有一份。"""
    files = setup_logging(_cfg(tmp_path))
    try:
        raise KeyError("boom")
    except KeyError:
        logger.exception("带堆栈的错误")
    logger.remove()

    for path in (files.app, files.error):
        text = path.read_text(encoding="utf-8")
        assert text.count("Traceback (most recent call last)") == 1
        assert "KeyError: 'boom'" in text


def test_桥接路径堆栈也只出现一次(tmp_path: Path) -> None:
    """标准库 logging 桥接过来的异常，同样不应重复追加堆栈。"""
    cfg = _cfg(tmp_path, level="DEBUG")
    files = setup_logging(cfg)
    try:
        raise ValueError("来自标准库")
    except ValueError:
        logging.getLogger("asyncio").exception("桥接异常")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert text.count("Traceback (most recent call last)") == 1
    assert "ValueError: 来自标准库" in text


def test_第三方库日志经桥接后仍统一格式(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, level="DEBUG")
    files = setup_logging(cfg)
    logging.getLogger("sqlalchemy.engine").info("第三方库日志")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "[I]" in text
    assert "第三方库日志" in text


def test_桥接日志自动携带上下文(tmp_path: Path) -> None:
    """回归：第三方库日志也要带上 request_id，否则并发场景无法归因。

    桥接路径绕过了 `Log._emit`，上下文与颜文字都得在这里自行合流。
    """
    from core.logger import context

    cfg = _cfg(tmp_path, level="DEBUG")
    files = setup_logging(cfg)
    with context.request_scope("bridged-rid"):
        logging.getLogger("sqlalchemy.engine").info("桥接日志")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "桥接日志" in text
    assert "bridged-rid" in text
    assert "request_id" in text


def test_bind_附加基础字段(tmp_path: Path) -> None:
    from core.logger import log

    files = setup_logging(_cfg(tmp_path))
    log.bind(服务="clock").info("绑定了字段")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "服务: clock" in text


def test_prefix_渲染消息前缀(tmp_path: Path) -> None:
    from core.logger import log

    files = setup_logging(_cfg(tmp_path))
    log.prefix("clock").info("时钟服务已启动")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "[clock] 时钟服务已启动" in text


def test_bind_与_prefix_可链式叠加(tmp_path: Path) -> None:
    from core.logger import log

    files = setup_logging(_cfg(tmp_path))
    log.bind(服务="clock").prefix("clock").info("链式")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "[clock] 链式" in text
    assert "服务: clock" in text


def test_调用点字段覆盖_bind_字段(tmp_path: Path) -> None:
    """bind 的字段优先级最低，调用点显式传值应胜出。"""
    from core.logger import log

    files = setup_logging(_cfg(tmp_path))
    log.bind(服务="clock").info("覆盖", 服务="db")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "服务: db" in text
    assert "服务: clock" not in text


def test_prefix_作用于_exception(tmp_path: Path) -> None:
    from core.logger import log

    files = setup_logging(_cfg(tmp_path))
    try:
        raise KeyError("boom")
    except KeyError:
        log.prefix("clock").exception("带堆栈")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "[clock] 带堆栈" in text


def test_每次启动写一组独立文件(tmp_path: Path) -> None:
    """两次装配必须落到两组文件：写死文件名会把两次启动的内容混进同一个文件。"""
    overrides: dict[str, object] = {
        "file_name": "app-{time:%Y%m%d-%H%M%S-%f}.log",
        "error_file_name": "error-{time:%Y%m%d-%H%M%S-%f}.log",
    }
    first = setup_logging(_cfg(tmp_path, **overrides))
    logger.info("第一次启动")
    second = setup_logging(_cfg(tmp_path, **overrides))
    logger.info("第二次启动")
    logger.remove()

    assert first.app != second.app
    assert "第一次启动" in first.app.read_text(encoding="utf-8")
    assert "第一次启动" not in second.app.read_text(encoding="utf-8")
    assert "第二次启动" in second.app.read_text(encoding="utf-8")


def test_单行布局把字段内联(tmp_path: Path) -> None:
    from core.logger import log

    files = setup_logging(_cfg(tmp_path, layout="line"))
    log.info("用户回合已入队", 参与者="qq:1", 已取消旧计划=0)
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "用户回合已入队 | 参与者=qq:1 | 已取消旧计划=0" in text


def test_单行布局下堆栈独立成块(tmp_path: Path) -> None:
    """堆栈是单行布局里唯一换行的部分：压成一行会彻底失去可读性。"""
    files = setup_logging(_cfg(tmp_path, layout="line"))
    try:
        raise KeyError("boom")
    except KeyError:
        logger.exception("带堆栈")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    _, separator, rest = text.partition("带堆栈")
    assert separator, "带堆栈这条日志没写进文件"
    assert rest.startswith("\n"), "堆栈应另起一行，而不是挤在字段后面"
    assert "    └─ 堆栈" in rest
    assert "KeyError: 'boom'" in rest


def test_color_always_强制控制台着色(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """非终端下也能要求彩色：IDE 输出窗 / CI 面板常常拿不到 isatty。"""
    _ = setup_logging(_cfg(tmp_path, color="always"))
    logger.info("彩色")
    logger.remove()

    assert "\x1b[" in capsys.readouterr().err


def test_color_never_即使终端也不着色(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import core.logger.sinks as sinks_module

    monkeypatch.setattr(sinks_module, "_is_tty", lambda: True)
    _ = setup_logging(_cfg(tmp_path, color="never"))
    logger.info("无色")
    logger.remove()

    assert "\x1b[" not in capsys.readouterr().err


def test_json_模式端到端(tmp_path: Path) -> None:
    """回归：sink 侧要按配置挑到 JSON 渲染器，此前只有 formatters 层的单测。"""
    from core.logger import log

    files = setup_logging(_cfg(tmp_path, json_output=True, color="always"))
    # 必须走本项目的门面：裸 logger.info 的 kwargs 会被 loguru 当成 str.format 参数，
    # 不会进 extra，也就成不了结构化字段
    log.info("平铺", 参与人="qq:1")
    logger.remove()

    raw = files.app.read_text(encoding="utf-8").strip().splitlines()[-1]
    payload = cast("dict[str, object]", json.loads(raw))

    assert payload["message"] == "平铺"
    assert payload["level"] == "INFO"
    assert payload["参与人"] == "qq:1"
    # JSON 模式忽略颜色：ANSI 会被 json.dumps 转义成字面量，采集端拿到的是垃圾
    assert "\x1b[" not in raw


def test_日志带上调用点来源(tmp_path: Path) -> None:
    """默认开启来源：每条日志都能看出是哪个文件哪一行打的。"""
    from core.logger import log

    files = setup_logging(_cfg(tmp_path))
    log.info("来源检查")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "test_logger_sinks.py:" in text


def test_stacklevel_把来源落在包装层的调用者(tmp_path: Path) -> None:
    """回归：Service.log_error 这类包装层要多跳一层，来源才是业务代码。"""
    from core.logger import log

    def wrapper() -> None:
        log.stacklevel().info("经包装层")

    files = setup_logging(_cfg(tmp_path))
    # currentframe() 的类型是 FrameType | None，断言只为收窄类型
    frame = inspect.currentframe()
    assert frame is not None
    line = frame.f_lineno + 1
    wrapper()
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert f"test_logger_sinks.py:{line}" in text


def test_关闭来源后不输出调用点(tmp_path: Path) -> None:
    from core.logger import log

    files = setup_logging(_cfg(tmp_path, source=False))
    log.info("无来源检查")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    assert "test_logger_sinks.py:" not in text


def test_门面各级别方法都能落盘(tmp_path: Path) -> None:
    """回归：debug / success / critical 也要能走到 sink（此前只覆盖了 info / error）。"""
    from core.logger import log

    files = setup_logging(_cfg(tmp_path, level="TRACE"))
    log.debug("调试")
    log.success("成功")
    log.critical("严重")
    logger.remove()

    text = files.app.read_text(encoding="utf-8")
    # 头部现在夹着调用点来源（[D] 文件名:行号 ...），因此按「级别标记 + 消息」分段断言
    assert "[D]" in text
    assert "(・_・;) 调试" in text
    assert "[S]" in text and "成功" in text  # SUCCESS 没有默认颜文字
    assert "[C]" in text and "(╯°□°)╯ 严重" in text


def test_session_path_无占位符时按字面拼接(tmp_path: Path) -> None:
    """回归：固定文件名没有模板要反查，直接拼路径即可。"""
    import core.logger.sinks as sinks_module

    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    resolved = sinks_module._session_path(  # pyright: ignore[reportPrivateUsage]
        log_dir,
        "app.log",
    )

    assert resolved == log_dir / "app.log"


def test_session_path_找不到候选时回退字面路径(tmp_path: Path) -> None:
    """回归：模板还没落盘（目录为空）时也要给出确定路径，而不是在 max() 上抛错。"""
    import core.logger.sinks as sinks_module

    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    resolved = sinks_module._session_path(  # pyright: ignore[reportPrivateUsage]
        log_dir,
        "app-{time:%Y%m%d}.log",
    )

    assert resolved == log_dir / "app-{time:%Y%m%d}.log"


def test_主日志不会被错误日志的模板抢走(tmp_path: Path) -> None:
    """回归：骨架的 `cosmos-*.log` glob 会命中 `cosmos-error-*.log`。

    两个文件 sink 前缀是包含关系时，主日志曾按 mtime 最新解析成错误日志文件，
    结果两条 sink 写进同一个文件。
    """
    files = setup_logging(
        _cfg(
            tmp_path,
            file_name="cosmos-{time:%Y%m%d-%H%M%S}.log",
            error_file_name="cosmos-error-{time:%Y%m%d-%H%M%S}.log",
        )
    )

    assert files.app != files.error
    assert "error" not in files.app.name
    assert files.app.is_file()
    assert files.error.is_file()


def test_session_path_排除兄弟模板命中的文件(tmp_path: Path) -> None:
    """回归：兄弟模板命中者必须先排除，不能只比 mtime 谁新（错误日志总是后建的）。"""
    import core.logger.sinks as sinks_module

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    app = log_dir / "cosmos-20261002-120000.log"
    error = log_dir / "cosmos-error-20261002-120000.log"
    _ = app.write_text("", encoding="utf-8")
    _ = error.write_text("", encoding="utf-8")
    # 错误日志更「新」，正是踩坑时的时序
    os.utime(app, (1_000_000, 1_000_000))
    os.utime(error, (2_000_000, 2_000_000))

    resolved = sinks_module._session_path(  # pyright: ignore[reportPrivateUsage]
        log_dir,
        "cosmos-{time:%Y%m%d-%H%M%S}.log",
        sibling="cosmos-error-{time:%Y%m%d-%H%M%S}.log",
    )

    assert resolved == app


def test_session_path_兄弟模板互相包含时退回不排除(tmp_path: Path) -> None:
    """两个模板写成同一个名字时，排除兄弟会一个不剩，此时退回按 mtime 取最新。"""
    import core.logger.sinks as sinks_module

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    only = log_dir / "same-20261002-120000.log"
    _ = only.write_text("", encoding="utf-8")

    resolved = sinks_module._session_path(  # pyright: ignore[reportPrivateUsage]
        log_dir,
        "same-{time:%Y%m%d-%H%M%S}.log",
        sibling="same-{time:%Y%m%d-%H%M%S}.log",
    )

    assert resolved == only


def test_桥接未注册的级别名时退回数字级别(tmp_path: Path) -> None:
    """回归：第三方库自定义的级别名 loguru 不认识，退回 `str(levelno)` 会被二次拒绝。"""
    files = setup_logging(_cfg(tmp_path))

    record = logging.LogRecord("probe", 25, "/tmp/probe.py", 7, "自定义级别", None, None)
    record.levelname = "NOTICE"

    InterceptHandler().emit(record)  # 不能抛错：loguru 只认数字级别
    logger.remove()

    assert "自定义级别" in files.app.read_text(encoding="utf-8")


def test_桥接日志的来源指向真正的调用点(tmp_path: Path) -> None:
    """回归：帧遍历必须从 emit 的调用者起步，否则来源算成 logging:handle。"""
    _ = setup_logging(_cfg(tmp_path))
    origins: list[str] = []

    def _capture(message: object) -> None:
        origins.append(str(message))

    _ = logger.add(_capture, level=0, format="{name}:{function}")

    def _caller() -> None:
        logging.getLogger("sqlalchemy.engine").info("来源检查")

    _caller()
    logger.remove()

    # loguru 会在格式化结果后补一个换行，比对前先去掉
    assert [origin.strip() for origin in origins] == [f"{__name__}:_caller"]
