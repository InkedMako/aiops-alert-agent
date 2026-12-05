"""trace_id 上下文：让一次告警进来产生的所有记录共用同一个 id。

设计文档 6.8 要求 trace_id "贯穿队列消息、模型调用、工具调用、执行、验证"。
用法是"端点开头设一次，其余地方读"：

    set_trace_id(x_trace_id or new_trace_id())
    ...
    log.info("diagnosis_ok", trace_id=current_trace_id())

FastAPI 的 ``BackgroundTasks`` 在同一个请求的协程链里执行，所以 contextvar 能透传到
后台诊断任务；换成 arq 之后要显式把 trace_id 放进任务参数（worker 是另一个进程，
contextvar 不会跟过去）。
"""

from __future__ import annotations

import uuid
from contextvars import ContextVar
from typing import Final

_trace_id: Final[ContextVar[str]] = ContextVar("trace_id", default="")

#: 没有 trace 时的占位值：库里的非空列不接受空串，统一写成 unknown
UNKNOWN: Final[str] = "unknown"


def new_trace_id() -> str:
    """生成一个新的 trace id（32 位十六进制，不带连字符，方便塞进日志字段）。"""
    return uuid.uuid4().hex


def set_trace_id(value: str) -> None:
    _trace_id.set(value or "")


def current_trace_id(default: str = UNKNOWN) -> str:
    """取当前 trace id；没有就返回 ``default``（默认 "unknown"，保证库里不为空）。"""
    return _trace_id.get() or default
