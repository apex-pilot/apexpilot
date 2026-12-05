"""切分策略：三套实现，可选。

切分是检索质量的第一道杠杆，也是最容易被当成小事的一步。切错了，后面的嵌入与
重排再准也救不回来——被从句子中间劈开的两个片段，向量都不像原意。

三套策略各有明确适用面，没有「一套打天下」：

- :class:`StructureFirstChunker`（默认）——文档类，按段落/标题切，超长才退化；
- :class:`FixedWindowChunker`——无结构文本（日志、长流水账）；
- :class:`ParagraphChunker`——需要严格段落边界，超长段落如实标注而不切。
"""

from __future__ import annotations

import re
from typing import Protocol, Tuple, runtime_checkable

from .errors import ChunkingError
from .models import ChunkDraft

__all__ = (
    "ChunkingStrategy",
    "FixedWindowChunker",
    "ParagraphChunker",
    "StructureFirstChunker",
    "split_paragraphs",
)

_PARAGRAPH_BREAK = re.compile(r"\n\s*\n")
_HEADING = re.compile(r"^\s*(#{1,6})\s+(.+)$")


@runtime_checkable
class ChunkingStrategy(Protocol):
    """把整篇文本切成若干块。

    实现方需保证：同样的输入（text + max_chars + overlap）必然产出同样的块——
    否则重复入库会得到不同的块集合，检索结果无法复现。
    """

    def split(self, text: str, *, max_chars: int, overlap: int) -> Tuple[ChunkDraft, ...]: ...


def split_paragraphs(text: str) -> Tuple[str, ...]:
    """按空行切段，去掉首尾空白与空段。"""
    pieces = (piece.strip() for piece in _PARAGRAPH_BREAK.split(text))
    return tuple(piece for piece in pieces if piece)


def _validate(max_chars: int, overlap: int) -> None:
    if max_chars < 1:
        raise ChunkingError(f"max_chars 必须为正数，当前为 {max_chars}")
    if overlap < 0:
        raise ChunkingError(f"overlap 不能为负，当前为 {overlap}")
    if overlap >= max_chars:
        raise ChunkingError(
            f"overlap({overlap}) 必须小于 max_chars({max_chars})："
            "否则窗口无法前进，切分会死循环"
        )


def _windows(text: str, max_chars: int, overlap: int, *, base_meta: dict) -> list[ChunkDraft]:
    """把一段超长文本切成带重叠的窗口。"""
    step = max_chars - overlap
    drafts: list[ChunkDraft] = []
    start = 0
    length = len(text)
    while start < length:
        piece = text[start : start + max_chars]
        meta = dict(base_meta)
        meta["offset"] = start
        drafts.append(ChunkDraft(piece, meta))
        if start + max_chars >= length:
            break
        start += step
    return drafts


class FixedWindowChunker:
    """按固定长度硬切，相邻块重叠 ``overlap`` 个字符。

    可预测性最好（块数可以直接算出来），代价是会切断句子。适合本来就没有段落
    结构的文本。
    """

    def split(self, text: str, *, max_chars: int, overlap: int) -> Tuple[ChunkDraft, ...]:
        _validate(max_chars, overlap)
        body = text.strip()
        if not body:
            return ()
        if len(body) <= max_chars:
            return (ChunkDraft(body, {"offset": 0}),)
        return tuple(_windows(body, max_chars, overlap, base_meta={}))


class ParagraphChunker:
    """只按空行切，**超长段落不切**。

    超长段落在 ``meta["oversize"]`` 上如实标注。悄悄让它超过去，会在嵌入时被模型
    截断——用户看到的现象是「这一段明明写了却搜不到」，而原因藏在源头。
    """

    def split(self, text: str, *, max_chars: int, overlap: int) -> Tuple[ChunkDraft, ...]:
        _validate(max_chars, overlap)
        drafts: list[ChunkDraft] = []
        for index, paragraph in enumerate(split_paragraphs(text)):
            meta: dict = {"paragraph": index}
            if len(paragraph) > max_chars:
                meta["oversize"] = True
            drafts.append(ChunkDraft(paragraph, meta))
        return tuple(drafts)


class StructureFirstChunker:
    """先按段落切，单段超长再用窗口切。**默认策略**。

    为什么默认是它：固定窗口会从句子中间劈开——「第二条…」和「…规定的除外」落在
    两个块里，两边都不完整，向量化后都不像原意。结构优先保住语义单元，只在段落
    本身超长时才退化，那时重叠窗口至少能保证边界内容在相邻块里出现。

    段落若以 Markdown 标题（``## 标题``）开头，标题会记进 ``meta["heading"]``：
    检索结果里带上「这句话出自哪一节」，比只给文档名有用得多。
    """

    def split(self, text: str, *, max_chars: int, overlap: int) -> Tuple[ChunkDraft, ...]:
        _validate(max_chars, overlap)
        drafts: list[ChunkDraft] = []
        for index, paragraph in enumerate(split_paragraphs(text)):
            meta: dict = {"paragraph": index}
            match = _HEADING.match(paragraph.splitlines()[0] if paragraph else "")
            if match:
                meta["heading"] = match.group(2).strip()
            if len(paragraph) <= max_chars:
                drafts.append(ChunkDraft(paragraph, meta))
                continue
            meta["parts"] = True
            drafts.extend(_windows(paragraph, max_chars, overlap, base_meta=meta))
        return tuple(drafts)


def default_chunker() -> ChunkingStrategy:
    return StructureFirstChunker()


def chunker_by_name(name: str) -> ChunkingStrategy:
    """按名字取策略，供配置与试验台面板使用。"""
    builtin = {
        "structure": StructureFirstChunker,
        "fixed": FixedWindowChunker,
        "paragraph": ParagraphChunker,
    }
    try:
        return builtin[name]()
    except KeyError:
        raise ChunkingError(
            f"未知切分策略 {name!r}；可选：{', '.join(sorted(builtin))}"
        ) from None
