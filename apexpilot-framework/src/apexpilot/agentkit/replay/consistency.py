"""重放的一致性（C 层）：从检查点重跑，能不能得到同一份状态。

A/B 两层解决的是「哪一步的输入变了」，C 层要回答更强的问题：**同一份输入重跑，
结果是否逐字段相同**。这件事的前提不是写代码，而是先定义清楚「相同」——

- ``created_at``、``request_id``、``trace_id`` 这类字段每次重跑必然不同，
  把它们算进比较，C 层会永远失败，然后没有人再看它；
- 浮点数重算可能差最后几位，是否算「相同」取决于业务，不该由比对器替业务决定；
- 「忽略什么」必须是**显式清单**。默认忽略太多等于把 C 层做成一个永远绿的装饰；
  默认忽略零项又会让它永远红。

所以这里把口径做成一个对象（:class:`DeterminismPolicy`），由使用方声明，
比对器只执行。检查点从哪来、怎么重跑，都留给调用方——那部分依赖具体执行器，
放进 SDK 会把「重放」绑死在一种引擎上。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..state import State, fingerprint

__all__ = (
    "ConsistencyReport",
    "DeterminismPolicy",
    "StateMismatch",
    "diff_states",
    "verify_replay",
)

#: 单次比对最多记录多少条差异。再多也没有人看，而且会把报告撑到无法阅读。
DEFAULT_MAX_MISMATCHES = 50


@dataclass(frozen=True)
class DeterminismPolicy:
    """「同结果」的口径。

    :param ignore: 永不参与比较的键名（**按名字匹配任意层级**）。适合放
        时间戳、随机 id 这类每次必然不同的字段。
    :param normalizers: 按键名归一化后再比较，例如把 ``updated_at`` 抹成固定值。
        比 ``ignore`` 更精细：值仍参与比较，只是先做一次可预期的变换。
    :param float_tolerance: 浮点比较容差。``0.0`` 表示精确相等（默认）——
        「差不多相同」不是重放一致性，是另一个更弱的保证。
    :param max_mismatches: 记录上限，超出后报告标记 ``truncated``。
    """

    ignore: frozenset[str] = frozenset()
    normalizers: Mapping[str, Callable[[Any], Any]] = field(default_factory=dict)
    float_tolerance: float = 0.0
    max_mismatches: int = DEFAULT_MAX_MISMATCHES

    def __post_init__(self) -> None:
        if self.float_tolerance < 0:
            raise ValueError(f"float_tolerance 不能为负，当前 {self.float_tolerance!r}")
        if self.max_mismatches < 1:
            raise ValueError(f"max_mismatches 至少为 1，当前 {self.max_mismatches!r}")
        object.__setattr__(self, "ignore", frozenset(self.ignore))
        object.__setattr__(self, "normalizers", dict(self.normalizers))

    def normalize(self, key: str, value: Any) -> Any:
        normalizer = self.normalizers.get(key)
        return normalizer(value) if normalizer is not None else value

    def skip(self, key: str) -> bool:
        return key in self.ignore


@dataclass(frozen=True)
class StateMismatch:
    """一条差异。``path`` 精确到嵌套位置，否则「某个字典不一样」等于没说。"""

    node: str
    path: str
    original: Any
    replayed: Any
    reason: str = "value"

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "path": self.path,
            "original": self.original,
            "replayed": self.replayed,
            "reason": self.reason,
        }

    def __str__(self) -> str:
        return (
            f"{self.node}:{self.path} 原={self.original!r} "
            f"重放={self.replayed!r}（{self.reason}）"
        )


@dataclass(frozen=True)
class ConsistencyReport:
    """一次重放比对的结果。"""

    ok: bool
    compared_nodes: tuple[str, ...]
    missing_in_replay: tuple[str, ...] = ()
    extra_in_replay: tuple[str, ...] = ()
    mismatches: tuple[StateMismatch, ...] = ()
    truncated: bool = False
    policy: DeterminismPolicy = DeterminismPolicy()

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "compared_nodes": list(self.compared_nodes),
            "missing_in_replay": list(self.missing_in_replay),
            "extra_in_replay": list(self.extra_in_replay),
            "mismatch_count": len(self.mismatches),
            "truncated": self.truncated,
            "mismatches": [item.as_dict() for item in self.mismatches],
            "policy": {
                "ignore": sorted(self.policy.ignore),
                "normalizers": sorted(self.policy.normalizers),
                "float_tolerance": self.policy.float_tolerance,
            },
        }

    def summary(self) -> str:
        """一行结论。给 CI 日志与试验台用。"""
        if self.ok:
            return f"重放一致（{len(self.compared_nodes)} 个节点逐字段相同）"
        parts = [f"重放不一致：{len(self.mismatches)} 处差异"]
        if self.missing_in_replay:
            parts.append(f"重跑缺少节点 {list(self.missing_in_replay)}")
        if self.extra_in_replay:
            parts.append(f"重跑多出节点 {list(self.extra_in_replay)}")
        if self.truncated:
            parts.append("（差异过多，已截断）")
        return "；".join(parts)


def diff_states(
    original: Mapping[str, Any],
    replayed: Mapping[str, Any],
    *,
    policy: DeterminismPolicy | None = None,
    node: str = "",
    prefix: str = "",
) -> tuple[tuple[StateMismatch, ...], bool]:
    """递归比较两个状态，返回 ``(差异列表, 是否被截断)``。"""
    effective = policy or DeterminismPolicy()
    found: list[StateMismatch] = []
    truncated = _walk(original, replayed, effective, node, prefix, found)
    return tuple(found), truncated


def verify_replay(
    original: Mapping[str, State],
    replayed: Mapping[str, State],
    *,
    policy: DeterminismPolicy | None = None,
) -> ConsistencyReport:
    """按节点比对两次运行的状态。

    ``original``/``replayed`` 都是 ``{节点 id: 状态}``。缺节点与多节点都算不一致：
    前者说明重跑没跑到那一步，后者说明图本身变了——两种都不是「结果相同」。
    """
    effective = policy or DeterminismPolicy()
    original_ids = tuple(original)
    replayed_ids = tuple(replayed)
    compared = tuple(sorted(set(original_ids) & set(replayed_ids)))
    missing = tuple(sorted(set(original_ids) - set(replayed_ids)))
    extra = tuple(sorted(set(replayed_ids) - set(original_ids)))

    mismatches: list[StateMismatch] = []
    truncated = False
    for node_id in compared:
        if len(mismatches) >= effective.max_mismatches:
            truncated = True
            break
        diff, node_truncated = diff_states(
            original[node_id], replayed[node_id], policy=effective, node=node_id
        )
        for item in diff:
            if len(mismatches) >= effective.max_mismatches:
                truncated = True
                break
            mismatches.append(item)
        truncated = truncated or node_truncated

    ok = not missing and not extra and not mismatches
    return ConsistencyReport(
        ok=ok,
        compared_nodes=compared,
        missing_in_replay=missing,
        extra_in_replay=extra,
        mismatches=tuple(mismatches),
        truncated=truncated,
        policy=effective,
    )


# ------------------------------------------------------------------ 内部
def _walk(
    left: Any,
    right: Any,
    policy: DeterminismPolicy,
    node: str,
    path: str,
    out: list[StateMismatch],
) -> bool:
    """把差异写进 ``out``，返回是否已达上限。"""
    if len(out) >= policy.max_mismatches:
        return True

    if isinstance(left, Mapping) and isinstance(right, Mapping):
        keys = [key for key in dict.fromkeys([*left, *right]) if not policy.skip(str(key))]
        for key in keys:
            if len(out) >= policy.max_mismatches:
                return True
            child = f"{path}.{key}" if path else str(key)
            if key not in left or key not in right:
                out.append(
                    StateMismatch(
                        node=node,
                        path=child,
                        original=left.get(key, "<缺失>"),
                        replayed=right.get(key, "<缺失>"),
                        reason="missing_key",
                    )
                )
                continue
            if _walk(
                policy.normalize(str(key), left[key]),
                policy.normalize(str(key), right[key]),
                policy,
                node,
                child,
                out,
            ):
                return True
        return False

    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if len(left) != len(right):
            out.append(
                StateMismatch(
                    node=node,
                    path=path or "<root>",
                    original=f"长度 {len(left)}",
                    replayed=f"长度 {len(right)}",
                    reason="length",
                )
            )
            return len(out) >= policy.max_mismatches
        for index, (left_item, right_item) in enumerate(zip(left, right)):
            if len(out) >= policy.max_mismatches:
                return True
            if _walk(left_item, right_item, policy, node, f"{path}[{index}]", out):
                return True
        return False

    if _same(left, right, policy.float_tolerance):
        return False
    out.append(
        StateMismatch(
            node=node, path=path or "<root>", original=left, replayed=right, reason="value"
        )
    )
    return len(out) >= policy.max_mismatches


def _same(left: Any, right: Any, tolerance: float) -> bool:
    if isinstance(left, float) and isinstance(right, float) and tolerance > 0:
        return abs(left - right) <= tolerance
    if type(left) is not type(right) and not (
        isinstance(left, (int, float)) and isinstance(right, (int, float))
    ):
        return False
    try:
        return bool(left == right)
    except Exception:  # noqa: BLE001 - 自定义 __eq__ 抛异常时退化为指纹比较
        return fingerprint({"v": left}) == fingerprint({"v": right})
