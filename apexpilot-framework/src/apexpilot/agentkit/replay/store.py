"""tape 的存储。

两个实现，对应两个真实场景：

- :class:`MemoryTapeStore`：进程内，给测试用。用完就没了，不会意外落盘。
- :class:`FileTapeStore`：单文件 JSON，**可以提交进版本库**当回归基准。

文件格式刻意保持「按 key 排序、一层平铺」：tape 是要进 git 的，diff 可读才有人看。
嵌套目录或随机顺序会让每次重录变成一个巨大的 diff，然后就没人 review 它了。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Protocol, runtime_checkable

from .models import TAPE_SCHEMA_VERSION, TapeEntry

__all__ = ("FileTapeStore", "MemoryTapeStore", "TapeStore")


@runtime_checkable
class TapeStore(Protocol):
    """tape 存储协议。宿主可以换成数据库 / 对象存储。"""

    def get(self, key: str) -> TapeEntry | None: ...

    def put(self, entry: TapeEntry) -> None: ...

    def keys(self) -> tuple[str, ...]: ...

    def __len__(self) -> int: ...


class MemoryTapeStore:
    """进程内存储。"""

    __slots__ = ("_entries", "_lock")

    def __init__(self) -> None:
        self._entries: dict[str, TapeEntry] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> TapeEntry | None:
        with self._lock:
            return self._entries.get(key)

    def put(self, entry: TapeEntry) -> None:
        with self._lock:
            self._entries[entry.key] = entry

    def keys(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._entries))

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class FileTapeStore:
    """单文件 JSON 存储。懒加载：构造时不碰磁盘。

    写入是「改内存 + 全量落盘」：tape 文件是测试固件，通常是几十到几百条，全量写简单
    可靠；换成增量写就要处理半途崩溃留下的半行 JSON——那种文件既读不出来又很难人工修。
    """

    __slots__ = ("_entries", "_lock", "_path")

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._entries: dict[str, TapeEntry] | None = None

    @property
    def path(self) -> Path:
        return self._path

    def _loaded(self) -> dict[str, TapeEntry]:
        if self._entries is not None:
            return self._entries
        if not self._path.exists():
            self._entries = {}
            return self._entries
        raw = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"{self._path} 不是合法的 tape 文件（根节点应为对象）")
        version = raw.get("schema_version")
        if version != TAPE_SCHEMA_VERSION:
            raise ValueError(
                f"{self._path} 的 schema_version={version!r}，当前支持 {TAPE_SCHEMA_VERSION}"
            )
        tapes = raw.get("tapes")
        if not isinstance(tapes, dict):
            raise ValueError(f"{self._path} 缺少 tapes 段（应为 {{key: entry}}）")
        self._entries = {
            str(key): TapeEntry.from_dict(value) for key, value in tapes.items()
        }
        return self._entries

    def get(self, key: str) -> TapeEntry | None:
        with self._lock:
            return self._loaded().get(key)

    def put(self, entry: TapeEntry) -> None:
        with self._lock:
            entries = self._loaded()
            entries[entry.key] = entry
            self._flush(entries)

    def keys(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._loaded()))

    def __len__(self) -> int:
        with self._lock:
            return len(self._loaded())

    def _flush(self, entries: dict[str, TapeEntry]) -> None:
        payload = {
            "schema_version": TAPE_SCHEMA_VERSION,
            "tapes": {key: entries[key].to_dict() for key in sorted(entries)},
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # sort_keys + indent：tape 进版本库，diff 必须可读
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        self._path.write_text(text + "\n", encoding="utf-8")
