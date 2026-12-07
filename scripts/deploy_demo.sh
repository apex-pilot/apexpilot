#!/usr/bin/env bash
#
# 把「workbench 静态产物 + demo_server」部署到演示机。
#
# 演示机的组织方式（与本次部署一致，改机器时同步改这里）：
#   /www/wwwroot/apexpilot-sdk/          ← 站点根，nginx 直接指这里
#   ├── workbench/dist/                  ← 前端（nginx root）
#   ├── docs/                            ← 能力文档（/docs/ 直接读 markdown）
#   ├── apexpilot-framework/src/         ← SDK 源码（PYTHONPATH 指向它，不装包）
#   └── examples/demo_server/            ← 演示后端（systemd: apexpilot-sdk-demo）
#
# 为什么不用 pip 安装：SDK 核心零第三方依赖，PYTHONPATH 直跑就够。
# 省掉 venv、pip、网络，也省掉「线上装了个和源码不一样的版本」这类问题。
#
# 用法：
#   ./scripts/deploy_demo.sh                    # 默认机器
#   APEX_DEMO_HOST=root@1.2.3.4 ./scripts/deploy_demo.sh
#
set -euo pipefail

HOST="${APEX_DEMO_HOST:-root@101.43.164.66}"
DEST="${APEX_DEMO_DEST:-/www/wwwroot/apexpilot-sdk}"
SERVICE="${APEX_DEMO_SERVICE:-apexpilot-sdk-demo}"
PORT="${APEX_DEMO_PORT:-8095}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
TARBALL=/tmp/apexpilot-sdk-deploy.tar.gz

echo "== 1/4 门禁（不通过就不发）=="
./scripts/ci.sh

echo "== 2/4 构建 workbench =="
( cd workbench && npm run build )

echo "== 3/4 打包 =="
rm -f "$TARBALL"
tar czf "$TARBALL" \
  apexpilot-framework/src \
  apexpilot-framework/pyproject.toml \
  apexpilot-framework/README.md \
  examples/demo_server \
  examples/demo_plugins \
  workbench/dist \
  docs \
  --exclude='__pycache__' --exclude='*.pyc'
ls -lh "$TARBALL" | awk '{print "  包大小:", $5}'

echo "== 4/4 上传并重启（只替换内容目录，不动 nginx 与 systemd 配置）=="
scp -o StrictHostKeyChecking=no "$TARBALL" "$HOST:/tmp/"
ssh -o StrictHostKeyChecking=no "$HOST" "set -e
  mkdir -p '$DEST'
  rm -rf '$DEST/workbench/dist' '$DEST/docs' '$DEST/apexpilot-framework/src' '$DEST/examples'
  tar xzf /tmp/apexpilot-sdk-deploy.tar.gz -C '$DEST'
  systemctl restart '$SERVICE'
  sleep 3
  systemctl is-active '$SERVICE'
  curl -s -m 5 'http://127.0.0.1:$PORT/healthz'
  echo
"

echo "✓ 部署完成。自检："
echo "  curl -H 'Host: sdk.itstudy.vip' http://127.0.0.1/demo/healthz"
