"""沙箱注册表：名字 → 实现。宿主在这里注入 Docker / microVM。

职责只有「注册 + 解析」，不做生命周期、不做选择策略——「什么时候用哪个」
是宿主的策略，不是 SDK 的。多做一个函数，就多一个不能换的实现。

内置两项**惰性实例化**：真用到 ``subprocess`` 才付平台探测的代价（要起一个子进程），
不该在任何 import 或默认构造路径上白花几十毫秒。
"""

from __future__ import annotations

from typing import Callable

from .inprocess import InProcessSandbox
from .protocol import Sandbox, SandboxError, SandboxProbe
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

    async def probe(self, name: str) -> SandboxProbe:
        """探测一个实现现在**到底能不能用**。

        做成返回值而不是异常：探测本身不该失败。未注册、没装后端、守护进程没起，
        都收敛成 ``available=False`` + ``code="sandbox_unavailable"``，
        并带上能力矩阵——"报错了"和"报了但能看出缺什么"是两种运维体验。
        """
        try:
            sandbox = self.resolve(name)
        except SandboxError as exc:
            return SandboxProbe(
                name=name,
                available=False,
                code="sandbox_unavailable",
                detail=str(exc),
            )
        return await self._probe_instance(name, sandbox)

    async def probe_candidate(self, sandbox: Sandbox) -> SandboxProbe:
        """探测一个**还没注册**的实现。

        管理端点的"候选后端"用它：想知道"这台机器能不能跑容器"，不该为了探测而
        真的把它注册进去——注册之后它就会出现在"可用实现"列表里，而宿主可能根本
        没打算启用容器。
        """
        return await self._probe_instance(getattr(sandbox, "name", "candidate"), sandbox)

    async def _probe_instance(self, name: str, sandbox: Sandbox) -> SandboxProbe:
        # 先找实例方法 probe（能带上自己的 docker_bin / runner 命令），
        # 再退回类方法 available（调用方显式传参时用），都没有就视为构造即可用
        checker = getattr(sandbox, "probe", None) or getattr(sandbox, "available", None)
        if not callable(checker):
            # 内置两项（进程内 / 子进程）构造即可用，没有额外前提
            return SandboxProbe(name=name, available=True, capabilities=sandbox.capabilities())
        try:
            ok, detail = await checker()
        except Exception as exc:  # noqa: BLE001 - 探测失败不该把调用方带崩
            return SandboxProbe(
                name=name,
                available=False,
                code="sandbox_unavailable",
                detail=f"探测失败：{type(exc).__name__}: {exc}",
                capabilities=sandbox.capabilities(),
            )
        if not ok:
            return SandboxProbe(
                name=name,
                available=False,
                code="sandbox_unavailable",
                detail=str(detail),
                capabilities=sandbox.capabilities(),
            )
        return SandboxProbe(
            name=name,
            available=True,
            detail=str(detail),
            capabilities=sandbox.capabilities(),
        )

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
