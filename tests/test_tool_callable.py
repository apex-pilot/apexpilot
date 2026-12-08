"""@tool 装饰后仍可当普通函数调用。

之前的问题：``@tool`` 返回 ``ToolSpec``，而它没有 ``__call__``。于是

    @tool
    def add(a: int, b: int) -> int: ...

    add(1, 2)          # TypeError: 'ToolSpec' object is not callable
    await add.ainvoke({"a": 1, "b": 2})   # 只能这样

写个工具连测试都得拼 dict，而且 ``add.__name__`` / ``add.__doc__`` 也丢了——
日志里、失败信息里全是 ``ToolSpec``，看不出是哪个工具。
"""

from __future__ import annotations

import asyncio

import pytest

from apexpilot.agentkit.tool import (
    ToolArgumentError,
    ToolSpec,
    tool,
    validate_arguments,
)


@tool(id="builtin.add")
def add(a: int, b: int) -> int:
    """把两个数相加。"""
    return a + b


@tool(id="builtin.aadd")
async def aadd(a: int, b: int) -> int:
    """异步相加。"""
    return a + b


@tool(id="builtin.boom")
def boom() -> None:
    """总是失败。"""
    raise RuntimeError("工具内部炸了")


class TestDirectCall:
    def test_sync_callable(self):
        assert add(1, 2) == 3

    def test_sync_callable_with_kwargs(self):
        assert add(a=5, b=6) == 11

    def test_async_callable_returns_coroutine(self):
        result = aadd(3, 4)
        assert asyncio.run(result) == 7

    def test_does_not_validate_arguments(self):
        """直接调用是"当普通函数用"，参数错了就让 Python 自己报 TypeError。

        包成 ToolArgumentError 反而掩盖调用方自己的 bug——校验是 ainvoke 的事。
        """
        with pytest.raises(TypeError):
            add("不是数字")

    def test_exception_propagates(self):
        """工具内部异常原样上浮，不转成 ok=False。

        直接调用时调用方是"人写的代码"，不是模型，不该享受工具调用的容错语义。
        """
        with pytest.raises(RuntimeError, match="工具内部炸了"):
            boom()


class TestMetadataProxy:
    def test_name(self):
        assert add.__name__ == "add"

    def test_doc(self):
        """必须是原函数的说明，不是 ToolSpec 的类文档。"""
        assert (add.__doc__ or "").strip() == "把两个数相加。"

    def test_qualname(self):
        assert add.__qualname__.endswith("add")

    def test_wrapped_is_none_for_plain_function(self):
        """普通函数没被 wrap 过，``__wrapped__`` 就是 None（不能报 AttributeError）。

        这个代理留给 ``functools.wraps`` 过的函数——它们才有 ``__wrapped__`` 链。
        """
        assert add.__wrapped__ is None

    def test_unknown_attribute_still_raises(self):
        """只代理白名单，不能让 hasattr 什么都返回 True。"""
        assert hasattr(add, "definitely_not_here") is False
        with pytest.raises(AttributeError):
            _ = add.definitely_not_here


class TestAinvokeUnchanged:
    @pytest.mark.asyncio
    async def test_ainvoke_still_works(self):
        result = await add.ainvoke({"a": 5, "b": 6})
        assert result.ok is True
        assert result.value == 11

    @pytest.mark.asyncio
    async def test_ainvoke_validates(self):
        result = await add.ainvoke({"a": "不是数字", "b": 1})
        assert result.ok is False
        assert result.error

    @pytest.mark.asyncio
    async def test_ainvoke_wraps_exception(self):
        """走 ainvoke 时异常才转成 ok=False——这是给模型用的容错语义。"""
        result = await boom.ainvoke({})
        assert result.ok is False
        assert "炸了" in (result.error or "")

    @pytest.mark.asyncio
    async def test_ainvoke_async_tool(self):
        result = await aadd.ainvoke({"a": 1, "b": 1})
        assert result.value == 2


class TestSpecStillIntact:
    def test_is_tool_spec(self):
        assert isinstance(add, ToolSpec)

    def test_schema_generated(self):
        schema = add.schema()
        assert schema["name"] == "builtin__add"
        assert set(schema["parameters"]["properties"]) == {"a", "b"}

    def test_validate_arguments_rejects_bad_type(self):
        with pytest.raises(ToolArgumentError):
            validate_arguments(add, {"a": "x", "b": 1})
