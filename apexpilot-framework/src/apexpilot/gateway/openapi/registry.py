"""OpenAPI 注册表：有哪些接口被登记为对外接口、各自第几版、谁改过。

三个设计判断：

1. **注册表是显式的**。没有登记的 ``Route`` 不会凭空出现在文档里——
   公开文档等于对外承诺，不该由「顺手加了个路由」决定；
2. **变更要有版本与审计**。外部集成方按文档写代码，文档静默变化比报错更贵；
3. **重复注册必须显式覆盖**。与工具命名空间同理：静默覆写让「谁最终生效」
   不可推断，而这里被覆盖掉的往往是已经发布给外部的那一版。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable, Sequence
from typing import Any

from ...kernel.errors import ApexPilotError
from .models import ChangeEntry, OpenAPIInfo, OperationRecord, OperationSpec

__all__ = (
    "OpenAPIConflictError",
    "OpenAPIError",
    "OpenAPINotFoundError",
    "OpenAPIRegistry",
)


class OpenAPIError(ApexPilotError):
    """OpenAPI 相关的失败。``str(exc)`` 形如 ``openapi_xxx: 说明``。"""

    code = "openapi"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class OpenAPIConflictError(OpenAPIError):
    """同一 ``方法 + 路径`` 重复注册，且没有声明覆盖。"""

    code = "openapi_conflict"


class OpenAPINotFoundError(OpenAPIError):
    """注销/更新一个不存在的接口。"""

    code = "openapi_not_found"


class OpenAPIRegistry:
    """接口描述的名字表。键是 ``(METHOD, /path)``。

    线程安全：注册可能在启动期由多个模块并发完成（模块各自声明自己的接口），
    而生成文档发生在请求里。没有锁的话，「生成到一半有人注册」会得到
    一份字段缺失的文档——它看起来完全正常。
    """

    __slots__ = ("_changes", "_clock", "_info", "_lock", "_ops", "_version")

    def __init__(self, info: OpenAPIInfo | None = None, *, clock=None) -> None:  # type: ignore[no-untyped-def]
        self._info = info if info is not None else OpenAPIInfo()
        self._ops: dict[tuple[str, str], OperationRecord] = {}
        self._changes: list[ChangeEntry] = []
        self._version = 0
        self._lock = threading.Lock()
        #: 注入时钟只为让审计时间在测试里可断言。
        self._clock = clock

    # ------------------------------------------------------------------ 属性
    @property
    def info(self) -> OpenAPIInfo:
        return self._info

    @property
    def version(self) -> int:
        """文档版本号。每次注册/更新/注销 +1，外部方据此判断要不要重新拉文档。"""
        with self._lock:
            return self._version

    # ------------------------------------------------------------------ 写
    def register(self, spec: OperationSpec, *, override: bool = False) -> OperationRecord:
        """登记一个接口。已存在时必须 ``override=True``。"""
        with self._lock:
            exists = spec.key in self._ops
            if exists and not override:
                raise OpenAPIConflictError(
                    f"{spec.method} {spec.path} 已注册（第 {self._ops[spec.key].version} 版）。"
                    "确实要替换请传 override=True"
                )
            self._version += 1
            record = OperationRecord(
                spec=spec, version=self._version, registered_at=self._now()
            )
            self._ops[spec.key] = record
            self._changes.append(
                ChangeEntry(
                    action="update" if exists else "register",
                    method=spec.method,
                    path=spec.path,
                    version=self._version,
                    at=record.registered_at,
                )
            )
            return record

    def update(self, spec: OperationSpec) -> OperationRecord:
        """更新一个**已登记**的接口。不存在时报错而不是顺手新建：
        「更新」把自己变成「新建」时，拼错的路径会静默多出一个接口。"""
        with self._lock:
            if spec.key not in self._ops:
                raise OpenAPINotFoundError(f"{spec.method} {spec.path} 尚未注册，无法更新")
        return self.register(spec, override=True)

    def unregister(self, method: str, path: str) -> bool:
        """注销接口。返回是否有东西被删掉。"""
        key = ((method or "").strip().upper(), path)
        with self._lock:
            if key not in self._ops:
                return False
            del self._ops[key]
            self._version += 1
            self._changes.append(
                ChangeEntry(
                    action="unregister",
                    method=key[0],
                    path=key[1],
                    version=self._version,
                    at=self._now(),
                )
            )
            return True

    # ------------------------------------------------------------------ 读
    def get(self, method: str, path: str) -> OperationRecord | None:
        with self._lock:
            return self._ops.get(((method or "").strip().upper(), path))

    def list(
        self, *, tag: str | None = None, method: str | None = None
    ) -> tuple[OperationRecord, ...]:
        """按路径、方法排序返回。稳定顺序让文档 diff 可读。"""
        with self._lock:
            records = list(self._ops.values())
        if tag is not None:
            records = [item for item in records if tag in item.spec.tags]
        if method is not None:
            wanted = method.strip().upper()
            records = [item for item in records if item.spec.method == wanted]
        return tuple(sorted(records, key=lambda item: (item.spec.path, item.spec.method)))

    def tags(self) -> tuple[str, ...]:
        with self._lock:
            names = {tag for record in self._ops.values() for tag in record.spec.tags}
        return tuple(sorted(names))

    def changes(self, limit: int = 50) -> tuple[ChangeEntry, ...]:
        """最近的变更，新的在前。"""
        with self._lock:
            entries = list(self._changes)
        return tuple(reversed(entries[-limit:])) if limit > 0 else ()

    def __len__(self) -> int:
        with self._lock:
            return len(self._ops)

    # ------------------------------------------------------------------ 覆盖度
    def catalog(self, routes: Iterable[Any] = ()) -> dict[str, Any]:
        """文档与真实路由的对照表。

        这是「管理方案」的核心：它同时回答三个问题——

        - 哪些接口登记了（``registered``）；
        - 哪些**真实路由没写文档**（``undocumented``，外部方看不到它）；
        - 哪些**文档指向的路由不存在**（``dangling``，文档比实现旧）。
        """
        actual = _normalize_routes(routes)
        with self._lock:
            documented = set(self._ops)
        dangling = sorted(f"{method} {path}" for method, path in documented - actual)
        undocumented = sorted(f"{method} {path}" for method, path in actual - documented)
        return {
            "version": self.version,
            "registered": len(documented),
            "routes": len(actual),
            "undocumented": undocumented,
            "dangling": dangling,
        }

    def _now(self) -> str:
        if self._clock is not None:
            return str(self._clock())
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _normalize_routes(routes: Iterable[Any]) -> set[tuple[str, str]]:
    """把「Route 对象 / (method, path) 元组」统一成键集合。"""
    out: set[tuple[str, str]] = set()
    for item in routes:
        if isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
            method, path = item[0], item[1]
        else:
            method = getattr(item, "method", None)
            path = getattr(item, "path", None)
        if not method or not path:
            continue
        out.add((str(method).strip().upper(), str(path)))
    return out
