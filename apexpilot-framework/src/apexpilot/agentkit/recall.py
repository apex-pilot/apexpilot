"""检索式注入：把早期历史里与当前问题相关的那几条**原话**捞出来，随请求带上。

**和压缩的分工**：压缩解决「放不下」，注入解决「压掉了但还想要」。摘要留结论、
丢原话，而后续问题常常正好需要某一句原话（「你上次说的保留策略具体是什么」）。
两者可以叠用：先摘要占位、再按 query 把最相关的几句补回来。

四个判断点：

1. **默认不引入嵌入依赖**。历史是几十条的规模，线性打分足够；为此拉一个向量库或
   远程 embedding，会把「可嵌入」变成「必须带基建」。要向量相似度就注入 ``scorer``。
2. **只检索最近窗口之外的部分**。最近几条本来就在上下文里，再注入一遍是纯重复 token。
3. **超预算整条跳过，不截断**。截断后的片段是半句话，比没有更糟——模型会把半句
   当成完整事实去推理。
4. **打分失败降级为空注入**。打分器抛错不能阻塞对话；这与压缩的降级哲学一致。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from .compress import message_text
from .message import Message

__all__ = (
    "RECALL_PREFIX",
    "RecallHit",
    "RecallResult",
    "default_scorer",
    "recall_relevant",
)

#: 注入消息的固定前缀。人和模型都该一眼看出这段不是最近说的话。
RECALL_PREFIX = "【相关历史片段】"

#: 打分器签名：``(query, 片段文本) -> 0..1``。
Scorer = Callable[[str, str], float]


@dataclass(frozen=True)
class RecallHit:
    """一条命中的片段。``index`` 是在**原始 history** 里的下标，便于排障时回查。"""

    index: int
    role: str
    text: str
    score: float


@dataclass(frozen=True)
class RecallResult:
    """注入结果。``message`` 为 ``None`` 表示这次没有值得注入的内容。

    没有命中是**正常结果**，不是错误：大部分普通追问都不需要翻旧账。
    """

    message: Optional[Message]
    hits: tuple[RecallHit, ...] = ()
    #: 给日志与面板看的一句话：为什么没注入 / 命中了多少
    note: str = ""
    #: 参与打分的消息条数（最近窗口之外的）
    scanned: int = 0


# ------------------------------------------------------------------ 打分


def _bigrams(text: str) -> frozenset[str]:
    """字符 bigram 集合。中文不用分词，字符二元组已经能表达「词」的大部分信息。"""
    clean = "".join(ch for ch in text.lower() if not ch.isspace())
    if len(clean) < 2:
        return frozenset(clean)
    return frozenset(clean[index : index + 2] for index in range(len(clean) - 1))


def default_scorer(query: str, text: str) -> float:
    """默认打分：query 的字符 bigram 有多大比例出现在片段里（0..1）。

    用**覆盖率**而不是 Jaccard：长片段的 bigram 集合天然巨大，Jaccard 会被长度稀释，
    结果是「长但确实相关」的片段永远输给「短但碰巧重合两个字」的片段。覆盖率只问
    「query 被解释了多少」，与片段长短无关。
    """
    wanted = _bigrams(query)
    available = _bigrams(text)
    if not wanted or not available:
        return 0.0
    return len(wanted & available) / len(wanted)


# ------------------------------------------------------------------ 对外入口


def recall_relevant(
    history: Sequence[Message],
    query: str,
    *,
    top_k: int = 3,
    min_score: float = 0.2,
    max_chars: int = 600,
    keep_recent: int = 6,
    scorer: Optional[Scorer] = None,
) -> RecallResult:
    """从早期历史里挑出与 ``query`` 相关的片段，组装成一条可插入的消息。

    本函数**不改** ``history``，也不决定插在哪儿——调用方拿到 ``message`` 自己插
    （通常插在摘要之后、最近消息之前）。

    :param top_k: 最多注入几条
    :param min_score: 低于这个分不注入（0..1）
    :param max_chars: 注入内容的字符预算；放不下的片段**整条跳过**，不截断
    :param keep_recent: 最近这么多条视为「已在窗口内」，不参与检索，避免重复
    :param scorer: 自定义打分器（如接自己的 embedding）；默认用字符 bigram 覆盖率
    """
    if top_k < 1:
        raise ValueError(f"top_k 至少为 1，当前 {top_k}")
    if max_chars < 1:
        raise ValueError(f"max_chars 至少为 1，当前 {max_chars}")
    if not 0.0 <= min_score <= 1.0:
        raise ValueError(f"min_score 必须在 0..1，当前 {min_score}")
    if keep_recent < 0:
        raise ValueError(f"keep_recent 不能为负，当前 {keep_recent}")

    messages = tuple(history)
    question = (query or "").strip()
    if not question:
        return RecallResult(message=None, note="query 为空，不注入")
    if not messages:
        return RecallResult(message=None, note="没有历史，不注入")

    head = messages[: max(len(messages) - keep_recent, 0)]
    if not head:
        return RecallResult(
            message=None,
            note=(
                f"历史只有 {len(messages)} 条（<= keep_recent {keep_recent}），"
                "全部在最近窗口内，没有可检索的部分"
            ),
            scanned=0,
        )

    score_fn: Scorer = scorer or default_scorer
    matched: list[RecallHit] = []
    try:
        for index, message in enumerate(head):
            body = message_text(message)
            if not body.strip():
                continue
            score = float(score_fn(question, body))
            if score >= min_score:
                matched.append(
                    RecallHit(index=index, role=message.role.value, text=body, score=score)
                )
    except Exception as exc:  # noqa: BLE001 - 打分失败不能阻塞对话
        return RecallResult(
            message=None,
            note=f"打分失败，已跳过注入：{type(exc).__name__}: {exc}",
            scanned=len(head),
        )

    # 分数高的在前；同分按原始顺序，保证同样的输入得到同样的上下文（缓存友好）
    matched.sort(key=lambda hit: (-hit.score, hit.index))

    chosen: list[RecallHit] = []
    used = 0
    for hit in matched:
        if len(chosen) >= top_k:
            break
        cost = len(hit.text) + len(hit.role) + 4
        if used + cost > max_chars:
            continue
        chosen.append(hit)
        used += cost

    if not chosen:
        best = matched[0].score if matched else 0.0
        return RecallResult(
            message=None,
            note=(
                f"没有可注入的片段：阈值 {min_score}，最高分 {best:.2f}，"
                f"或单条都超出预算 {max_chars} 字"
            ),
            scanned=len(head),
        )

    lines = [RECALL_PREFIX, "以下是更早对话里与当前问题相关的原话（不是摘要）："]
    lines.extend(f"- [{hit.role}] {hit.text}" for hit in chosen)
    return RecallResult(
        message=Message.assistant("\n".join(lines)),
        hits=tuple(chosen),
        note=f"命中 {len(chosen)} 条 / 扫描 {len(head)} 条（最近 {keep_recent} 条不参与）",
        scanned=len(head),
    )
