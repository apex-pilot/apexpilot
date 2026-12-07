"""知识库错误语义。"""

from __future__ import annotations

__all__ = (
    "ChunkingError",
    "EmptyQueryError",
    "KnowledgeError",
    "MissingChunkError",
    "ParserUnavailableError",
    "UnsupportedFormatError",
)


class KnowledgeError(Exception):
    """知识库错误基类。``str(exc)`` 形如 ``code: 说明``。"""

    code = "knowledge"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class ChunkingError(KnowledgeError):
    """切分参数非法（``max_chars`` 太小、``overlap`` 不小于 ``max_chars`` 等）。

    在构造点就失败，而不是切出一堆长度为 1 的碎片——碎片在检索时表现为
    「搜到很多不相关的短句」，排查方向会完全跑偏。
    """

    code = "chunking_invalid"


class EmptyQueryError(KnowledgeError):
    """空查询。

    不返回空结果，因为空查询几乎一定是调用方 bug（拼装参数失败、前端传了空串）。
    静默返回 [] 会让这类 bug 一直藏着，直到用户发现「搜索框输入常搜不到东西」。
    """

    code = "empty_query"


class MissingChunkError(KnowledgeError):
    """向量命中了，但按 id 取不到 chunk 原文。

    这是「孤儿向量」：入库时向量写成功、文本写失败就会留下这种数据。它不是
    正常情况，所以显式报出来（检索层会跳过它并记一次计量），而不是返回空字符串
    让引用变成空白。
    """

    code = "missing_chunk"


class ParserUnavailableError(KnowledgeError):
    """解析某个格式需要的可选依赖没装。

    这是**环境问题**，不是数据问题：返回空文本会让人以为「这份 PDF 是空的」，
    于是去查文件，查半天查不到——错的方向比错本身更费时间。
    """

    code = "parser_unavailable"

    def __init__(self, module: str, hint: str = "") -> None:
        self.module = module
        self.hint = hint
        tail = f"；{hint}" if hint else ""
        super().__init__(f"缺少可选依赖 {module}{tail}")


class UnsupportedFormatError(KnowledgeError):
    """没有解析器认领这个格式（或文件名里没有扩展名）。

    同样不能兜底成「当成纯文本读」：二进制格式硬解出来是乱码，入库后表现为
    「搜索命中一堆看不懂的内容」，比直接报不支持更难排查。
    """

    code = "unsupported_format"
