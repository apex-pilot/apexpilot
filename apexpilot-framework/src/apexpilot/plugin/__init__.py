"""插件作者可见的运行时 API

与 :mod:`apexpilot.kernel.plugin` 的区别：那个是**装载器**（把打包好的插件
装配进一个 ``AppContext``，面向框架宿主）；本包是**插件进程内的运行时**
（``@tool`` 装饰器、``Ctx`` 上下文、执行入口 ``runner``），面向写插件的人。

宿主侧通常把它再导出成自己的插件包名（例如 ``apexpilot_ext``），插件代码因此
只依赖一个短名字；但实现只有这一份，容器、客户端本机、宿主内嵌三种执行形态
共用。

    from apexpilot.plugin import tool, Ctx

    @tool(desc="两数相加")
    def add(a: int, b: int) -> int:
        return a + b
"""

from .context import Ctx, HttpClient, HttpResponse, PluginError
from .tool import TOOL_REGISTRY, PluginToolDef, ToolDef, build_schema, tool

__all__ = [
    "Ctx",
    "HttpClient",
    "HttpResponse",
    "PluginError",
    "TOOL_REGISTRY",
    "PluginToolDef",
    "ToolDef",
    "build_schema",
    "tool",
]
