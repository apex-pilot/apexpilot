"""宿主实现 ``ModelProvider`` 的参考样例。

目录里的实现**不属于 SDK**：正文里反复强调「不内置任何具体供应商」，所以适配器只
作为示例存在，同时给真机验收脚本（``examples/verify_agent_run.py``）用。
"""

from .deepseek import DeepSeekProvider

__all__ = ("DeepSeekProvider",)
