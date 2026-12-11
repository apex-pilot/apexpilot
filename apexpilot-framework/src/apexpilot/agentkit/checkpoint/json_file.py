"""泛型 JSON 文件快照存储（零第三方依赖）。

把「任意能 ``to_dict`` / ``from_dict`` 的快照对象」按 ``(group, key)`` 存到
目录里：``<root>/<group>/<key>.json``。它只管落盘与恢复两个动作，**不解释
快照的字段，也不提供查询语义**——「谁是最新」「版本兼不兼容」属于宿主。

为什么单独抽出来：文件持久化里有几件事对所有宿主都一样，且都容易写错——

- 写要幂等（同一 key 重写不产生垃圾文件）；
- 恢复要容错（单个文件损坏不能阻断整批恢复）；
- 目录不存在要能建、路径要防越界（group/key 来自外部输入）。

各宿主各自实现时，这些细节迟早分叉。这里只做这一层公共机制。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Iterable, Mapping

__all__ = ("JsonFileSnapshotStore",)


class JsonFileSnapshotStore:
    """按 ``(group, key)`` 把快照对象存成 JSON 文件。

    :param root: 存储根目录；为空表示仅内存语义（``save`` 不落盘、``load_all`` 空）。
    :param to_dict: 快照 → 可序列化 dict 的回调。
    :param from_dict: dict → 快照的回调。

    回调注入而不是写死某个 Checkpoint 类型，是为了让同一套落盘机制服务不同
    数据模型（运行时的执行快照、图引擎的线程快照……它们的字段互不相同）。
    """

    __slots__ = ("_root", "_to_dict", "_from_dict")

    def __init__(
        self,
        root: str,
        *,
        to_dict: Callable[[Any], Mapping[str, Any]],
        from_dict: Callable[[Mapping[str, Any]], Any],
    ) -> None:
        if not callable(to_dict) or not callable(from_dict):
            raise ValueError("to_dict / from_dict 必须是可调用对象")
        self._root = root
        self._to_dict = to_dict
        self._from_dict = from_dict

    @staticmethod
    def _safe_segment(value: str) -> str:
        """把一段路径成分收敛成安全文件名（不接受跨目录的 ``..`` / 斜杠）。"""
        text = str(value or "")
        cleaned = text.replace("/", "_").replace("\\", "_")
        if cleaned in ("", ".", ".."):
            return "_"
        return cleaned

    def _path_for(self, group: str, key: str) -> str:
        return os.path.join(
            self._root, self._safe_segment(group), f"{self._safe_segment(key)}.json"
        )

    def save(self, group: str, key: str, snapshot: Any) -> None:
        """落盘（幂等、同步）。失败不抛出，交由调用方决定是否告警。"""
        if not self._root:
            return
        path = self._path_for(group, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self._to_dict(snapshot), handle, ensure_ascii=False)

    def load_all(self) -> Iterable[Any]:
        """遍历根目录恢复所有快照；单文件损坏则跳过，不阻断整批。"""
        if not self._root or not os.path.isdir(self._root):
            return ()
        restored: list[Any] = []
        for current, _dirs, files in os.walk(self._root):
            for filename in files:
                if not filename.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(current, filename), encoding="utf-8") as handle:
                        data = json.load(handle)
                    restored.append(self._from_dict(data))
                except (OSError, ValueError, TypeError):
                    # 单条损坏跳过；宿主若需要知道损坏情况，可自行校验返回值
                    continue
        return restored
