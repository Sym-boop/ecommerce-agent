"""请求追踪：给每个请求一个 trace_id，贯穿日志与响应头。

**为什么需要**

现在出问题时只能靠时间去日志里猜「这条是哪个请求的」。有了 trace_id：

1. 响应头返回 `X-Request-ID`，前端/调用方可以把它贴进工单；
2. 日志每行带上同一个 id，一次 `grep` 就能把一次请求跨模块的行串起来
   （中间件 → 路由 → Agent → 依赖）；
3. 客户端可以传 `X-Request-ID` 进来做端到端串联（网关/前端生成）。

**为什么用 ContextVar 而不是参数**

调用链很深（路由 → pipeline → agent → 工具），一路加参数会污染所有签名。
ContextVar 在 asyncio 下按任务隔离，不需要显式传递。
注意：**线程池里不会自动继承**，所以在线程里要重新 set（本项目写审计也有同类问题，
见 audit.py 的 ContextVar 用法）。
"""
from __future__ import annotations

import uuid
from contextvars import ContextVar

_trace_id: ContextVar[str] = ContextVar("trace_id", default="")


def new_trace_id() -> str:
    """生成一个短 trace_id（12 位十六进制，够用且日志里不占宽度）。"""
    return uuid.uuid4().hex[:12]


def set_trace_id(value: str = "") -> str:
    """设置当前上下文的 trace_id；空值则新建。返回最终值。"""
    tid = (value or "").strip() or new_trace_id()
    _trace_id.set(tid)
    return tid


def current_trace_id() -> str:
    return _trace_id.get() or ""


def clear() -> None:
    _trace_id.set("")


__all__ = ["new_trace_id", "set_trace_id", "current_trace_id", "clear"]
