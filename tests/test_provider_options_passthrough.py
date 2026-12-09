"""请求参数透传。

通用参数（temperature 等）和供应商私有参数（enable_thinking / thinking_budget /
search_options …）都要能传给供应商。私有参数没法在 SDK 里枚举——各家名字和含义
都不同，硬编码等于把 SDK 绑死在某几家的当前版本上。
"""

from __future__ import annotations

from apexpilot.agentkit.message import Message
from apexpilot.providers.openai_compat import OpenAICompatibleProvider


def _provider() -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(api_key="k", model="m", vendor="v", base_url="https://x/v1")


def _body(options: dict) -> dict:
    return _provider()._payload([Message.user("hi")], (), options)


class TestPassthrough:
    def test_common_params(self):
        body = _body({"temperature": 0.3, "max_tokens": 100, "top_p": 0.9})
        assert body["temperature"] == 0.3
        assert body["max_tokens"] == 100
        assert body["top_p"] == 0.9

    def test_vendor_private_params(self):
        body = _body({"enable_thinking": True, "thinking_budget": 2048, "search_options": {"x": 1}})
        assert body["enable_thinking"] is True
        assert body["thinking_budget"] == 2048
        assert body["search_options"] == {"x": 1}

    def test_none_values_dropped(self):
        """没设的参数不该以 null 发出去——有些供应商会当成显式清空。"""
        body = _body({"temperature": None})
        assert "temperature" not in body


class TestReservedKeys:
    def test_stream_cannot_be_disabled(self):
        """形状由适配器保证：stream 恒为 True。"""
        assert _body({"stream": False})["stream"] is True

    def test_model_cannot_be_overridden(self):
        assert _body({"model": "evil"})["model"] == "m"

    def test_stream_options_preserved(self):
        assert _body({"stream_options": {"include_usage": False}})["stream_options"] == {
            "include_usage": True
        }

    def test_messages_not_overridden(self):
        body = _body({"messages": [{"role": "system", "content": "x"}]})
        assert body["messages"][0]["role"] == "user"
