#!/usr/bin/env bash
# NetOps Toolkit 单文件打包脚本。
#
# 用法:
#   ./packaging/build.sh          # 打包 GUI + 引擎两个单文件
#   ./packaging/build.sh gui       # 只打包 GUI
#   ./packaging/build.sh engine    # 只打包监控引擎
#
# 产物统一落在 dist/。macOS TCC 会拦截 PyInstaller 的默认缓存目录
# （~/Library/Application Support/pyinstaller），因此显式把缓存引到 /tmp。

set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$PWD"
TARGET="${1:-all}"

# venv 必须已存在；没有就直接停，避免误用系统 Python 打出一个跑不动的包。
if [ ! -x ".venv/bin/python" ]; then
    echo "错误：找不到 .venv/bin/python。请先执行："
    echo "  PYENV_VERSION=3.11.9 python -m venv .venv && source .venv/bin/activate"
    echo "  pip install -e '.[dev]' pyinstaller"
    exit 1
fi
PY=".venv/bin/python"

CACHE="${NETOPS_PYI_CACHE:-/tmp/netops-pyi-cache}"
export PYINSTALLER_CONFIG_DIR="$CACHE"
export NETOPS_SPEC_ROOT="$ROOT"
mkdir -p "$CACHE"

echo "==> 清理旧产物"
rm -rf build dist

build_gui() {
    echo "==> 打包 GUI（dist/netops）"
    "$PY" -m PyInstaller packaging/netops.spec \
        --distpath dist --workpath build --noconfirm --clean
}

build_engine() {
    echo "==> 打包监控引擎（dist/netmon）"
    "$PY" -m PyInstaller packaging/netmon.spec \
        --distpath dist --workpath build --noconfirm --clean
}

case "$TARGET" in
    gui)    build_gui ;;
    engine) build_engine ;;
    all)    build_gui; build_engine ;;
    *)      echo "用法: $0 [gui|engine|all]"; exit 1 ;;
esac

echo
echo "==> 打包完成："
ls -lh dist/