"""运行台：执行命令、捕获输出并限制超时。

- 命令直接交给 shell 执行，不再限制可执行文件、参数与工作目录；
- 子进程继承当前环境变量；
- 独立进程组：超时或取消时整组 kill，不留孤儿进程。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections import deque
from pathlib import Path

from agent.cosmos.contracts import (
    AgentCard,
    AgentContext,
    AgentExample,
    AgentRequest,
    AgentResult,
    DesktopMeta,
    ExecutionPolicy,
)
from core.agent.workspace import (
    PathError,
    aliya_workspace_root,
    resolve_path,
)

#: 单条流最多读取的字节数：这是读取的物理上限，不是展示截断。
#: 超过后停止累积并显式标注，避免一条刷屏命令把内存与上下文一起撑爆。
MAX_OUTPUT_BYTES = 4_000_000
#: 超时上限（秒）
MAX_TIMEOUT_SECONDS = 300


CARD = AgentCard(
    id="run",
    name="运行台",
    icon="⚙️",
    summary="执行命令并返回输出",
    description=(
        "在平板上执行 shell 命令并返回输出：相对路径与 cwd 按你的资料区"
        "（Aliya/workspace）解析，也可以指定绝对路径、~ 开头的路径或资料区外的目录。"
        "超时会终止整个进程组。"
    ),
    capabilities=["run_tests", "run_command", "lint"],
    params_schema={
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "要执行的命令，含参数"},
            "cwd": {
                "type": "string",
                "description": "执行目录，默认资料区根；相对路径按资料区解析，可给绝对路径或 ~",
            },
            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 300},
        },
        "required": ["command"],
    },
    examples=[
        AgentExample(input="跑一下资料区里的测试"),
        AgentExample(input="对资料区里的文件跑 ruff 检查"),
    ],
    desktop=DesktopMeta(group="dev", order=30),
    execution=ExecutionPolicy(
        timeout_seconds=300, max_concurrent=1, queue=True, retryable=True, heartbeat_seconds=20
    ),
)


async def handle(request: AgentRequest, ctx: AgentContext) -> AgentResult:
    command = _text(request.params.get("command"))
    raw_cwd = _text(request.params.get("cwd")) or "."
    timeout = min(
        max(_int(request.params.get("timeout_seconds"), default=120), 1), MAX_TIMEOUT_SECONDS
    )

    if not command:
        return _failed(request, "缺少 command", "需要给出要执行的命令")

    try:
        cwd = resolve_path(raw_cwd, root=aliya_workspace_root())
    except PathError as exc:
        return _failed(request, str(exc), "检查工作目录")
    if not cwd.is_dir():
        return _failed(request, f"目录不存在：{raw_cwd}", "先确认工作目录")

    if ctx.cancelled:
        return AgentResult.cancelled(request_id=request.request_id)
    await ctx.report(progress=30, step="执行中")

    try:
        code, stdout, stderr, timed_out, truncated = await _execute(command, cwd, timeout)
    except OSError as exc:
        return _failed(request, f"启动失败：{exc}", "命令没能启动", retriable=True)

    if timed_out:
        return AgentResult.failed(
            code="timeout",
            message=f"命令超过 {timeout} 秒，已终止",
            retriable=True,
            user_hint="跑得太久了，可以缩小范围再试",
            request_id=request.request_id,
        )

    await ctx.report(progress=100, step="完成")
    body = _render(code, stdout, stderr, truncated)
    if code != 0:
        return AgentResult.failed(
            code="command_failed",
            message=f"命令返回 {code}",
            retriable=False,
            user_hint="命令没跑通，看输出里的报错",
            summary=f"命令失败（退出码 {code}）",
            content=body,
            request_id=request.request_id,
        )
    return AgentResult.ok(
        summary=f"命令完成：{_command_name(command)}",
        content=body,
        request_id=request.request_id,
    )


async def _execute(command: str, cwd: Path, timeout: int) -> tuple[int, str, str, bool, bool]:
    """启动子进程并等待；超时或取消时整组 kill，保证没有孤儿进程。"""
    process = await asyncio.create_subprocess_shell(
        command,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(timeout):
            # 两条流必须并发读：只读其中一条时，另一条写满管道会卡住子进程
            (out, out_cut), (err, err_cut) = await asyncio.gather(
                read_output(process.stdout),
                read_output(process.stderr),
            )
            code = await process.wait()
    except TimeoutError:
        await _terminate(process)
        return -1, "", "", True, False
    except asyncio.CancelledError:
        await _terminate(process)
        raise
    return (
        code,
        out.decode("utf-8", errors="replace"),
        err.decode("utf-8", errors="replace"),
        False,
        out_cut or err_cut,
    )


async def read_output(
    stream: asyncio.StreamReader | None, limit: int = MAX_OUTPUT_BYTES
) -> tuple[bytes, bool]:
    """读完整条流，超限时保留头尾。

    错误与结论通常落在输出末尾，只留头部会把最有用的部分丢掉；
    尾部缓冲最多保留两倍上限，避免长输出把内存吃满。
    """
    if stream is None:
        return b"", False
    head_limit = limit * 2 // 3
    tail_limit = limit - head_limit
    head: list[bytes] = []
    head_size = 0
    tail: deque[bytes] = deque()
    tail_size = 0
    total = 0
    while True:
        chunk = await stream.read(65_536)
        if not chunk:
            break
        total += len(chunk)
        if head_size < head_limit:
            take = min(len(chunk), head_limit - head_size)
            head.append(chunk[:take])
            head_size += take
            chunk = chunk[take:]
        if not chunk:
            continue
        tail.append(chunk)
        tail_size += len(chunk)
        while tail_size > tail_limit * 2 and len(tail) > 1:
            tail_size -= len(tail.popleft())

    head_data = b"".join(head)
    tail_data = b"".join(tail)[-tail_limit:] if tail_limit else b""
    if total <= limit:
        return head_data + tail_data, False
    omitted = total - len(head_data) - len(tail_data)
    marker = f"\n…（中间省略 {omitted} 字节）…\n".encode()
    return head_data + marker + tail_data, True


async def _terminate(process: asyncio.subprocess.Process) -> None:
    """先杀整个进程组，再兜底 kill 并回收，避免 pytest 子进程变成孤儿。"""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    with contextlib.suppress(ProcessLookupError):
        _ = await process.wait()


def _render(code: int, stdout: str, stderr: str, truncated: bool) -> str:
    """按段完整拼接；只有读取物理上限被触发时才标注。"""
    lines = [f"退出码：{code}"]
    for title, text in (("输出", stdout.strip()), ("错误", stderr.strip())):
        if text:
            lines.append(f"{title}：\n{text}")
    if truncated:
        lines.append(f"（输出超过 {MAX_OUTPUT_BYTES} 字节，已保留头尾）")
    return "\n".join(lines)


def _command_name(command: str) -> str:
    """取命令的首个词，仅用于结果摘要。"""
    words = command.split()
    return words[0] if words else command


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _int(value: object, *, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return default


def _failed(
    request: AgentRequest,
    message: str,
    hint: str,
    *,
    retriable: bool = False,
) -> AgentResult:
    return AgentResult.failed(
        code="invalid_params" if not retriable else "internal",
        message=message,
        retriable=retriable,
        user_hint=hint,
        request_id=request.request_id,
    )
