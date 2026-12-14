"""文档解析（Q-18.2）：字节 → 文本 + 定位信息。

三层口径，缺一层就会在某个环节退化：

1. **解析器是可替换协议**（``DocumentParser``）：宿主可以注册自己的 OCR、表格解析、
   扫描件处理。SDK 只带四个内置实现，不做"什么格式都吃"的幻觉。
2. **每个块必须带 ``locator``**（页 / 段 / 行 / 标题路径）。没有它，检索结果回到
   原文时只能说"在某篇文档里"，溯源能力等于没有。
3. **依赖全部在 extras**（``apexpilot[parsers]``）。没装就抛 ``parser_unavailable``，
   **绝不**静默返回空文本——那会让用户以为"这份 PDF 是空的"，而不是"你没装解析器"。

两层坐标怎么对齐：``ParsedDocument.text`` 由 blocks 用空行拼成，而 chunker 也按空行
分段，于是 ``chunk.meta["paragraph"]`` 与 ``ParsedDocument.blocks`` 的下标在"段落未
超长"时一一对应。这条约定写在这里，是因为它是两层之间**唯一**的公共坐标——一旦
解析器自己拼了别的分隔符，页码就再也找不回来了。
"""

from __future__ import annotations

import importlib
import io
import os
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Tuple, runtime_checkable

from .errors import ParserUnavailableError, UnsupportedFormatError
from .models import Document

__all__ = (
    "DocxParser",
    "DocumentParser",
    "HtmlParser",
    "ParsedBlock",
    "ParsedDocument",
    "ParserRegistry",
    "PdfParser",
    "TextParser",
    "default_registry",
)

#: 缺依赖时给用户的那句话。放在常量里，保证四个解析器说的是同一件事。
EXTRAS_HINT = "pip install 'apexpilot-framework[parsers]'"

_BREAK_TAGS = frozenset({"p", "div", "li", "br", "tr", "section", "article", "blockquote", "pre"})
_SKIP_TAGS = frozenset({"script", "style", "head", "nav", "footer"})
_HEADING = re.compile(r"^h([1-6])$")


@dataclass(frozen=True)
class ParsedBlock:
    """解析出的一段文本 + 它在原文里的位置。

    ``locator`` 故意是自由字典而不是固定字段：``.txt`` 只有行号，``.pdf`` 只有页号，
    ``.docx`` 只有段落号，硬编一个公共结构会让每个解析器都在填自己用不上的字段。
    """

    text: str
    locator: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("ParsedBlock.text 不能为空：空块进库只会污染检索")
        object.__setattr__(self, "locator", dict(self.locator))


@dataclass(frozen=True)
class ParsedDocument:
    """解析结果。

    ``text`` **必须**由 ``blocks`` 拼出来，不能直接用原始字节的某种解码结果——
    两者一旦不同，段落序号与页码的对应关系就断了（见模块文档）。
    """

    text: str
    blocks: Tuple[ParsedBlock, ...]
    parser: str = ""
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "blocks", tuple(self.blocks))
        object.__setattr__(self, "meta", dict(self.meta))

    @classmethod
    def from_blocks(
        cls,
        blocks: List[ParsedBlock],
        *,
        parser: str,
        meta: Optional[Mapping[str, Any]] = None,
    ) -> "ParsedDocument":
        return cls(
            text="\n\n".join(block.text for block in blocks),
            blocks=tuple(blocks),
            parser=parser,
            meta=dict(meta or {}),
        )

    def as_document(self, doc_id: str, title: str) -> Document:
        """转成 ``KnowledgeBase.ingest`` 能吃的 ``Document``。

        locator 按段落序号放进 ``meta["locators"]``：入库后
        ``chunk.meta["paragraph"]`` 就是回查页码 / 行号的索引。
        """
        return Document(
            doc_id=doc_id,
            title=title,
            text=self.text,
            meta={
                **self.meta,
                "parser": self.parser,
                "locators": [dict(block.locator) for block in self.blocks],
            },
        )


@runtime_checkable
class DocumentParser(Protocol):
    """一个格式的解析器。

    ``parse`` 必须是**纯函数**：同样的字节必得同样的 blocks。否则同一份文档解析两次
    会得到不同的段落划分，chunk id 也就不再稳定，重复入库变成"换了一批块"。
    """

    name: str
    extensions: Tuple[str, ...]

    def parse(self, data: bytes, *, filename: str = "") -> ParsedDocument: ...


# ---------------------------------------------------------------- 内置实现
def _decode(data: bytes, filename: str = "") -> str:
    """按 UTF-8 解码，失败再试 GBK（国内存量文档一大半是 GBK）。"""
    for encoding in ("utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise UnsupportedFormatError(f"无法解码 {filename or '输入'}：既不是 UTF-8 也不是 GB18030")


class TextParser:
    """``.txt`` / ``.md``：按空行分段，记行号与 Markdown 标题。"""

    name = "text"
    extensions = (".txt", ".md", ".markdown")

    def parse(self, data: bytes, *, filename: str = "") -> ParsedDocument:
        text = _decode(data, filename)
        blocks: List[ParsedBlock] = []
        buffer: List[str] = []
        start_line = 0
        heading = ""

        def flush() -> None:
            nonlocal start_line
            if not buffer:
                return
            locator: Dict[str, Any] = {"line": start_line}
            if heading:
                locator["heading"] = heading
            blocks.append(ParsedBlock(text=" ".join(buffer), locator=locator))
            buffer.clear()
            start_line = 0

        for number, raw in enumerate(text.splitlines(), start=1):
            stripped = raw.strip()
            if stripped.startswith("#"):
                flush()
                heading = stripped.lstrip("#").strip()
                blocks.append(
                    ParsedBlock(text=heading, locator={"line": number, "heading": heading})
                )
                continue
            if not stripped:
                flush()
                continue
            if not buffer:
                start_line = number
            buffer.append(stripped)
        flush()
        return ParsedDocument.from_blocks(
            blocks, parser=self.name, meta={"format": "text", "lines": len(text.splitlines())}
        )


class _HtmlCollector(HTMLParser):
    """把 HTML 摊平成「标题路径 + 段落」。跳掉脚本与导航。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: List[ParsedBlock] = []
        self._path: List[str] = []
        self._buffer: List[str] = []
        self._skip = 0
        self._heading_level = 0
        self._paragraph = 0

    def _flush(self) -> None:
        text = " ".join(self._buffer).strip()
        self._buffer.clear()
        if not text:
            return
        if self._heading_level:
            level = self._heading_level
            # 同级或更高级标题出现时截断路径：H2 之后的 H2 不该挂在第一个 H2 下面
            del self._path[level - 1 :]
            self._path.append(text)
            self.blocks.append(ParsedBlock(text=text, locator={"heading": " > ".join(self._path)}))
            self._heading_level = 0
            self._paragraph = 0
            return
        self._paragraph += 1
        locator: Dict[str, Any] = {"paragraph": self._paragraph}
        if self._path:
            locator["heading"] = " > ".join(self._path)
        self.blocks.append(ParsedBlock(text=text, locator=locator))

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return
        match = _HEADING.match(tag)
        if match:
            self._flush()
            self._heading_level = int(match.group(1))
            return
        if tag in _BREAK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if _HEADING.match(tag):
            self._flush()
            return
        if tag in _BREAK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        stripped = data.strip()
        if stripped:
            self._buffer.append(stripped)


class HtmlParser:
    """``.html`` / ``.htm``：标准库 ``html.parser``，记标题路径与段落序号。"""

    name = "html"
    extensions = (".html", ".htm")

    def parse(self, data: bytes, *, filename: str = "") -> ParsedDocument:
        collector = _HtmlCollector()
        collector.feed(_decode(data, filename))
        collector.close()
        collector._flush()
        return ParsedDocument.from_blocks(
            collector.blocks, parser=self.name, meta={"format": "html"}
        )


def _load(module: str) -> Any:
    """惰性导入可选依赖。

    ``import apexpilot`` 时**不能**碰 pypdf / docx（装了 extra 也一样惰性加载），
    只有真的解析这类文件才 import。
    """
    try:
        return importlib.import_module(module)
    except ImportError as exc:  # pragma: no cover - 依赖是否安装取决于环境
        raise ParserUnavailableError(module, EXTRAS_HINT) from exc


class PdfParser:
    """``.pdf``：``pypdf``（extras），按页切块，locator 是页号（从 1 开始）。"""

    name = "pdf"
    extensions = (".pdf",)

    def __init__(self, loader: Optional[Callable[[str], Any]] = None) -> None:
        # loader 可注入：测试要能稳定模拟"没装 pypdf"，而不是靠环境碰运气
        self._loader = loader or _load

    def parse(self, data: bytes, *, filename: str = "") -> ParsedDocument:
        pypdf = self._loader("pypdf")
        reader = pypdf.PdfReader(io.BytesIO(data))
        blocks: List[ParsedBlock] = []
        for number, page in enumerate(reader.pages, start=1):
            page_text = (page.extract_text() or "").strip()
            if not page_text:
                continue
            # 页内再按空行分：一整页当一个块，检索会命中一大段无关内容
            for paragraph in re.split(r"\n\s*\n", page_text):
                piece = paragraph.strip()
                if piece:
                    blocks.append(ParsedBlock(text=piece, locator={"page": number}))
        return ParsedDocument.from_blocks(
            blocks, parser=self.name, meta={"format": "pdf", "pages": len(reader.pages)}
        )


class DocxParser:
    """``.docx``：``python-docx``（extras），按段落切块，locator 是段落序号。"""

    name = "docx"
    extensions = (".docx",)

    def __init__(self, loader: Optional[Callable[[str], Any]] = None) -> None:
        self._loader = loader or _load

    def parse(self, data: bytes, *, filename: str = "") -> ParsedDocument:
        docx = self._loader("docx")
        document = docx.Document(io.BytesIO(data))
        blocks: List[ParsedBlock] = []
        for number, paragraph in enumerate(document.paragraphs, start=1):
            text = (paragraph.text or "").strip()
            if not text:
                continue
            locator: Dict[str, Any] = {"paragraph": number}
            style = str(getattr(paragraph.style, "name", "") or "")
            if style.lower().startswith("heading"):
                locator["heading"] = text
            blocks.append(ParsedBlock(text=text, locator=locator))
        return ParsedDocument.from_blocks(blocks, parser=self.name, meta={"format": "docx"})


# ---------------------------------------------------------------- 注册表
class ParserRegistry:
    """扩展名 → 解析器。宿主可注册自己的实现（OCR、表格、Markdown 方言）。"""

    __slots__ = ("_by_extension",)

    def __init__(self) -> None:
        self._by_extension: Dict[str, DocumentParser] = {}

    def register(self, parser: DocumentParser, *, overwrite: bool = False) -> None:
        if not callable(getattr(parser, "parse", None)):
            raise TypeError("parser 必须实现 parse(data, *, filename=...)")
        extensions = tuple(str(ext).lower() for ext in getattr(parser, "extensions", ()))
        if not extensions:
            raise ValueError(f"解析器 {getattr(parser, 'name', '?')!r} 没有声明 extensions")
        for ext in extensions:
            if not ext.startswith("."):
                raise ValueError(f"扩展名必须以点开头，当前 {ext!r}")
            if ext in self._by_extension and not overwrite:
                existing = self._by_extension[ext].name
                # 静默覆盖会让"到底是谁在解析"取决于注册顺序，排查时只能猜
                raise ValueError(
                    f"扩展名 {ext} 已由 {existing!r} 占用；要替换请显式 overwrite=True"
                )
            self._by_extension[ext] = parser

    def parser_for(self, filename: str) -> DocumentParser:
        ext = os.path.splitext(filename or "")[1].lower()
        if not ext:
            raise UnsupportedFormatError(
                f"{filename or '输入'} 没有扩展名，无法判断格式；请显式指定解析器"
            )
        found = self._by_extension.get(ext)
        if found is None:
            raise UnsupportedFormatError(f"不支持 {ext}：可用 {sorted(self._by_extension)}")
        return found

    def parse(self, data: bytes, *, filename: str) -> ParsedDocument:
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError(f"data 必须是 bytes，当前 {type(data).__name__}")
        return self.parser_for(filename).parse(bytes(data), filename=filename)

    def extensions(self) -> Tuple[str, ...]:
        return tuple(sorted(self._by_extension))

    def parsers(self) -> Tuple[str, ...]:
        return tuple(sorted({parser.name for parser in self._by_extension.values()}))

    def __repr__(self) -> str:
        return f"ParserRegistry(formats={list(self.extensions())})"


def default_registry() -> ParserRegistry:
    """内置四件套。``.pdf`` / ``.docx`` 的**依赖**在 extras 里，注册本身不需要依赖。"""
    registry = ParserRegistry()
    for parser in (TextParser(), HtmlParser(), PdfParser(), DocxParser()):
        registry.register(parser)
    return registry
