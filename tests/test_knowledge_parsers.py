"""文档解析测试（Q-18.2）。

只测「解析这一层」与「解析结果喂进知识库后还找得回原文位置」两件事。检索质量由
``test_knowledge.py`` 负责——混在一起时，失败分不清是解析切错还是检索不准。

两条门禁断言在此：
1. 同一份文档解析两次，块序列与入库后的 chunk id **完全一致**；
2. 没装 extras 时解析 ``.pdf`` 报 ``parser_unavailable``，**不是**返回空文档。
"""

from __future__ import annotations

from typing import Tuple

import pytest

from apexpilot.adapters.embedding import HashingEmbedding
from apexpilot.adapters.vector import MemoryVectorStore
from apexpilot.modules.knowledge import (
    Document,
    DocxParser,
    KnowledgeBase,
    MemoryChunkStore,
    ParsedBlock,
    ParsedDocument,
    ParserRegistry,
    ParserUnavailableError,
    PdfParser,
    TextParser,
    UnsupportedFormatError,
    default_registry,
)


def make_kb() -> Tuple[KnowledgeBase, MemoryChunkStore]:
    """返回 store 引用：断言要看 chunk_id 与 meta，而 KnowledgeBase 不暴露读接口。"""
    store = MemoryChunkStore()
    kb = KnowledgeBase(
        embeddings=HashingEmbedding(dim=256),
        vectors=MemoryVectorStore(),
        chunks=store,
    )
    return kb, store


def missing_loader(module: str):
    """模拟「这个可选依赖没装」。"""
    raise ParserUnavailableError(module, "pip install 'apexpilot-framework[parsers]'")


# ---------------------------------------------------------------- 纯文本 / Markdown


def test_text_parser_keeps_line_and_heading() -> None:
    data = "# 部署\n\n先装依赖。\n\n再跑迁移。\n".encode()
    parsed = default_registry().parse(data, filename="deploy.md")

    assert [block.text for block in parsed.blocks] == ["部署", "先装依赖。", "再跑迁移。"]
    assert parsed.blocks[0].locator == {"line": 1, "heading": "部署"}
    assert parsed.blocks[1].locator == {"line": 3, "heading": "部署"}
    assert parsed.blocks[2].locator == {"line": 5, "heading": "部署"}


def test_text_is_built_from_blocks_not_from_raw_decode() -> None:
    """``text`` 必须由 blocks 拼出来，两层坐标才对得上。"""
    parsed = TextParser().parse("甲\n\n乙".encode(), filename="a.txt")
    assert parsed.text == "\n\n".join(block.text for block in parsed.blocks)
    assert len(parsed.text.split("\n\n")) == len(parsed.blocks)


def test_parse_twice_is_identical() -> None:
    """解析是纯函数：同样的字节必得同样的块。"""
    data = "# A\n\n内容一\n\n内容二\n".encode()
    first = default_registry().parse(data, filename="a.md")
    second = default_registry().parse(data, filename="a.md")
    assert first == second


def test_gbk_fallback() -> None:
    """国内存量文档一大半是 GBK，解不出来就当解码失败。"""
    parsed = TextParser().parse("部署说明：先装依赖。".encode("gb18030"), filename="a.txt")
    assert parsed.blocks[0].text == "部署说明：先装依赖。"


def test_undecodable_bytes_raise() -> None:
    with pytest.raises(UnsupportedFormatError):
        TextParser().parse(b"\xff\xfe\xff\xfe", filename="a.txt")


# ---------------------------------------------------------------- HTML


def test_html_keeps_heading_path_and_paragraph_index() -> None:
    html = b"<h1>Guide</h1><p>Lead.</p><h2>Setup</h2><p>Step one.</p><p>Step two.</p>"
    parsed = default_registry().parse(html, filename="a.html")

    assert [block.text for block in parsed.blocks] == [
        "Guide",
        "Lead.",
        "Setup",
        "Step one.",
        "Step two.",
    ]
    assert parsed.blocks[0].locator == {"heading": "Guide"}
    assert parsed.blocks[1].locator == {"paragraph": 1, "heading": "Guide"}
    assert parsed.blocks[2].locator == {"heading": "Guide > Setup"}
    # 新标题下段落号重新计数：否则「Guide > Setup 第 2 段」会指向 Guide 下的段落
    assert parsed.blocks[3].locator == {"paragraph": 1, "heading": "Guide > Setup"}
    assert parsed.blocks[4].locator == {"paragraph": 2, "heading": "Guide > Setup"}


def test_html_skips_script_and_nav() -> None:
    html = b"<nav>menu</nav><p>body</p><script>var a=1</script><footer>copyright</footer>"
    parsed = default_registry().parse(html, filename="a.htm")
    assert [block.text for block in parsed.blocks] == ["body"]


def test_html_sibling_heading_truncates_path() -> None:
    html = b"<h1>A</h1><h2>B</h2><h2>C</h2><p>t</p>"
    parsed = default_registry().parse(html, filename="a.html")
    assert parsed.blocks[-1].locator == {"paragraph": 1, "heading": "A > C"}


# ---------------------------------------------------------------- 注册表


def test_unknown_extension_rejected() -> None:
    with pytest.raises(UnsupportedFormatError) as excinfo:
        default_registry().parse(b"x", filename="a.xyz")
    assert excinfo.value.code == "unsupported_format"
    assert ".pdf" in str(excinfo.value)


def test_missing_extension_rejected() -> None:
    with pytest.raises(UnsupportedFormatError):
        default_registry().parse(b"x", filename="README")


def test_registry_rejects_silent_override() -> None:
    registry = ParserRegistry()
    registry.register(TextParser())
    with pytest.raises(ValueError, match="overwrite=True"):
        registry.register(TextParser())
    registry.register(TextParser(), overwrite=True)


def test_registry_rejects_extension_without_dot() -> None:
    class Bad:
        name = "bad"
        extensions = ("txt",)

        def parse(self, data, *, filename=""):
            raise AssertionError("不该被调用")

    with pytest.raises(ValueError, match="点开头"):
        ParserRegistry().register(Bad())


def test_parse_requires_bytes() -> None:
    with pytest.raises(TypeError):
        default_registry().parse("文本", filename="a.md")  # type: ignore[arg-type]


def test_empty_block_rejected() -> None:
    """空块进库只会污染检索。"""
    with pytest.raises(ValueError):
        ParsedBlock(text="   ")


# ---------------------------------------------------------------- 缺依赖（门禁断言 2）


def test_pdf_without_dependency_reports_parser_unavailable() -> None:
    parser = PdfParser(loader=missing_loader)
    with pytest.raises(ParserUnavailableError) as excinfo:
        parser.parse(b"%PDF-1.4 fake", filename="a.pdf")
    assert excinfo.value.code == "parser_unavailable"
    assert "[parsers]" in str(excinfo.value)
    assert excinfo.value.module == "pypdf"


def test_docx_without_dependency_reports_parser_unavailable() -> None:
    parser = DocxParser(loader=missing_loader)
    with pytest.raises(ParserUnavailableError) as excinfo:
        parser.parse(b"PK fake", filename="a.docx")
    assert excinfo.value.module == "docx"


def test_parser_unavailable_is_knowledge_error() -> None:
    """能和「格式不支持」区分开：一个是环境问题，一个是输入问题。"""
    from apexpilot.modules.knowledge import KnowledgeError

    assert issubclass(ParserUnavailableError, KnowledgeError)
    assert ParserUnavailableError.code != UnsupportedFormatError.code


# ---------------------------------------------------------------- 与知识库衔接（门禁断言 1）


async def test_ingest_twice_yields_identical_chunk_ids() -> None:
    parsed = default_registry().parse("# A\n\n内容一\n\n内容二\n".encode(), filename="a.md")
    document = parsed.as_document("doc-a", "A")

    first, first_store = make_kb()
    await first.ingest(document)
    second, second_store = make_kb()
    await second.ingest(document)

    first_ids = [chunk.chunk_id for chunk in first_store.list("doc-a")]
    second_ids = [chunk.chunk_id for chunk in second_store.list("doc-a")]
    assert first_ids == second_ids
    assert first_ids  # 别用「两个空列表相等」证明幂等


async def test_ingest_keeps_locators_for_traceback() -> None:
    parsed = default_registry().parse("# A\n\n内容一\n\n内容二\n".encode(), filename="a.md")
    document = parsed.as_document("doc-a", "A")
    kb, store = make_kb()
    await kb.ingest(document)

    chunks = store.list("doc-a")
    assert chunks[0].meta["parser"] == "text"
    locators = chunks[0].meta["locators"]
    assert locators == [
        {"line": 1, "heading": "A"},
        {"line": 3, "heading": "A"},
        {"line": 5, "heading": "A"},
    ]
    # chunk 自带的 paragraph 序号是回查 locator 的索引
    assert chunks[0].meta["paragraph"] == 0
    assert locators[chunks[0].meta["paragraph"]]["line"] == 1


async def test_as_document_carries_meta() -> None:
    parsed = ParsedDocument.from_blocks(
        [ParsedBlock(text="x", locator={"page": 2})], parser="pdf", meta={"pages": 9}
    )
    document = parsed.as_document("doc-b", "B")
    assert isinstance(document, Document)
    assert document.text == "x"
    assert document.meta["pages"] == 9
    assert document.meta["parser"] == "pdf"
    assert document.meta["locators"] == [{"page": 2}]


def test_default_registry_covers_four_formats() -> None:
    registry = default_registry()
    assert registry.parsers() == ("docx", "html", "pdf", "text")
    for ext in (".md", ".txt", ".html", ".pdf", ".docx"):
        assert ext in registry.extensions()


# ---------------------------------------------------------------- 真依赖路径（装了 extras 才跑）
#
# 这两条在没装 ``pypdf`` / ``python-docx`` 的环境里会被跳过——**跳过不是通过**，
# 它只是把「库的真实调用约定对不对」这件事推迟到装了 extras 的环境（CI 装了就跑）。
# 上面用注入 loader 的用例只证明「缺依赖时报得对」，不证明「依赖在时解析得对」。


def test_docx_real_extraction() -> None:
    docx = pytest.importorskip("docx", reason="未安装 parsers extras")
    import io

    document = docx.Document()
    document.add_heading("部署手册", level=1)
    document.add_paragraph("先装依赖。")
    document.add_paragraph("再跑迁移。")
    buffer = io.BytesIO()
    document.save(buffer)

    parsed = default_registry().parse(buffer.getvalue(), filename="a.docx")

    texts = [block.text for block in parsed.blocks]
    assert texts == ["部署手册", "先装依赖。", "再跑迁移。"]
    assert parsed.blocks[0].locator["heading"] == "部署手册"
    # add_heading 之后空段落会被跳过，段落序号是 docx 里的真实序号
    assert [block.locator["paragraph"] for block in parsed.blocks] == [1, 2, 3]


def test_pdf_real_path_parses_pages() -> None:
    pypdf = pytest.importorskip("pypdf", reason="未安装 parsers extras")
    import io

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)

    parsed = default_registry().parse(buffer.getvalue(), filename="a.pdf")

    # 空白页没有文本层：不产出块，但页数要如实记录（不能把"无文字"当成"解析失败"）
    assert parsed.blocks == ()
    assert parsed.meta["pages"] == 1
