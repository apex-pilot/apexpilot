"""工具分层下发 —— 把 ``input_schema`` 从「必付税」变成「按需付费」。

## 问题

Agent 的工具一多，工具定义本身就是主要开销。实测（57 个工具）：

| 组成 | tokens | 占比 |
|---|---|---|
| 仅 ``name`` | 417 | 2.7% |
| ``name`` + ``description`` | 6,817 | 43.6% |
| ``name`` + ``description`` + ``input_schema`` | 15,630 | 100% |

``input_schema`` 独占 70%，而且这部分**每轮重发**。32k 上下文下光工具定义就吃掉
47.7%；接入 MCP 后（一个 GitHub MCP 就有 40~80 个工具）还会翻倍。

## 三层

- **常驻**：完整 schema 永远在 ``tools`` 里。判定标准是「不知道用户下一句要干什么时
  也可能用到」——读写文件、执行命令、搜索、元工具。
- **延迟**：仍在 ``tools`` 数组里，但 ``input_schema`` 退化为空壳、``description``
  截断。保留「它存在」这个事实，丢掉「怎么填参数」的细节。
- **已激活**：被检索过的，升级回完整 schema 并常驻。

## 检索与激活态不在本模块

本模块只做「拿一份已经决定好的激活名单，把工具清单裁成三层形状」这一件事。
**工具检索（``tool_search``）、激活态存储、system prompt 里那段「没 schema 的工具要先查」
的引导语，都不在 SDK 里**——那是宿主的策略：检索用什么索引、按什么排序、激活态存
哪（会话 / 数据库 / 内存）、什么时候清理，都是产品决策。

SDK 侧只保证两件事：

1. **注册不筛选**：``ToolRegistry`` 注册多少就是多少，不做「只注册常驻工具」这种阉割；
   同名默认报错而不是静默覆盖，避免工具“默默消失”。
2. **下发可裁剪**：宿主想省 token 时，把全量清单 + 自己的常驻名单交给 :func:`apply_tiers`，
   拿回可直接下发的数组。不调用它就等于不分层，行为与以前一致。

所以即使完全不做检索，只传 ``always_on`` 名单也能省一部分（实测约 24.9%）；
配上检索才能拿到完整的 40.6%。

## 实现时不能违反的三点

延迟工具不从 ``tools`` 数组里消失，只做 schema 退化：OpenAI / Anthropic 都要求
``tool_use.name`` 在 ``tools`` 里声明过，否则整轮请求直接报错。

被显式绑定的工具保持常驻（``always_include``）：否则 Agent 绑了某个工具，模型看得到
名字却拿不到参数，表现为「绑了却调不动」。

已激活的工具不降级：中途把 schema 抽走会让模型失忆——上一轮刚学会怎么填，这一轮又
变回空壳，所以激活态只增不减。

## 实测收益

    59 个内置工具：15,630 → 9,282 tokens（省 40.6%）

只截 description 不砍 schema 只能省 24.9% —— **两者要一起砍**，因为 description
自己就占 43.6%。

## 用法

    from apexpilot.agentkit.tiering import AlwaysOnPolicy, apply_tiers, strip_internal

    policy = AlwaysOnPolicy(
        always_on={"read_file", "write_file", "exec_command"},   # 通用骨架
        always_include=bound_tool_names,                         # agent 绑定的
    )
    tiers, deferred = apply_tiers(specs, policy=policy, activated=session.active)
    payload = strip_internal(tiers)      # 下发给 LLM 前必须清掉内部字段
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Protocol,
    Sequence,
    Set,
    Tuple,
    runtime_checkable,
)

from apexpilot.kernel.context import flatten_tool_name

__all__ = (
    "DEFERRED_MARK",
    "MINIMAL_SCHEMA",
    "AlwaysOnPolicy",
    "TierPolicy",
    "apply_tiers",
    "slim_description",
    "strip_internal",
    "strip_deferred_mark",
)

#: 延迟工具的强制标记。**必须极短**：每个延迟工具都带一份，几百个工具下这是纯固定开销。
#:
#: 为什么非加不可：空壳 schema 让模型只看到「有这个工具」，看不到「要填什么」，而模型
#: 视角里所有工具都有 ``input_schema`` 字段（只是内容为空），**无从区分谁没下发**。
#: 没有这个可判断的锚点，system prompt 里「没 schema 的工具要先查」就是空话。
#:
#: 实测反例：模型把空壳里唯一可见的 key 当参数名，传 ``{"additionalProperties": {}}``。
DEFERRED_MARK = "[需先查参数]"

#: 延迟工具的占位 schema 本体（不含外层 key）。必须**合法**（API 要求 schema 必填），且
#: ``additionalProperties: True`` 让模型即使不看详情直接调也不至于被 schema 卡死。
MINIMAL_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": True,
}

#: 内部字段前缀：调用方下发给 LLM 前必须用 :func:`strip_internal` 清掉。
#: 保留 ``_`` 开头是为了让「误发出去」在日志里一眼可见。
_INTERNAL_FIELDS = ("_deferred", "_full_schema", "_full_desc", "_tool_id", "_always_full")

#: schema 字段可能在两种位置：``ToolSpec.schema()`` 用 ``parameters``（OpenAI 形状），
#: 宿主自己拼的 dict 常用 ``input_schema``（Anthropic 形状）。两者都认。
_SCHEMA_KEYS = ("parameters", "input_schema")


@runtime_checkable
class TierPolicy(Protocol):
    """决定「哪些工具常驻」的策略。

    SDK 只提供机制，名单属于产品决策（哪些工具是「通用骨架」每个产品都不一样）。
    需要更复杂的判定（按上下文长度、按任务阶段）时实现本协议即可。
    """

    def should_defer(self, name: str) -> bool:
        """返回 True 表示把该工具降级成精简形态。"""
        ...


@dataclass(frozen=True)
class AlwaysOnPolicy:
    """默认策略：名单内的常驻，其余一律延迟。

    参数:
        always_on: 常驻工具名（通用能力骨架）。**为空等于不分层**——所有工具都常驻，
            本模块退化成直通，不会有任何 token 收益。
        always_include: 必须常驻的工具名（Agent 显式绑定 / 工作流声明）。
            与 ``always_on`` 的区别是语义：前者是「产品定义的核心工具」，后者是
            「本次会话临时要求常驻」。合并后都按常驻处理。
        desc_limit: 延迟工具保留的描述长度（字符）。
        mark: 延迟标记，一般不用改；改的话 system prompt 里的引导语也要同步。
    """

    always_on: frozenset[str] = field(default_factory=frozenset)
    always_include: frozenset[str] = field(default_factory=frozenset)
    desc_limit: int = 40
    mark: str = DEFERRED_MARK

    def should_defer(self, name: str) -> bool:
        n = str(name or "").strip()
        if not n:
            return False
        # 空名单 = 不分层。刻意的保守默认：宁可没省 token，也不要静默把工具
        # 全压成空壳让效果变差，还让用户以为是模型不行。
        if not self.always_on and not self.always_include:
            return False
        keep = self.always_on | self.always_include
        if n in keep:
            return False
        # 名单写 id（builtin.read_file）、入参却是扁平名（builtin__read_file）时也要认：
        # 扁平化是不可逆的（点号和冒号都变下划线），所以只能把名单反过来转。
        return n not in {flatten_tool_name(k) for k in keep}


def _as_dict(item: Any) -> Dict[str, Any] | None:
    """把 ToolSpec 或已有 dict 统一成 dict；非法输入返回 None。"""
    if isinstance(item, Mapping):
        return dict(item)
    schema = getattr(item, "schema", None)
    if callable(schema):
        try:
            d = dict(schema())
        except Exception:  # noqa: BLE001 - 宿主自定义 spec 的 schema() 可能任意失败
            return None
        # schema() 只给扁平化的 name，拿不到带命名空间的 id；而策略名单通常写 id
        # （builtin.read_file 比 builtin__read_file 好记）。用私有 key 带过去配对，
        # 由 strip_internal 在下发前清掉。
        tid = getattr(item, "id", None)
        if tid:
            d.setdefault("_tool_id", tid)
        return d
    return None


def _strip_mark(desc: Any, mark: str) -> str:
    """剥掉描述末尾的延迟标记（幂等入口）。

    回灌的精简形态不能再打一次标，否则会出现「标记叠标记」，
    且激活后恢复出来的描述永远带着标记。
    """
    d = str(desc or "").strip()
    if mark and d.endswith(mark):
        return d[: -len(mark)].rstrip()
    return d


def slim_description(desc: Any, limit: int = 40, *, mark: str = DEFERRED_MARK) -> str:
    """截断描述：保留开头（工具用途）+ 追加延迟标记。

    标记是「参数未下发」的**唯一可判断信号**，system prompt 里那条强制规则靠它生效。
    短于 ``limit`` 的描述也要补标——否则「短描述」会被误认为「参数已给全」。
    """
    d = _strip_mark(str(desc or "").strip().replace("\n", " "), mark)
    if not d:
        return mark
    if len(d) <= limit:
        return f"{d} {mark}"
    return d[:limit].rstrip("，。、;,") + "…" + mark


def apply_tiers(
    tools: Sequence[Any],
    *,
    policy: TierPolicy | None = None,
    activated: Iterable[str] = (),
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """把完整工具清单转成「常驻完整 + 延迟精简」的混合清单。

    参数:
        tools: ``ToolSpec`` 序列，或已经是 ``{"name","description","parameters"}`` /
            ``{"name","description","input_schema"}`` 形式的 dict 序列（可混用）。
            输出沿用入参的 schema key，不与宿主的 API 形状打架。
        policy: 分层策略；``None`` 表示不分层（全部常驻），便于按开关回滚。
        activated: 本会话已激活的工具名——这些升级回完整 schema。

    返回:
        ``(tiered, deferred_names)``。``tiered`` 里**含内部字段**（见
        :func:`strip_internal`），``deferred_names`` 可用于日志/指标。

    注意:
        本函数幂等：把上一次的返回值再传进来会得到相同结果（激活的工具会被
        正确恢复成完整形态）。
    """
    act: Set[str] = {str(n).strip() for n in (activated or ()) if str(n or "").strip()}
    out: List[Dict[str, Any]] = []
    deferred: List[str] = []

    for raw in tools:
        item = _as_dict(raw)
        if not item:
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue

        # schema 字段名：SDK 的 ToolSpec.schema() 给 parameters（OpenAI 形状），
        # 宿主手拼的 dict 可能是 input_schema（Anthropic 形状）。写入时沿用入参的 key，
        # 不擅自改名——否则宿主拿着返回值去调它自己的 API 会缺字段。
        skey = next((k for k in _SCHEMA_KEYS if k in item), "parameters")

        # 名字匹配要同时看 name 和 id：
        # - name 是扁平化后下发给 LLM 的形式（builtin__read_file）；
        # - id 是带命名空间的原始形式（builtin.read_file）。
        # 名单写哪套都认，免得用户被迫记住扁平化规则。
        names = {n for n in (name, item.get("id"), item.get("_tool_id")) if n}
        is_activated = bool(names & act) or name in act
        if not is_activated and act:
            # strip_internal 之后 _tool_id 没了，激活名单里的 id 只能靠扁平化对上
            is_activated = name in {flatten_tool_name(a) for a in act}
        # 全部候选名都判为「可延迟」才降级：只要有一个名字命中常驻名单就常驻
        should_defer = (
            policy is not None
            and not item.get("_always_full")
            and bool(names)
            and all(policy.should_defer(n) for n in names)
        )

        if is_activated or not should_defer:
            if item.get("_deferred"):
                # 入参本身是上一轮的精简形态：把原文恢复回来
                if item.get("_full_schema"):
                    item[skey] = item.pop("_full_schema")
                if item.get("_full_desc") is not None:
                    item["description"] = item.pop("_full_desc")
                item.pop("_deferred", None)
            else:
                # 入参可能已被 strip_internal 清过内部字段，此时无法还原 schema
                # （信息在剥离时就丢了），但**必须**剥掉描述标记——否则已激活的工具
                # 仍向模型宣称「参数未下发」，比空壳更误导（模型会白查一次检索）。
                desc = item.get("description")
                mark = getattr(policy, "mark", DEFERRED_MARK) if policy else DEFERRED_MARK
                if desc is not None and str(desc).endswith(mark):
                    item["description"] = _strip_mark(desc, mark)
            out.append(item)
            continue

        deferred.append(name)
        if item.get("_deferred"):
            # 重复调用：不要用截断后的描述覆盖原文
            out.append(item)
            continue
        mark = getattr(policy, "mark", DEFERRED_MARK) if policy else DEFERRED_MARK
        item["_full_desc"] = _strip_mark(item.get("description"), mark)
        item["_full_schema"] = item.get(skey) or {}
        item["description"] = slim_description(
            item.get("description"), getattr(policy, "desc_limit", 40), mark=mark
        )
        item[skey] = dict(MINIMAL_SCHEMA)
        item["_deferred"] = True
        out.append(item)

    return out, deferred


def strip_internal(
    tools: Sequence[Mapping[str, Any]],
    *,
    keep: Iterable[str] | None = None,
) -> List[Dict[str, Any]]:
    """清掉内部字段。**下发给 LLM 之前必须调用。**

    内部字段是 ``_deferred`` / ``_full_schema`` / ``_full_desc`` / ``_tool_id`` /
    ``_always_full``：留着它们会白白增加请求体积（``_full_schema`` 就是完整的原 schema，
    等于分层白做了），某些 API 还会因为未知字段直接 400。

    参数:
        keep: 只保留这些字段（白名单）。``None`` 表示保留除内部字段外的全部字段；
            宿主如果只下发给它自己的 API 认识的几个字段，传白名单更稳。
    """
    allowed = frozenset(keep) if keep is not None else None
    return [
        {
            k: v
            for k, v in t.items()
            if k not in _INTERNAL_FIELDS and (allowed is None or k in allowed)
        }
        for t in tools
    ]


def strip_deferred_mark(desc: Any, mark: str = DEFERRED_MARK) -> str:
    """剥掉描述末尾的延迟标记（幂等入口）。

    宿主在「存原描述」和「对比是否已降级」时都要用：回灌的精简形态不能再打一次标，
    否则会出现标记叠标记，激活后恢复出来的描述也永远带着标记。
    """
    return _strip_mark(desc, mark)
