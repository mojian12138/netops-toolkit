#!/bin/zsh
# 安装 netmon 开机自启（launchd KeepAlive：进程退出后 10 秒内自动拉起）。
#
# 用法：
#   ./packaging/macos/install-netmon-launchd.sh            # 按当前仓库路径生成并加载
#   ./packaging/macos/install-netmon-launchd.sh --unload   # 停止并卸载
#
# 说明：
# - plist 写入 ~/Library/LaunchAgents/com.netops.netmon.plist
# - 日志在 <仓库>/logs/netmon.{out,err}.log（logs/ 已在 .gitignore）
# - 卸载用 launchctl bootout，不会删除 plist 文件

set -euo pipefail

LABEL="com.netops.netmon"
PLIST_NAME="${LABEL}.plist"
PLIST_PATH="${HOME}/Library/LaunchAgents/${PLIST_NAME}"
SCRIPT_DIR="${0:A:h}"
REPO_DIR="${SCRIPT_DIR:h:h}"
PYTHON_BIN="${REPO_DIR}/.venv/bin/python"
LOG_DIR="${REPO_DIR}/logs"

if [[ "${1:-}" == "--unload" ]]; then
  launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null \
    && echo "已停止并卸载 ${LABEL}" \
    || echo "未在运行（无需卸载）"
  exit 0
fi

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "错误：找不到虚拟环境解释器 ${PYTHON_BIN}"
  echo "请先在仓库根目录执行：python3.11 -m venv .venv && source .venv/bin/activate && pip install -e ."
  exit 1
fi

mkdir -p "${LOG_DIR}" "${HOME}/Library/LaunchAgents"

cat > "${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>-m</string><string>netops.netmon</string>
    <string>--foreground</string>
  </array>
  <key>WorkingDirectory</key><string>${REPO_DIR}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>${LOG_DIR}/netmon.out.log</string>
  <key>StandardErrorPath</key><string>${LOG_DIR}/netmon.err.log</string>
  <key>ProcessType</key><string>Background</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
</dict>
</plist>
EOF

launchctl bootstrap "gui/$(id -u)" "${PLIST_PATH}" 2>/dev/null \
  || launchctl kickstart -k "gui/$(id -u)/${LABEL}"

sleep 2
if launchctl print "gui/$(id -u)/${LABEL}" >/dev/null 2>&1; then
  echo "netmon 已安装并启动：${PLIST_PATH}"
  echo "查看状态：python -m netops.netmon --status"
  echo "查看日志：tail -f ${LOG_DIR}/netmon.err.log"
  echo "卸载：./packaging/macos/install-netmon-launchd.sh --unload"
else
  echo "警告：launchctl 注册结果未知，请手动检查 launchctl print gui/$(id -u)/${LABEL}"
fi
