"""系统提示预算截断：优先退到句子/段落边界，退得太狠就硬截。"""
from apexpilot.agentkit.prompt import PromptTemplate, apply_budget


def test_不超预算原样返回():
    text = "第一句。第二句。"
    assert apply_budget(text, 100) == text
    assert apply_budget(text, None) == text


def test_回退到句子边界并带上标记():
    text = "第一段说明。" * 20  # 120 字
    out = apply_budget(text, 60, suffix="…")
    assert len(out) <= 60
    assert out.endswith("…")
    # 退到「。」之后，不会切出半句话
    assert "第一段说明" in out


def test_退得太多不如硬截():
    # 只有一个分隔符且落在 10% 处 → 不满足 60% 阈值，直接硬截
    text = "很短的头部。" + "后" * 200
    out = apply_budget(text, 100, suffix="…", min_keep_ratio=0.6)
    assert len(out) <= 100
    assert out.startswith("很短的头部。")


def test_标记长度计入预算():
    text = "内容" * 100
    suffix = "\n\n…（系统提示超出预算，已截断）"
    out = apply_budget(text, 50, suffix=suffix)
    assert len(out) <= 50


def test_模板预算走同一实现():
    template = PromptTemplate(text="前缀。" * 50, max_system_chars=40)
    rendered = template.render()
    assert len(rendered) <= 40
    assert "已截断" in rendered
