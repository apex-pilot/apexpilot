"""租约锁：带过期时间的互斥持有。

## 它是什么、不是什么

是**单进程内的租约表**：``key → (owner, lease_until)``，同属主可续租，过期可被抢占。

不是**分布式锁**。真正的分布式互斥要一个所有 worker 都看得见且支持原子 CAS 的
后端（Redis ``SET NX PX``、etcd lease、数据库唯一约束）。本类只给同一进程内的
调度器/巡检任务用，或作为分布式后端的**本地缓存层**（先本地判，再去后端确认）。

命名因此不用 ``DistributedLock``：那个名字会让人以为「多实例部署下已经安全了」，
而它恰恰不是——这是比功能缺失更危险的误解。

## 为什么需要租约而不是简单互斥

持有者可能崩掉。纯互斥锁一旦持有者消失就永久锁死，运维只能重启服务；租约到期
自动释放，另一个 worker 接管。代价是**可能出现双持有**：旧持有者只是卡住（GC /
IO hang）而不是死了，租约到期后它醒过来继续干活，此时新持有者也在跑。
所以用租约锁的任务必须**幂等**，或者每次干活前 ``renew`` 并在返回 False 时停手。

## 时间由调用方传

``now`` 是参数而不是内部 ``time.time()``：调度器的判定时间、测试的假时钟、
回放时的历史时间都要能注入。内部取时间会让「同一份事件序列跑出不同结果」，
这类问题在定时任务里极难复现。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

__all__ = (
    "Lease",
    "LeaseLock",
)


@dataclass
class Lease:
    """一条租约：锁键 + 属主 + 到期时间（epoch 秒）。"""

    key: str
    owner: str
    lease_until: float


class LeaseLock:
    """带租约的内存互斥表（单进程；多实例语义见模块 docstring）。"""

    __slots__ = ("_locks",)

    def __init__(self) -> None:
        self._locks: dict[str, Lease] = {}

    def acquire(self, key: str, owner: str, lease_sec: float, now: float) -> bool:
        """尝试获取：不存在 / 已过期 / 同属主续期 → 成功，否则失败。"""
        cur = self._locks.get(key)
        if cur is None or cur.lease_until <= now or cur.owner == owner:
            self._locks[key] = Lease(key=key, owner=owner, lease_until=now + lease_sec)
            return True
        return False

    def renew(self, key: str, owner: str, lease_sec: float, now: float) -> bool:
        """续租：仅当前属主、且租约未过期时可续。"""
        cur = self._locks.get(key)
        if cur is None or cur.owner != owner or cur.lease_until <= now:
            return False
        cur.lease_until = now + lease_sec
        return True

    def release(self, key: str, owner: str) -> bool:
        """释放：仅当前属主可释放。"""
        cur = self._locks.get(key)
        if cur is None or cur.owner != owner:
            return False
        del self._locks[key]
        return True

    def is_held(self, key: str, now: float) -> bool:
        """当前是否有未过期的持有者。"""
        cur = self._locks.get(key)
        return cur is not None and cur.lease_until > now

    def owner_of(self, key: str) -> Optional[str]:
        cur = self._locks.get(key)
        return cur.owner if cur else None

    def ttl(self, key: str, now: float) -> float:
        """剩余租约秒数；未持有返回 0。"""
        cur = self._locks.get(key)
        if cur is None:
            return 0.0
        return max(0.0, cur.lease_until - now)

    def purge_expired(self, now: float) -> int:
        """清掉已过期条目，返回清理数量（长跑进程定期调用，避免表无限增长）。"""
        expired = [k for k, v in self._locks.items() if v.lease_until <= now]
        for k in expired:
            del self._locks[k]
        return len(expired)

    def __repr__(self) -> str:
        return f"LeaseLock(held={len(self._locks)})"
