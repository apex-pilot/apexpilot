"""用已有 JSON Schema 构造工具（ToolSpec.from_schema）。

宿主常有一批工具：schema 手写在注册表里、handler 只收一个 params dict
（``async def handler(params: dict) -> dict``）。这类工具走不了 from_function——
签名里没有参数信息，推导出来是个空对象，模型看不到任何字段。

server 侧的 60+ 个工具全是这个形态，所以这是「server 接入 SDK」的必需适配器：
不提供它，就必须逐个改写函数签名。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.tool import ToolError, ToolSpec

SCHEMA = {
    "type": "object",
    "properties": {
        "url": {"type": "string", "description": "目标地址"},
        "limit": {"type": "integer"},
    },
    "required": ["url"],
}


async def _params_handler(params):
    """只收一个 dict 的 handler，和 server 侧一致。"""
    return {"url": params.get("url"), "limit": params.get("limit", 10)}


def _kwargs_handler(*, url, limit=10):
    return {"url": url, "limit": limit}


class TestFromSchema:
    def test_builds_spec(self):
        spec = ToolSpec.from_schema(
            _params_handler, id="builtin.web_fetch", parameters=SCHEMA, description="抓网页"
        )
        assert spec.id == "builtin.web_fetch"
        assert spec.name == "builtin__web_fetch"
        assert spec.description == "抓网页"

    def test_schema_is_the_one_provided(self):
        """不重新推导——宿主写的是什么就是什么。"""
        spec = ToolSpec.from_schema(
            _params_handler, id="builtin.web_fetch", parameters=SCHEMA
        )
        assert spec.schema()["parameters"]["properties"] == SCHEMA["properties"]
        assert spec.schema()["parameters"]["required"] == ["url"]

    def test_rejects_empty_schema(self):
        """空 parameters 会让模型看不到任何字段，构造期就拒绝。"""
        with pytest.raises(ToolError, match="必须是完整的 JSON Schema"):
            ToolSpec.from_schema(_params_handler, id="builtin.x", parameters={})

    def test_rejects_non_mapping_schema(self):
        with pytest.raises(ToolError):
            ToolSpec.from_schema(_params_handler, id="builtin.x", parameters="oops")


class TestPassParams:
    @pytest.mark.asyncio
    async def test_pass_params_true_passes_dict(self):
        """默认形态：整包传一个 dict。"""
        spec = ToolSpec.from_schema(
            _params_handler, id="builtin.web_fetch", parameters=SCHEMA
        )
        result = await spec.ainvoke({"url": "https://example.com", "limit": 5})
        assert result.ok is True
        assert result.value == {"url": "https://example.com", "limit": 5}

    @pytest.mark.asyncio
    async def test_pass_params_false_expands_kwargs(self):
        spec = ToolSpec.from_schema(
            _kwargs_handler, id="builtin.web_fetch", parameters=SCHEMA, pass_params=False
        )
        result = await spec.ainvoke({"url": "https://example.com", "limit": 5})
        assert result.ok is True
        assert result.value == {"url": "https://example.com", "limit": 5}

    def test_default_accepts_params_style_handler(self):
        """不传 pass_params 时按 params 形态调用——宿主工具九成是这种。"""
        spec = ToolSpec.from_schema(_params_handler, id="builtin.x", parameters=SCHEMA)
        import asyncio

        assert asyncio.run(spec({"url": "u"})) == {"url": "u", "limit": 10}


class TestValidationStillWorks:
    @pytest.mark.asyncio
    async def test_type_error_caught(self):
        """schema 校验照常生效——这是接进来的意义，不能因为 schema 是手写就跳过。"""
        spec = ToolSpec.from_schema(
            _params_handler, id="builtin.web_fetch", parameters=SCHEMA
        )
        result = await spec.ainvoke({"url": 123})
        assert result.ok is False
        assert "url" in (result.error or "")

    @pytest.mark.asyncio
    async def test_missing_required_caught(self):
        spec = ToolSpec.from_schema(
            _params_handler, id="builtin.web_fetch", parameters=SCHEMA
        )
        result = await spec.ainvoke({"limit": 3})
        assert result.ok is False

    @pytest.mark.asyncio
    async def test_handler_exception_becomes_result(self):
        async def boom(params):
            raise RuntimeError("炸了")

        spec = ToolSpec.from_schema(boom, id="builtin.boom", parameters=SCHEMA)
        # 必须给全必需参数，否则会先被 schema 校验拦下、走不到 handler
        result = await spec.ainvoke({"url": "u"})
        assert result.ok is False
        assert "炸了" in (result.error or "")


class TestDirectCall:
    def test_spec_is_still_callable(self):
        """from_schema 构造出来的也是 ToolSpec，__call__ 同样可用。"""
        spec = ToolSpec.from_schema(
            _params_handler, id="builtin.web_fetch", parameters=SCHEMA
        )
        import asyncio

        assert asyncio.run(spec({"url": "u"})) == {"url": "u", "limit": 10}
