"""``python -m demo_server`` 入口。"""

from __future__ import annotations

import os

from .app import build
from .asgi_server import serve


def main() -> None:
    bundle = build()
    port = int(os.environ.get("APEX_DEMO_PORT", "8000"))

    print("=" * 64)
    print("ApexPilot demo（仅供本地联调，不要部署到生产）")
    print("=" * 64)
    print(f"  secret      {bundle.secret[:8]}…（每次启动随机，重启后旧 token 失效）")
    print("  取 token    curl -s -X POST localhost:8000/auth/dev-token \\")
    print('                     -H \'content-type: application/json\' \\')
    print('                     -d \'{"sub":"alice","scopes":["chat"]}\'')
    print("  查身份      curl -s localhost:8000/auth/whoami -H 'authorization: Bearer <token>'")
    print("  查用量      curl -s localhost:8000/usage -H 'authorization: Bearer <token>'")
    print("=" * 64)

    serve(bundle.app, port=port)


if __name__ == "__main__":
    main()
