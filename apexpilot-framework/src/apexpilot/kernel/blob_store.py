"""有界磁盘 KV：内容寻址、LRU、TTL、原子写、启动重建索引。

## 它解决什么

把**大块内容**（工具返回值、抓取正文、快照）落到磁盘，只把「一个短 ID」留在
上下文里，需要时凭 ID 取回。三条硬约束在任何宿主里都一样：

1. **可回取**——进程重启后，历史消息里遗留的 ID 仍要能取回，否则引用悬空，
   调用方拿到 ``None``。所以必须落盘，不能只放内存。
2. **有界**——长期运行不能无限长。容量上限（LRU 淘汰）+ TTL 过期。
3. **内容寻址**——同一份内容永远得到同一个 ID。这条不是洁癖：内容寻址让
   「同一段历史每轮重新外置」得到稳定引用，前缀缓存才能在轮次之间继承；
   换成自增序号，每轮算出的 ID 都变，引用块随之抖动，缓存从第一个外置点起全废。

## 为什么 ID 是十进制而不是 hex

ID 会出现在**每一条**引用文本里、随 prompt 每轮发送。hex 串会被 tokenizer
逐字符切碎（hex16 ≈ 11 token/条），十进制数字串约 6 token/条。默认 ``decimal``
就是为这个：拿 40 bit 换一半的引用开销。碰撞概率在「容量 1000 条」量级约
4.5e-7，可接受；容量真的很大时把 ``id_digits`` 调大（每加 3 位多 10 bit）。

## 与 ``kernel.storage`` / ``agentkit.cache`` 的分工

- ``kernel.storage`` 是**对象存储协议**（S3/COS/本地目录），讲究 key 语义与元信息；
- ``agentkit.cache`` 是**缓存**，过期即弃、丢了可重算；
- 本模块是**账本式落盘**：丢了就是数据丢失（调用方已经拿不到原文了），
  所以有原子写、有索引重建、有 LRU+TTL 双约束。

## 线程安全

所有公开方法走同一把 ``RLock``：调用点常在 ``asyncio.to_thread`` 里，会和事件
循环线程并发进来。锁是实例级的，跨实例不共享。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional

__all__ = ("BoundedBlobStore",)

logger = logging.getLogger(__name__)


class BoundedBlobStore:
    """按内容寻址的 JSON 落盘库。

    :param root: 存储目录（不存在会自动建）。
    :param max_entries: 条目上限（``None``/``<=0`` 表示不限制）。
    :param ttl_seconds: 条目存活秒数（``None``/``<=0`` 表示不过期）。
    :param key_prefix: ID 前缀，``result_`` → ``result_000000123456``。
    :param id_digits: 十进制 ID 的位数（越大越不易碰撞、越费 token）。
    :param id_mode: ``"decimal"``（默认，省 token）或 ``"hex"``（省位数、费 token）。
    :param serializer: 内容 → 文本；默认 JSON（不可序列化退化为 ``str``）。
    :param clock: 取当前时间，测试注入用。
    """

    def __init__(
        self,
        root: str,
        *,
        max_entries: Optional[int] = None,
        ttl_seconds: Optional[int] = None,
        key_prefix: str = "blob_",
        id_digits: int = 12,
        id_mode: str = "decimal",
        serializer: Optional[Callable[[Any], str]] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if not root or not str(root).strip():
            raise ValueError("BoundedBlobStore 需要存储目录")
        if id_mode not in ("decimal", "hex"):
            raise ValueError(f"id_mode 只能是 decimal/hex，当前 {id_mode!r}")
        if id_digits < 4:
            raise ValueError("id_digits 至少 4 位（再短碰撞概率不可接受）")
        self._root = str(root)
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._key_prefix = key_prefix
        self._id_digits = int(id_digits)
        self._id_mode = id_mode
        self._serializer = serializer or _json_payload
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._index: "OrderedDict[str, float]" = OrderedDict()  # id -> 最近使用时刻
        self._sequence = 0  # 见过的最大数字后缀（兼容既有的自增式旧 ID）
        self._loaded = False

    # ── 基本信息 ──

    @property
    def root(self) -> str:
        return self._root

    @property
    def sequence(self) -> int:
        """见过的最大数字后缀（旧的自增 ID 形态；仅用于观测/兼容）。"""
        with self._lock:
            self._ensure_loaded()
            return self._sequence

    # ── 写 / 读 ──

    def put(self, value: Any) -> str:
        """存储一份内容并返回 ID（同一内容 → 同一 ID）。写盘失败不抛，只记日志。"""
        with self._lock:
            self._ensure_loaded()
            payload = self._serializer(value)
            key = self._id_for(payload)
            path = self._path(key)
            now = self._clock()
            if key in self._index and os.path.exists(path):
                # 已存在：只刷新 LRU 与 TTL 起点，不重复落盘
                self._index[key] = now
                self._index.move_to_end(key)
                return key
            try:
                self._write(key, payload)
            except OSError as exc:  # noqa: BLE001 - 落盘失败不该中断主流程
                logger.warning("[BlobStore] 写入失败 %s: %s", key, exc)
            self._index[key] = now
            self._index.move_to_end(key)
            self._evict_if_needed()
            return key

    def get(self, key: str) -> Optional[Any]:
        """按 ID 取回内容；不存在 / 已过期 / 读坏都返回 ``None``。命中会刷新 LRU。"""
        if not key:
            return None
        with self._lock:
            self._ensure_loaded()
            path = self._path(key)
            seen_at = self._index.get(key)
            if seen_at is None and not os.path.exists(path):
                return None
            if seen_at is not None and self._is_expired(seen_at):
                self._delete(key)
                return None
            if not os.path.exists(path):
                # 索引残留但文件没了（被外部清理）→ 顺手修正索引
                self._index.pop(key, None)
                return None
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    value = json.loads(handle.read())
            except (OSError, ValueError) as exc:  # noqa: BLE001
                logger.warning("[BlobStore] 读取失败 %s: %s", key, exc)
                return None
            if key in self._index:
                self._index.move_to_end(key)
            return value

    def has(self, key: str) -> bool:
        """ID 是否存在且未过期。"""
        return self.get(key) is not None

    # ── 维护 ──

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            self._ensure_loaded()
            return {
                "entries": len(self._index),
                "max_entries": self.max_entries,
                "ttl_seconds": self.ttl_seconds,
                "root": self._root,
            }

    def clear(self) -> None:
        """删掉目录下所有本库文件并重置索引。"""
        with self._lock:
            root = self._root
            if os.path.isdir(root):
                try:
                    names = os.listdir(root)
                except OSError:
                    names = []
                for name in names:
                    if name.endswith(".json") or name.endswith(".json.tmp"):
                        try:
                            os.remove(os.path.join(root, name))
                        except OSError:
                            pass
            self._index.clear()
            self._sequence = 0
            self._loaded = True  # 已确认为空，不必再扫

    # ── 内部 ──

    def _path(self, key: str) -> str:
        return os.path.join(self._root, f"{key}.json")

    def _id_for(self, payload: str) -> str:
        digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
        if self._id_mode == "hex":
            return f"{self._key_prefix}{digest[: self._id_digits]}"
        value = int(digest[:16], 16) % (10**self._id_digits)
        return f"{self._key_prefix}{value:0{self._id_digits}d}"

    def _ensure_loaded(self) -> None:
        """首次访问扫目录重建索引（按 mtime 升序，让 LRU 顺序跨重启成立）。"""
        if self._loaded:
            return
        self._loaded = True
        if not os.path.isdir(self._root):
            return
        try:
            names = os.listdir(self._root)
        except OSError as exc:  # noqa: BLE001
            logger.warning("[BlobStore] 读取目录失败: %s", exc)
            return
        for name in names:
            if not name.endswith(".json"):
                continue
            key = name[: -len(".json")]
            try:
                mtime = os.path.getmtime(os.path.join(self._root, name))
            except OSError:
                continue
            self._index[key] = mtime
            suffix = key[len(self._key_prefix):] if key.startswith(self._key_prefix) else ""
            if suffix.isdigit():
                self._sequence = max(self._sequence, int(suffix))
        self._index = OrderedDict(sorted(self._index.items(), key=lambda kv: kv[1]))
        self._purge_expired()

    def _write(self, key: str, payload: str) -> None:
        os.makedirs(self._root, exist_ok=True)
        path = self._path(key)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp, path)  # 原子替换：读到半截文件比读不到更难查

    def _is_expired(self, seen_at: float) -> bool:
        if not self.ttl_seconds or self.ttl_seconds <= 0:
            return False
        return (self._clock() - seen_at) > self.ttl_seconds

    def _delete(self, key: str) -> None:
        self._index.pop(key, None)
        try:
            os.remove(self._path(key))
        except OSError:
            pass

    def _evict_if_needed(self) -> None:
        if not self.max_entries or self.max_entries <= 0:
            return
        while len(self._index) > self.max_entries:
            oldest, _ = self._index.popitem(last=False)
            try:
                os.remove(self._path(oldest))
            except OSError:
                pass
            logger.debug("[BlobStore] LRU 淘汰: %s", oldest)

    def _purge_expired(self) -> None:
        if not self.ttl_seconds or self.ttl_seconds <= 0:
            return
        now = self._clock()
        expired = [
            key for key, seen_at in self._index.items() if (now - seen_at) > self.ttl_seconds
        ]
        for key in expired:
            self._delete(key)

    def __repr__(self) -> str:
        return f"BoundedBlobStore(root={self._root!r}, max_entries={self.max_entries})"


def _json_payload(value: Any) -> str:
    """默认序列化：JSON；不可序列化时退化为 ``str``（保持可读、可回取）。"""
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return json.dumps(str(value), ensure_ascii=False)
