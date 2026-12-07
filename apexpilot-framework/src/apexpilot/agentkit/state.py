"""图状态：合并语义与指纹。

抽出来的理由不是「文件太长」，而是这两件事各有独立的使用方：

- **合并语义**（``merge_value``）：并行分支合并、中断恢复、检查点回放都要用同一套。
  散在执行器里时，任何一处「顺手改成覆盖」都不会被测试发现——症状是并行分支的结果
  偶尔少一半，且只在特定分支顺序下出现；
- **指纹**（``fingerprint``）：检查点比对、重放一致性、幂等判定都要「同一份状态
  得到同一个字符串」。算法写两遍就会出现「两边都说自己没变」的假一致。

状态本身是普通 ``dict``，不做成类：图节点的输入输出就是数据，包一层对象会让
「这个值到底在哪」变成需要查文档的问题。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

__all__ = ("Reducer", "State", "apply_reducers", "fingerprint", "merge_value")

State = dict[str, Any]
"""图状态。键是节点约定的字段名，值必须是可 JSON 序列化的数据。"""

Reducer = Callable[[Any, Any], Any]
"""归并函数：``reducer(已有值, 新值) -> 结果``。

必须是**纯函数**：并行分支会按不可预测的顺序调用它，带副作用就等于结果不可复现。
"""


def merge_value(
    merged: State,
    key: str,
    value: Any,
    base: State,
    reducer: Reducer | None = None,
) -> None:
    """把 ``value`` 并入 ``merged[key]``。

    三条分支的顺序是有意为之：

    1. 已经合并过 → 用归并函数叠加（并行分支的典型情形）；
    2. 没合并过但基状态里有 → 也要叠加。少了这条，并行分支里
       「先写分支」与「后写分支」会得到不同结果——串行时看不出来；
    3. 都没有 → 直接赋值。
    """
    if key in merged:
        merged[key] = reducer(merged[key], value) if reducer is not None else value
    elif reducer is not None and key in base:
        merged[key] = reducer(base[key], value)
    else:
        merged[key] = value


def apply_reducers(
    base: State, patch: Mapping[str, Any], reducers: Mapping[str, Reducer] | None = None
) -> State:
    """按归并函数把 ``patch`` 叠到 ``base`` 的副本上。返回新 dict，不改入参。"""
    merged: State = dict(base)
    rules = reducers or {}
    for key, value in patch.items():
        merge_value(merged, key, value, base, rules.get(key))
    return merged


def fingerprint(state: Mapping[str, Any]) -> str:
    """状态指纹：稳定、可比较、不依赖键插入顺序。

    ``default=str`` 让日期与自定义对象也能参与指纹——它们的 ``__str__`` 变化时
    指纹会变，这正是我们想要的：**能被观察到变化**比「静默算成同一个值」安全。

    JSON 序列化失败（循环引用等）时退化为按键排序的 ``repr``：宁可指纹丑陋，
    也不要抛异常——指纹用在检查点比对的判断路径上，那里不能因为一个日志字段
    不可序列化就中断整次运行。
    """
    try:
        raw = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        raw = repr(sorted(state.items(), key=lambda item: item[0]))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
