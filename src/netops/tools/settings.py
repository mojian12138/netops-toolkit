"""系统设置：全局监控参数、日志与数据目录、告警默认策略。"""

from __future__ import annotations

from netops.core.contracts import NavGroup, Stage, register_tool
from netops.tools.base import PlaceholderTool
from netops.ui import icons

_SETTINGS_SNIPPET = """# 配置文件位置（由「系统设置」页写入，也可手工编辑）
~/Library/Application Support/NetOpsToolkit/config.yaml

app:
  log_level: INFO
  log_max_bytes: 2000000
  log_backup_count: 5

monitor:
  default_interval_s: 30
  max_concurrency: 50
  fail_threshold: 3
  recover_threshold: 2
  repeat_interval_min: 30
  quiet_hours: []"""


@register_tool()
class SettingsTool(PlaceholderTool):
    tool_id = "sys.settings"
    title = "系统设置"
    group = NavGroup.SYSTEM[1]
    order = 901
    icon = icons.SETTINGS
    stage = Stage("P1", "已实现")
    subtitle = "监控调度与告警的全局参数、日志级别与数据目录；保存后引擎自动热加载，无需重启。"
    features = [
        "监控参数集中编辑：默认周期、并发、失败/恢复阈值、重抖动窗口、超时与保留天数",
        "告警节流可视化：重提醒间隔、退避基数与上限、每分钟限流、分组聚合窗口",
        "按探测类型设置最小周期（ICMP/TCP/HTTP/SNMP/AP），防止把现场设备打高",
        "全局免打扰时段与日志轮转参数；保存前按 JSON Schema 校验，非法值不入盘",
    ]
    roadmap = [
        "一键导入 / 导出配置文件，多台机器之间同步偏好",
        "点开「打开配置目录」与「查看日志」的快捷按钮",
        "深色主题开关与侧栏宽度、列表密度等外观项",
    ]
    spec = [
        ("通用", "数据目录、日志级别、日志大小与保留份数"),
        ("监控", "默认周期、并发、失败/恢复阈值、重提醒、抖动窗口、探测超时"),
        ("通知", "退避基数/上限、每分钟限流、分组聚合窗口、免打扰时段"),
        ("探测周期", "ICMP/TCP/HTTP/SNMP/H3C AP 各自的最小间隔"),
    ]
    preview_code = _SETTINGS_SNIPPET
    preview_filename = "config.yaml"
    preview_language = "YAML"

    @classmethod
    def create_widget(cls, ctx):
        from netops.ui.pages.settings_page import SettingsPage

        return SettingsPage()
