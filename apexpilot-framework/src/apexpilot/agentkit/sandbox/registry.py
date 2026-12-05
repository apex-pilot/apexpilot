"""沙箱注册表：名字 → 实现。宿主在这里注入 Docker / microVM。

职责只有「注册 + 解析」，不做生命周期、不做选择策略——「什么时候用哪个」
是宿主的策略，不是 SDK 的。多做一个函数，就多一个不能换的实现。

内置两项**惰性实例化**：真用到 ``subprocess`` 才付平台探测的代价（要起一个子进程），
不该在任何 import 或默认构造路径上白花几十毫秒。
"""

from __future__ import annotations

from typing import Callable

from .inprocess import InProcessSandbox
from .protocol import Sandbox, SandboxError
from .subprocess import SubprocessSandbox

__all__ = ("SandboxRegistry",)


class SandboxRegistry:
    """沙箱实现的名字表。

    :param with_builtins: 是否预装 ``inprocess`` 与 ``subprocess``。设 False 后
        只有宿主显式注册的实现可用——适合「只允许跑在容器里」这类部署。
    """

    __slots__ = ("_factories", "_instances")

    def __init__(self, *, with_builtins: bool = True) -> None:
        self._factories: dict[str, Callable[[], Sandbox]] = {}
        self._instances: dict[str, Sandbox] = {}
        if with_builtins:
            self._factories["inprocess"] = InProcessSandbox
            self._factories["subprocess"] = SubprocessSandbox

    def names(self) -> tuple[str, ...]:
        """已注册的名字（含内置与宿主注入的）。"""
        return tuple(sorted(set(self._factories) | set(self._instances)))

    def register(self, sandbox: Sandbox, *, override: bool = False) -> None:
        """注册一个宿主实现（Docker / microVM / 自定义）。

        :param override: 覆盖同名实现必须显式声明。静默覆写会让「谁最终生效」
            不可推断，而且这里被覆盖的往往是**隔离更强**的那个——方向反了。
        """
        name = getattr(sandbox, "name", None)
        if not isinstance(name, str) or not name.strip():
            raise SandboxError("注册沙箱时 name 必须是非空字符串")
        for method in ("capabilities", "execute"):
            if not callable(getattr(sandbox, method, None)):
                raise SandboxError(f"沙箱 {name!r} 缺少 {method}()，不符合 Sandbox 协议")

        if not override and name in self.names():
            raise SandboxError(
                f"沙箱 {name!r} 已存在（内置或先前注册）。确实要替换请传 override=True"
            )
        self._factories.pop(name, None)
        self._instances[name] = sandbox

    def resolve(self, name: str) -> Sandbox:
        """按名字取实现。未知名字抛 ``SandboxError``，不回退到默认。

        不回退的理由：写错名字时静默用上另一个沙箱，隔离强度可能相差一整级
        （容器 → 进程内），而调用方完全无感。
        """
        if name in self._instances:
            return self._instances[name]
        factory = self._factories.get(name)
        if factory is None:
            available = "、".join(self.names()) or "（无）"
            raise SandboxError(f"未知的沙箱 {name!r}（可用：{available}）")
        instance = factory()
        self._instances[name] = instance
        return instance
