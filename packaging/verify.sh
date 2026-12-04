#!/usr/bin/env bash
# 打包产物验收脚本。用法: ./packaging/verify.sh [app|engine|all]
#
# 为什么要脚本化：打包失败往往是「构建成功但运行崩溃」（数据文件没进包、
# 图标缺失、依赖漏收），只在构建日志里看不出来。把启动、落库、退出、资源
# 检查固化成脚本，每次打包后跑一遍，几秒内拿到结论。

set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"
TARGET="${1:-all}"

fail=0
pass() { echo "  ✅ $1"; }
bad()  { echo "  ❌ $1"; fail=$((fail+1)); }

check_app() {
    local app="dist/NetOps Toolkit.app"
    local exe="$app/Contents/MacOS/netops"

    echo "== .app bundle =="
    [ -d "$app" ] || { bad "bundle 不存在：$app"; return; }
    pass "bundle 目录存在"

    [ -x "$exe" ] && pass "可执行文件存在且可运行" || bad "缺少可执行文件"

    if [ -f "$app/Contents/Resources/netops.icns" ]; then
        pass "icns 图标已进包（$(du -h "$app/Contents/Resources/netops.icns" | cut -f1)）"
    else
        bad "缺少 icns 图标——Dock/Finder 会显示默认图标"
    fi

    # Info.plist 关键项：缺 NSHighResolutionCapable 会让 Retina 界面发虚
    for key in CFBundleIdentifier CFBundleName NSHighResolutionCapable; do
        if /usr/libexec/PlistBuddy -c "Print :$key" "$app/Contents/Info.plist" >/dev/null 2>&1; then
            pass "Info.plist 含 $key"
        else
            bad "Info.plist 缺少 $key"
        fi
    done

    # 归档内容：数据文件缺失是「运行到某功能才白屏」的典型原因
    "$ROOT/.venv/bin/python" - <<'PY' && pass "归档内资源齐备" || bad "归档内资源缺失"
import sys
from PyInstaller.archive.readers import CArchiveReader
names = set(CArchiveReader("dist/NetOps Toolkit.app/Contents/MacOS/netops").toc)
required = [
    "netops/ui/resources/styles/light.qss",
    "netops/resources/templates/h3c/ap_register.j2",
    "netops/resources/templates/scripts/h3c/comware_v7/template.j2",
    "netops/core/migrations/001_init.sql",
    "netops/core/migrations/003_monitor.sql",
]
missing = [item for item in required if item not in names]
if missing:
    print("    缺失：", missing)
    sys.exit(1)
PY

    # 实跑：启动 → 建库 → 干净退出
    local data="/tmp/netops-verify-app"
    rm -rf "$data"; mkdir -p "$data"
    if QT_QPA_PLATFORM=offscreen NETOPS_DATA_DIR="$data" \
        "$ROOT/.venv/bin/python" - "$exe" "$data" <<'PY'
import os, signal, subprocess, sys, time
exe, data = sys.argv[1], sys.argv[2]
env = dict(os.environ, QT_QPA_PLATFORM="offscreen", NETOPS_DATA_DIR=data)
proc = subprocess.Popen([exe], env=env, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True)
time.sleep(22)
proc.send_signal(signal.SIGINT)
try:
    out, _ = proc.communicate(timeout=12)
except subprocess.TimeoutExpired:
    proc.kill(); out, _ = proc.communicate()
if proc.returncode != 0:
    print("    退出码", proc.returncode, "输出:", (out or "")[:300]); sys.exit(1)
if out.strip():
    print("    有输出:", (out or "")[:300]); sys.exit(1)
PY
    then
        pass "启动 22s 无崩溃、Ctrl+C 干净退出"
    else
        bad "启动失败或退出时有输出"
    fi

    [ -f "$data/netops.sqlite3" ] && pass "自动建库并写入数据" || bad "未创建数据库"
}

check_engine() {
    echo "== netmon 引擎 =="
    [ -x dist/netmon ] && pass "可执行文件存在" || { bad "缺少 dist/netmon"; return; }

    local data="/tmp/netops-verify-mon"
    rm -rf "$data"; mkdir -p "$data"
    if NETOPS_DATA_DIR="$data" dist/netmon --status >/dev/null 2>&1; then
        pass "--status 正常"
    else
        bad "--status 失败"
    fi

    if NETOPS_DATA_DIR="$data" dist/netmon --once >/dev/null 2>&1; then
        pass "--once 跑完一轮探测"
    else
        bad "--once 失败"
    fi
}

case "$TARGET" in
    app)    check_app ;;
    engine) check_engine ;;
    all)    check_app; check_engine ;;
    *)      echo "用法: $0 [app|engine|all]"; exit 1 ;;
esac

echo
if [ "$fail" -eq 0 ]; then
    echo "全部通过 ✅"
else
    echo "有 $fail 项未通过 ❌"
    exit 1
fi