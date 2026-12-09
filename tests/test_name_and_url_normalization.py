"""工具名清洗与 base_url 规范化。

两个都是「宿主不写、SDK 不写，就只能在线上以 400/404 的形式暴露」的细节。
server 侧本来各有一份实现，SDK 之前都没有。
"""

from __future__ import annotations

from typing import Any

import pytest

from apexpilot.agentkit.message import Message
from apexpilot.kernel.context import TOOL_NAME_MAX, flatten_tool_name
from apexpilot.providers.openai_compat import OpenAICompatibleProvider, normalize_base_url


class TestFlattenToolName:
    def test_keeps_convention(self):
        assert flatten_tool_name("builtin:web.fetch") == "builtin_web__fetch"

    def test_illegal_chars_replaced(self):
        assert flatten_tool_name("emoji😀name") == "emoji_name"
        assert "/" not in flatten_tool_name("a/b")

    def test_digit_start_gets_prefix(self):
        """OpenAI / DeepSeek 要求首字符是字母。"""
        assert flatten_tool_name("123abc") == "tool_123abc"

    def test_all_illegal_becomes_tool(self):
        assert flatten_tool_name("///") == "tool"
        assert flatten_tool_name("___") == "tool"

    def test_truncated_to_limit(self):
        assert len(flatten_tool_name("a" * 200)) == TOOL_NAME_MAX

    def test_prefix_added_before_truncation(self):
        """先截断再补前缀会得到 69 字符，撞穿硬校验——顺序不能反。"""
        name = "9" * 64
        result = flatten_tool_name(name)
        assert result.startswith("tool_")
        assert len(result) == TOOL_NAME_MAX

    def test_plugin_style_name_fits(self):
        """插件工具名 <owner>__<plugin>__<tool> 容易超长且可能以 uuid 数字开头。"""
        name = "3f2a1b4c-0000-4000-8000-000000000000__my_plugin__some_tool"
        result = flatten_tool_name(name)
        assert len(result) <= TOOL_NAME_MAX
        assert result[0].isalpha()


class TestNormalizeBaseUrl:
    def test_strips_chat_completions(self):
        assert (
            normalize_base_url("https://openrouter.ai/api/v1/chat/completions")
            == "https://openrouter.ai/api/v1"
        )

    def test_strips_completions(self):
        assert normalize_base_url("https://x/v1/completions") == "https://x/v1"

    def test_keeps_version_segment(self):
        assert normalize_base_url("https://api.openai.com/v1/") == "https://api.openai.com/v1"

    def test_plain_base_unchanged(self):
        assert normalize_base_url("https://x/v1") == "https://x/v1"

    def test_idempotent(self):
        once = normalize_base_url("https://x/v1/chat/completions")
        assert normalize_base_url(once) == once


class TestNoDoubleEndpoint:
    @pytest.mark.asyncio
    async def test_request_url_has_single_chat_completions(self):
        """用户填了完整端点，发出去的 URL 只能有一个 /chat/completions。"""
        def transport(body: dict) -> Any:
            return iter(
                [b'data: {"choices":[{"delta":{"content":"ok"}}]}\n', b"data: [DONE]\n"]
            )

        p = OpenAICompatibleProvider(
            api_key="k",
            model="m",
            vendor="v",
            base_url="https://openrouter.ai/api/v1/chat/completions",
            transport=transport,
        )
        assert p.base_url == "https://openrouter.ai/api/v1"
        async for _ in p.astream([Message.user("hi")]):
            pass

    def test_base_url_is_normalized_at_construction(self):
        """构造期就定型，不在每次请求里判断。"""
        p = OpenAICompatibleProvider(
            api_key="k", model="m", vendor="v",
            base_url="https://x/v1/chat/completions",
        )
        assert p.base_url == "https://x/v1"
