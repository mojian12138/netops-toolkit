#!/usr/bin/env bash
# NetOps Toolkit single-file build script.
#
# Usage:
#   ./packaging/build.sh            # build GUI + engine + .app
#   ./packaging/build.sh gui         # GUI only
#   ./packaging/build.sh engine      # engine only
#
# Artifacts land in dist/. macOS TCC blocks PyInstaller's default cache dir
# (~/Library/Application Support/pyinstaller), so the cache is redirected to
# /tmp. Use NETOPS_PYI_CACHE to override.
#
# Python: uses NETOPS_PYTHON if set, else .venv/bin/python, else python3.
# Comments are ASCII-only on purpose: earlier versions had their Chinese
# comments mangled into invalid UTF-8 by an editor, which made bash abort
# with "unexpected EOF" before running a single line.

set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$PWD"
TARGET="${1:-all}"

pick_python() {
    if [ -n "${NETOPS_PYTHON:-}" ]; then
        printf '%s' "$NETOPS_PYTHON"
    elif [ -x ".venv/bin/python" ]; then
        printf '%s' ".venv/bin/python"
    else
        printf '%s' "python3"
    fi
}

PY="$(pick_python)"

if ! "$PY" -c 'import PyInstaller' 2>/dev/null; then
    echo "ERROR: PyInstaller not available for $PY"
    echo "Install it with: $PY -m pip install -e \".[dev]\" pyinstaller"
    exit 1
fi

CACHE="${NETOPS_PYI_CACHE:-/tmp/netops-pyi-cache}"
export PYINSTALLER_CONFIG_DIR="$CACHE"
export NETOPS_SPEC_ROOT="$ROOT"
mkdir -p "$CACHE"

# The .app icon must exist before bundling: PyInstaller silently produces an
# icon-less bundle otherwise, and that failure never shows up in the log.
ensure_icns() {
    if [ ! -f "packaging/netops.icns" ]; then
        echo "==> generating .icns (packaging/make_icns.py)"
        QT_QPA_PLATFORM=offscreen "$PY" packaging/make_icns.py || {
            echo "ERROR: icon generation failed"
            exit 1
        }
    fi
}

echo "==> cleaning old artifacts"
rm -rf build dist

build_gui() {
    echo "==> building GUI (dist/netops + dist/NetOps Toolkit.app)"
    "$PY" -m PyInstaller packaging/netops.spec \
        --distpath dist --workpath build --noconfirm --clean
}

build_engine() {
    echo "==> building engine (dist/netmon)"
    "$PY" -m PyInstaller packaging/netmon.spec \
        --distpath dist --workpath build --noconfirm --clean
}

case "$TARGET" in
    gui)    ensure_icns; build_gui ;;
    engine) build_engine ;;
    all)    ensure_icns; build_gui; build_engine ;;
    *)
        echo "usage: $0 [gui|engine|all]"
        exit 1
        ;;
esac

echo
echo "==> build complete:"
ls -lh dist/