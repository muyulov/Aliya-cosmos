"""时间工具：本机时区的统一兜底。

不依赖配置模型与服务容器，供 core 与 agent 各层直接复用。
业务时区仍以 `clock.tz` 为准；这里只处理「调用方没给时区」时的兜底，
避免各模块各写一份 `datetime.now().astimezone().tzinfo or UTC`。
"""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo


def local_timezone() -> tzinfo:
    """本机时区；系统没配时区时回退 UTC，避免返回 naive datetime。"""
    return datetime.now().astimezone().tzinfo or UTC


__all__ = ["local_timezone"]
