"""提示词：模板、变量、少样本与系统提示预算。

抽出来的理由：提示词是**产品资产**，它的迭代频率远高于执行逻辑。夹在 ``Agent`` 里时，
每次改措辞都要动运行时类，改动也没法收敛在一处文案里。

三条与实现有关的约定：

1. **只替换声明过的变量**。提示词里常出现 JSON 示例（``{"a": 1}``），用
   ``str.format`` 会让它们变成语法错误或 ``KeyError``。这里只认 ``variables``
   里声明过的名字，其余花括号原样保留——因此**拼错的变量会原样留在提示词里**，
   所以 :meth:`PromptTemplate.render` 会回报「声明了但没给值」的变量，
   让漏传在构建期暴露，而不是靠模型表现异常来发现。
2. **少样本是消息序列，不是一段文本**。拼成文本后模型会把「用户说的」与
   「助手回的」当成同一段内容，示例就失去了作用。
3. **系统提示有预算**。超长系统提示会挤掉对话历史，而截断发生在模型侧时
   （服务端截断）你完全看不到丢了什么；在这里截断至少会带上截断标记。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from ..kernel.errors import ApexPilotError
from .message import Message

__all__ = (
    "BUDGET_SEPARATORS",
    "FewShot",
    "PromptError",
    "PromptTemplate",
    "apply_budget",
    "render",
    "system_message",
)

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_TRUNCATED_SUFFIX = "\n\n…（系统提示超出预算，已截断）"

#: 预算截断时优先回退到的句子/段落边界（按优先级从粗到细）。
BUDGET_SEPARATORS: tuple[str, ...] = ("\n\n", "\n", "。", "！", "？", "!", "?", ".", "；", ";")


class PromptError(ApexPilotError):
    """提示词构建失败。``str(exc)`` 形如 ``prompt_xxx: 说明``。"""

    code = "prompt"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


@dataclass(frozen=True)
class FewShot:
    """一问一答的示例。"""

    user: str
    assistant: str

    def __post_init__(self) -> None:
        if not isinstance(self.user, str) or not self.user.strip():
            raise PromptError("FewShot.user 必须是非空字符串")
        if not isinstance(self.assistant, str) or not self.assistant.strip():
            raise PromptError("FewShot.assistant 必须是非空字符串")


@dataclass(frozen=True)
class PromptTemplate:
    """系统提示模板。

    :param text: 模板正文，``{name}`` 形式引用变量。
    :param variables: 声明可替换的变量及其默认值。**未声明的占位符不会被替换**。
    :param examples: 少样本，按声明顺序插在系统提示之后、用户输入之前。
    :param max_system_chars: 系统提示字符预算。``None`` 表示不限。
    """

    text: str
    variables: Mapping[str, str] = field(default_factory=dict)
    examples: tuple[FewShot, ...] = ()
    max_system_chars: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise PromptError("PromptTemplate.text 必须是非空字符串")
        if self.max_system_chars is not None and self.max_system_chars < 1:
            raise PromptError(f"max_system_chars 至少为 1，当前为 {self.max_system_chars!r}")
        object.__setattr__(self, "variables", dict(self.variables))
        object.__setattr__(self, "examples", tuple(self.examples))

    # ------------------------------------------------------------------ 渲染
    @property
    def declared(self) -> tuple[str, ...]:
        """模板里出现、且被声明为可替换的变量名（按出现顺序去重）。"""
        found: dict[str, None] = {}
        for match in _PLACEHOLDER.finditer(self.text):
            if match.group(1) in self.variables:
                found.setdefault(match.group(1), None)
        return tuple(found)

    @property
    def undeclared(self) -> tuple[str, ...]:
        """模板里的占位符但没声明。多半是拼写错误，值得单独看一眼。"""
        return tuple(
            sorted({m.group(1) for m in _PLACEHOLDER.finditer(self.text)} - set(self.variables))
        )

    def render(self, **overrides: Any) -> str:
        """渲染模板。

        变量取值优先级：``overrides`` > ``variables`` 默认值。声明了却没有值 → 报错，
        并把缺的变量名一次列出来（逐个抛的话，改一轮跑一轮）。
        """
        values = dict(self.variables)
        values.update({key: value for key, value in overrides.items()})
        missing = [name for name in self.declared if name not in values or values[name] is None]
        if missing:
            raise PromptError(
                "缺少变量：" + "、".join(missing) + "（模板里声明了但没有给值）"
            )

        rendered = self.text
        for name in self.declared:
            rendered = rendered.replace("{" + name + "}", str(values[name]))
        return self._apply_budget(rendered)

    def _apply_budget(self, text: str) -> str:
        if self.max_system_chars is None:
            return text
        return apply_budget(text, self.max_system_chars, suffix=_TRUNCATED_SUFFIX)

    # ------------------------------------------------------------------ 消息
    def system_message(self, *, name: str | None = None, **overrides: Any) -> Message:
        """渲染成 ``role=system`` 的消息。"""
        return Message.system(self.render(**overrides), name=name)

    def messages(
        self, user: str | None = None, *, name: str | None = None, **overrides: Any
    ) -> tuple[Message, ...]:
        """完整消息序列：系统提示 → 少样本 → 用户输入。"""
        items: list[Message] = [self.system_message(name=name, **overrides)]
        for example in self.examples:
            items.append(Message.user(example.user))
            items.append(Message.assistant(example.assistant))
        if user is not None:
            items.append(Message.user(user))
        return tuple(items)


def apply_budget(
    text: str,
    max_chars: int | None,
    *,
    suffix: str = "…",
    separators: tuple[str, ...] = BUDGET_SEPARATORS,
    min_keep_ratio: float = 0.6,
) -> str:
    """按字符预算截断，尽量退到句子/段落边界，避免切出半句话。

    为什么不在模型侧截断：服务端截断时你**完全看不到丢了什么**，也不会带上任何标记；
    在这里截断至少能让「这一段被砍了」在提示词里可见。

    :param max_chars: 预算（含 ``suffix`` 的长度）。``None`` 表示不限制。
    :param suffix: 截断标记。``max_chars`` 是**含标记**的总长度，标记越长正文留得越少。
    :param separators: 优先回退的边界，按顺序找（``\n\n`` 比单字符更不容易切坏结构）。
    :param min_keep_ratio: 回退点至少要保留预算的这个比例。退得太多（比如只剩 20%）
        不如直接硬截——否则一段 2000 字的说明可能被砍成一句话。
    """
    if max_chars is None or max_chars < 1 or len(text) <= max_chars:
        return text
    keep = max(0, max_chars - len(suffix))
    cut = text[:keep]
    for sep in separators:
        idx = cut.rfind(sep)
        if idx > 0 and idx >= keep * min_keep_ratio:
            return cut[:idx].rstrip() + suffix
    return cut.rstrip() + suffix


def render(text: str, **variables: Any) -> str:
    """一次性渲染（没有少样本、没有预算）的快捷方式。"""
    return PromptTemplate(text=text, variables={k: str(v) for k, v in variables.items()}).render()


def system_message(text: str, *, name: str | None = None) -> Message:
    """把一段固定文本包成系统消息。

    ``Agent`` 用它：它只需要「一句话指令」，不需要模板能力。想要少样本与预算的
    调用方自己构造 :class:`PromptTemplate`，把渲染结果传给 ``instructions``。
    """
    return Message.system(text, name=name)
