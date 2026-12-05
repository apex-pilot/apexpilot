#!/usr/bin/env bash
#
# 本地与 CI 共用的一套门禁。任一步失败即整体失败（set -e）。
#
# 目录布局（本脚本位于 sdk/scripts/）：
#
#   sdk/
#   ├── apexpilot-framework/   ← 包本体：只有 src/、pyproject.toml、README
#   ├── tests/                 ← 所有测试
#   ├── spike/                 ← 历史验证脚本（不参与门禁）
#   ├── scripts/               ← 本脚本与冒烟脚本
#   └── pyproject.toml         ← 工具配置锚点（ruff / pytest），不是包
#
# 四步的顺序有理由，别随意调换：
#   1. ruff   —— 最快，语法/风格问题没必要等到跑完测试
#   2. pytest —— 源码目录下的行为正确性
#   3. wheel  —— 证明打包配置能产出产物
#   4. 洁净环境安装 + 冒烟 —— 证明「装出来的包」能用
#
# 前两步在源码树上跑，后两步必须离开源码树：只有这样才能暴露打包漏子包、
# 遗漏 py.typed、依赖漏声明这类「源码能跑、装完就废」的问题。
#
# 用法：
#   ./scripts/ci.sh                   # 全跑
#   SKIP_INSTALL=1 ./scripts/ci.sh    # 只跑 lint + 测试（无 uv 环境时）

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # → sdk/
cd "$ROOT"
PKG="$ROOT/apexpilot-framework"

PY_MINOR_TARGET="3.11"

# 解释器优先级：PYTHON 环境变量 > sdk/.venv > 包目录 .venv > 系统 python3。
# 系统自带的 python3 常常是 3.9（低于 requires-python），跑到 pytest 才报错太浪费，
# 所以这里先验版本、再开工。
if [[ -z "${PYTHON:-}" ]]; then
  if [[ -x "$ROOT/.venv/bin/python" ]]; then
    PYTHON="$ROOT/.venv/bin/python"
  elif [[ -x "$PKG/.venv/bin/python" ]]; then
    PYTHON="$PKG/.venv/bin/python"
  else
    PYTHON="python3"
  fi
fi

if ! "$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "✗ $PYTHON 低于 Python ${PY_MINOR_TARGET}（当前 $("$PYTHON" -V 2>&1)）。" >&2
  echo "  先建一个：uv venv --python $PY_MINOR_TARGET .venv && \\" >&2
  echo "            uv pip install --python .venv/bin/python -e './apexpilot-framework[dev,test]'" >&2
  echo "  或者用 PYTHON=/path/to/python3.11 ./scripts/ci.sh 指定解释器" >&2
  exit 1
fi

step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

step "1/4 ruff（E/F/I + T10 禁止日志插值 + T20 禁止 print）"
# 只查「我们维护的代码」，spike/ 是历史归档，故意不进这道门
RUFF_TARGETS=("$PKG/src" "$ROOT/tests" "$ROOT/scripts")
if command -v ruff >/dev/null 2>&1; then
  ruff check "${RUFF_TARGETS[@]}"
elif command -v uv >/dev/null 2>&1; then
  uv run --quiet --with ruff ruff check "${RUFF_TARGETS[@]}"
else
  echo "✗ 既没有 ruff 也没有 uv，先装一个（uv 会自动拉 ruff）" >&2
  exit 1
fi

step "2/4 pytest"
# cwd 是 sdk/，配置取自 sdk/pyproject.toml（testpaths=tests, pythonpath=包内 src）
"$PYTHON" -m pytest -q

if [[ "${SKIP_INSTALL:-0}" == "1" ]]; then
  step "跳过 3/4、4/4（SKIP_INSTALL=1）"
  exit 0
fi

step "3/4 构建 wheel"
rm -rf "$PKG/build" "$PKG/dist"
# uv 建的 venv 默认不带 pip，所以能用 uv 就不用 pip；两者产出的 wheel 一致
if command -v uv >/dev/null 2>&1; then
  ( cd "$PKG" && uv build --wheel --out-dir dist >/dev/null )
else
  ( cd "$PKG" && "$PYTHON" -m pip wheel --quiet --no-deps --wheel-dir dist . )
fi
WHEEL="$(ls "$PKG"/dist/*.whl)"
echo "产物：$WHEEL"

step "4/4 洁净环境安装 + G-SDK-3 冒烟（Python ${PY_MINOR_TARGET}）"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

if command -v uv >/dev/null 2>&1; then
  uv venv --quiet --python "$PY_MINOR_TARGET" "$TMP_DIR/venv"
  uv pip install --quiet --python "$TMP_DIR/venv/bin/python" "$WHEEL"
else
  "$PYTHON" -m venv "$TMP_DIR/venv"
  "$TMP_DIR/venv/bin/python" -m pip install --quiet --no-index "$WHEEL"
fi

# 在临时目录里执行：确保不依赖 cwd，也不靠仓库里的 conftest / pythonpath
(
  cd "$TMP_DIR"
  "$TMP_DIR/venv/bin/python" "$ROOT/scripts/smoke_install.py"
)

step "全部门禁通过"
