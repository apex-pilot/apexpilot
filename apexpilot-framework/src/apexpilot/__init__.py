"""ApexPilot Framework。

对外入口分层：

- ``apexpilot.kernel``  —— 内核（零第三方依赖，必装）
- ``apexpilot.agentkit`` —— 自研 Agent 运行时
- ``apexpilot.gateway``  —— 接入层
- ``apexpilot.adapters`` —— 可替换实现
- ``apexpilot.modules``  —— 能力模块

本模块 import 时零副作用：不读环境变量、不建连接、不建 logger。
"""

__version__ = "0.1.0"

__all__ = ("__version__",)
