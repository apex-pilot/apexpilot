"""宿主侧参考样例 —— **都不属于 SDK**。

正文里反复强调「不内置任何具体供应商」，所以这两类代码只作为示例存在：

- ``deepseek.py``：**供应商适配**。实现 ``BaseModelProvider``，把某个厂商的 wire
  格式翻译成 SDK 的 ``ModelChunk``（分片 tool_calls、usage 口径都在这一层还原）。
- ``gateway_provider.py``：**接入网关**。不碰任何供应商代码，只把
  ``(principal, route)`` 绑进 ``ModelProvider`` 形状，让 agent 的每次模型调用都
  经过准入与记账；文件里给出档 2 / 档 1 / 档 0 三种写法对照。

两者也一起给真机验收脚本（``examples/verify_agent_run.py``）用。
"""

from .deepseek import DeepSeekProvider

__all__ = ("DeepSeekProvider",)
