"""``python -m demo_server`` 入口。

两个模式：

- 默认：起 HTTP 服务（含 MCP 的 Streamable 与旧版 SSE 两种传输）
- ``--mcp-stdio``：只跑 MCP 的 stdio 传输，协议走 stdout、日志走 stderr

std 模式刻意不打印任何启动横幅到 stdout——那里是协议通道，一行都不能进。
"""

from __future__ import annotations

import asyncio
import os
import sys

from apexpilot.gateway.mcp import serve_stdio

from .app import build, seed_demo
from .asgi_server import serve


def _run_stdio() -> None:
    """MCP stdio 模式。

    不灌种子数据：stdio 模式下每个请求是工具调用，预置知识库/记忆只会带来说不清的
    启动延迟，而工具本身（echo / now）不需要任何预置。
    """
    bundle = build()
    sys.stderr.write(
        f"[demo] MCP stdio 就绪：暴露 {len(bundle.mcp.exposed_tools)} 个工具"
        f"（{', '.join(bundle.mcp.exposed_tools)}）\n"
    )
    sys.stderr.flush()
    serve_stdio(bundle.mcp)


def main() -> None:
    if "--mcp-stdio" in sys.argv[1:]:
        _run_stdio()
        return

    bundle = build()
    seeded = asyncio.run(seed_demo(bundle))
    port = int(os.environ.get("APEX_DEMO_PORT", "8000"))

    print("=" * 64)
    print("ApexPilot demo（仅供本地联调，不要部署到生产）")
    print("=" * 64)
    print(f"  secret      {bundle.secret[:8]}…（每次启动随机，重启后旧 token 失效）")
    print("  取 token    curl -s -X POST localhost:8000/auth/dev-token \\")
    print('                     -H \'content-type: application/json\' \\')
    print('                     -d \'{"sub":"alice","scopes":["chat","admin"]}\'')
    print("  查身份      curl -s localhost:8000/auth/whoami -H 'authorization: Bearer <token>'")
    print("  查用量      curl -s localhost:8000/usage -H 'authorization: Bearer <token>'")
    print("  模型配置    GET/POST/DELETE /model/config（接自己的模型；不配则脚本 provider）")
    print(f"  知识库      预置 {seeded} 块；POST /knowledge/search 可检索")
    print("  MCP         POST /mcp（Streamable）· GET /sse + POST /messages（旧版）")
    print(
        f"              暴露 {len(bundle.mcp.exposed_tools)} 个工具："
        f"{', '.join(bundle.mcp.exposed_tools)}"
    )
    print("  MCP stdio   python -m demo_server --mcp-stdio")
    print("=" * 64)

    serve(bundle.app, port=port)


if __name__ == "__main__":
    main()
