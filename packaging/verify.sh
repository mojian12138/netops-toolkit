#!/usr/bin/env bash
# Verify a built package before shipping. Usage: ./packaging/verify.sh [app|engine|all]
#
# Why script this: packaging failures are usually "build succeeded but the
# binary is broken" (missing data files, missing icon, missing deps) and never
# show up in the build log. Running this gives a yes/no answer in seconds.
#
# ASCII-only comments on purpose: invisible characters introduced by an editor
# previously made bash abort with "unexpected EOF" before running any line.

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
fail=0

pass() { echo "  PASS  $1"; }
bad()  { echo "  FAIL  $1"; fail=$((fail + 1)); }

check_app() {
    local app="dist/NetOps Toolkit.app"
    local exe="$app/Contents/MacOS/netops"

    echo "== .app bundle =="
    if [ -d "$app" ]; then pass "bundle exists"; else bad "missing bundle: $app"; return; fi
    if [ -x "$exe" ]; then pass "executable present"; else bad "missing executable"; fi

    if [ -f "$app/Contents/Resources/netops.icns" ]; then
        pass "icns icon packaged"
    else
        bad "missing icns icon - Dock/Finder will show a generic icon"
    fi

    for key in CFBundleIdentifier CFBundleName NSHighResolutionCapable; do
        if /usr/libexec/PlistBuddy -c "Print :$key" "$app/Contents/Info.plist" >/dev/null 2>&1; then
            pass "Info.plist has $key"
        else
            bad "Info.plist missing $key"
        fi
    done

    if "$PY" - "$exe" <<'PYEOF'
import sys
from PyInstaller.archive.readers import CArchiveReader
path = sys.argv[1]
names = set(CArchiveReader(path).toc)
required = [
    "netops/ui/resources/styles/light.qss",
    "netops/resources/templates/h3c/ap_register.j2",
    "netops/resources/templates/scripts/h3c/comware_v7/template.j2",
    "netops/core/migrations/001_init.sql",
    "netops/core/migrations/003_monitor.sql",
]
missing = [item for item in required if item not in names]
if missing:
    print("missing:", missing)
    sys.exit(1)
PYEOF
    then pass "data files inside archive"; else bad "data files missing from archive"; fi

    local data="/tmp/netops-verify-app"
    rm -rf "$data"; mkdir -p "$data"
    if QT_QPA_PLATFORM=offscreen NETOPS_DATA_DIR="$data" \
        "$PY" - "$exe" "$data" <<'PYEOF'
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
    print("returncode", proc.returncode, (out or "")[:300]); sys.exit(1)

# Only genuine faults count as failure. Qt emits environment noise on machines
# whose LANG is not UTF-8 (e.g. zh_CN.GBK installs) plus font-alias chatter,
# and neither is an app defect. Blacklisting specific wordings is brittle --
# the locale message's wording differs across Qt versions -- so instead whitelist
# what actually indicates breakage.
fatal = ("Traceback (most recent call last)", "Error", "Fatal", "Exception",
         "failed", "aborted", "Segmentation")
real = [
    line for line in (out or "").splitlines()
    if line.strip() and any(marker in line for marker in fatal)
]
if real:
    print("errors reported:", real[:10]); sys.exit(1)
PYEOF
    then pass "runs 22s without crash, exits cleanly"; else bad "startup failed or noisy exit"; fi

    if [ -f "$data/netops.sqlite3" ]; then pass "creates database on first run"; else bad "no database created"; fi
}

check_engine() {
    echo "== netmon engine =="
    if [ -x dist/netmon ]; then pass "executable present"; else bad "missing dist/netmon"; return; fi

    local data="/tmp/netops-verify-mon"
    rm -rf "$data"; mkdir -p "$data"
    if NETOPS_DATA_DIR="$data" dist/netmon --status >/dev/null 2>&1; then
        pass "--status works"
    else
        bad "--status failed"
    fi
    if NETOPS_DATA_DIR="$data" dist/netmon --once >/dev/null 2>&1; then
        pass "--once completes one round"
    else
        bad "--once failed"
    fi
}

case "$TARGET" in
    app)    check_app ;;
    engine) check_engine ;;
    all)    check_app; check_engine ;;
    *)
        echo "usage: $0 [app|engine|all]"
        exit 1
        ;;
esac

echo
if [ "$fail" -eq 0 ]; then
    echo "ALL CHECKS PASSED"
else
    echo "$fail CHECK(S) FAILED"
    exit 1
fi