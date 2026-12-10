"""执行期运行时上下文：**这次运行**才成立的外部依赖。

## 为什么需要它，而不是塞进 state

图状态里的东西要过检查点：state 会被序列化、被重放、被按 thread 恢复。而有些
依赖天然不可序列化也不该持久化——数据库连接、模型客户端、当前请求的会话对象、
取消句柄。把它们放进 state，第一次落检查点就会失败；即便能序列化，恢复出来的
也会是一个**上一条进程**的连接对象。

`NodeSpec.config` 也不合适：那份配置是**构造期**定型的（同一张图的所有运行共用），
而 ``session_id`` / ``ai_manager`` 这类是**每次运行**不同的。

所以分成三层，各管一件事：

| 层 | 谁给的 | 何时定 | 进检查点吗 |
|---|---|---|---|
| state | 调用方 ``run(state)`` | 每次运行 | 是 |
| ``NodeSpec.config`` | 图定义 | 构造期 | 是 |
| **runtime** | 调用方 ``run(runtime=...)`` | 每次运行 | **否** |

## 为什么用 ContextVar 而不是往节点签名加参数

节点签名是业务定的（本项目是 ``(config, state)``），「这次运行带着哪些外部依赖」
是执行环境事实，不是节点自己的输入。加参数要改所有节点、所有工具的签名，
而它们绝大多数并不关心 runtime。同 :func:`~.events.emit` 的理由。

## 与 event sink 的区别

两者都是 contextvar，但生命周期不同：

- sink 决定「事件往哪发」，可缺省（没有就丢弃）；
- runtime 决定「节点凭什么干活」，缺省即空映射——节点取值时自己决定缺了怎么办
  （通常应当报错，而不是静默用默认值蒙混过去）。

子图**继承**父图的 runtime：一次运行只有一个执行环境，进子图不换环境。
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Iterator, Mapping

__all__ = (
    "current_runtime",
    "reset_runtime_scope",
    "runtime_get",
    "runtime_scope",
    "set_runtime_scope",
)

#: 当前运行的运行时上下文。引擎在 ``run()`` 期间设置。
_current_runtime: contextvars.ContextVar[Mapping[str, Any]] = contextvars.ContextVar(
    "apexpilot_engine_runtime", default={}
)


def current_runtime() -> Mapping[str, Any]:
    """当前运行的运行时上下文；不在运行上下文中时返回空映射。"""
    return _current_runtime.get()


def runtime_get(key: str, default: Any = None) -> Any:
    """取运行时上下文里的一个键。

    等价于 ``current_runtime().get(key, default)``，只是省掉一次临时变量——
    节点里通常只用一两个键，写起来短一些。
    """
    return _current_runtime.get().get(key, default)


def set_runtime_scope(runtime: Mapping[str, Any] | None) -> contextvars.Token:
    """把 runtime 放进当前上下文（引擎内部用）。返回 token 供 reset。"""
    return _current_runtime.set(dict(runtime or {}))


def reset_runtime_scope(token: contextvars.Token) -> None:
    _current_runtime.reset(token)


@contextmanager
def runtime_scope(runtime: Mapping[str, Any] | None) -> Iterator[None]:
    """把一段执行包在 runtime 作用域内。

    引擎的 ``run()`` / ``resume()`` 用它；宿主自己跑循环（不经引擎）时也可以用它，
    这样循环里的节点同样能 ``runtime_get(...)``。
    """
    token = set_runtime_scope(runtime)
    try:
        yield
    finally:
        reset_runtime_scope(token)
