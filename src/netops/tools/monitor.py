"""监控告警：总览看板、监控目标、告警通道、推送队列。"""

from __future__ import annotations

from netops.core.contracts import NavGroup, Stage, register_tool
from netops.tools.base import PlaceholderTool
from netops.ui import icons

_RULES = """# 监控规则（config/config.yaml）—— P0 仅展示，尚未生效
monitor:
  default_interval_s: 30      # 默认探测周期
  max_concurrency: 50         # 并发上限，防止把设备打高
  fail_threshold: 3           # 连续 3 次失败才判 DOWN
  recover_threshold: 2        # 连续 2 次成功才判 RECOVERING
  flap_window_s: 60           # 60s 内反复上下 → 合并为"链路抖动"

min_interval_by_probe:        # 按探测类型的下限
  icmp: 5
  tcp: 10
  http: 30
  snmp: 60"""

_PUSHPLUS = """# PushPlus 推送配置 —— token 只存 Keychain 引用，不落盘明文
notify_channels:
  - id: pushplus_main
    channel_id: pushplus
    enabled: false
    config:
      token_ref: "keyring:netops/pushplus"
      channel: wechat         # wechat / sms / mail / webhook
      template: html          # HTML 富文本告警卡片
      timeout_s: 10
      max_retries: 5

notify_policies:
  - name: 核心设备
    match: { tags: [core] }
    routes:
      - { severity: critical, channels: [pushplus_main], repeat_min: 15 }
      - { severity: recovery, channels: [pushplus_main], repeat_min: 0 }"""


@register_tool()
class MonitorDashboardTool(PlaceholderTool):
    tool_id = "monitor.dashboard"
    title = "监控总览"
    group = NavGroup.MONITOR[1]
    order = 401
    icon = icons.DASHBOARD
    stage = Stage("P1", "已实现")
    subtitle = "所有监控目标的一屏总览：在线率、当前故障、今日告警瀑布，以及引擎运行状态。"
    features = [
        "顶部指标卡：目标总数、正常、故障、可疑、队列待发、引擎状态",
        "目标状态表带状态着色（正常 / 可疑 / 故障 / 抖动），延迟与最近检查时间一目了然",
        "最近 20 条状态跃迁与抑制记录，标明每次告警为什么被压掉",
        "引擎与 UI 分进程运行，总览页只读 SQLite，零 IPC 成本；每 10 秒自动刷新",
    ]
    roadmap = [
        "故障列表按持续时间倒序排列，点开可看最近 30 次探测结果",
        "24 小时告警瀑布图，一眼看出故障集中时段",
        "导出当日可用率报表（CSV / Markdown）",
    ]
    spec = [
        ("指标", "目标数 / 正常 / 故障 / 可疑 / 待发 / 引擎状态"),
        ("目标列表", "名称、地址、探测类型、状态、延迟、最近检查、分组"),
        ("事件", "时间、目标、跃迁、级别、抑制原因"),
        ("刷新", "手动刷新 + 10 秒自动刷新（页面隐藏时暂停）"),
    ]

    @classmethod
    def create_widget(cls, ctx):
        from netops.ui.pages.dashboard_page import DashboardPage

        return DashboardPage(db=ctx.db)


@register_tool()
class MonitorTargetsTool(PlaceholderTool):
    tool_id = "monitor.targets"
    title = "监控目标管理"
    group = NavGroup.MONITOR[1]
    order = 402
    icon = icons.ALERT
    stage = Stage("P1", "已实现")
    subtitle = "增删改查监控目标：ICMP / TCP 探测、探测周期、防抖阈值与依赖关系可视化配置。"
    features = [
        "目标支持 ICMP 与 TCP 端口两种探测方式，端口、周期、阈值逐项配置",
        "每个目标可单独设置探测周期、失败阈值、恢复阈值、分组与标签",
        "依赖抑制：核心设备故障时自动抑制其下游接入设备的告警",
        "「测试探测」按当前表单地址跑一次真实探测，后台线程执行不卡界面",
    ]
    roadmap = [
        "Probe.config_schema 驱动表单生成，新增探测类型不改 UI 代码",
        "依赖关系用有向图校验，防止出现循环依赖",
        "CSV 导入 / 导出，快速迁移现网设备清单",
    ]
    spec = [
        ("列表", "名称、地址、类型、端口、周期、阈值、状态、启用、备注"),
        ("表单", "名称、地址、类型、端口、分组、标签、周期、阈值、依赖、备注"),
        ("依赖", "勾选上游设备，上游故障时下游告警自动并入"),
        ("操作", "新增 / 保存修改 / 删除 / 启用停用 / 测试探测"),
    ]

    @classmethod
    def create_widget(cls, ctx):
        from netops.ui.pages.targets_page import TargetsPage

        return TargetsPage(db=ctx.db)


@register_tool()
class MonitorChannelsTool(PlaceholderTool):
    tool_id = "monitor.channels"
    title = "告警推送渠道"
    group = NavGroup.MONITOR[1]
    order = 403
    icon = icons.SEND
    stage = Stage("P1", "已实现")
    subtitle = "配置 PushPlus 等推送渠道，Token 存入 macOS Keychain，支持发送测试消息验证通路。"
    features = [
        "PushPlus 首选：微信 / 短信 / 邮件 / 钉钉 / 飞书一次配置多路送达",
        "Token 保存于系统钥匙串，配置文件里只留 keyring 引用",
        "「发送测试消息」按钮即时验证渠道是否连通（后台线程，不卡界面）",
        "告警策略可视化编辑：标签 / 分组匹配、各级别渠道路由、重提醒间隔、免打扰时段",
        "维护窗口可视化编辑：割接期间只记录不推送，可限定目标范围",
    ]
    roadmap = [
        "Notifier 契约 + 装饰器注册，后续加 Bark / 企业微信不改核心",
        "渠道健康度看板：最近发送时间、失败次数、退避状态",
        "策略命中预览：输入目标名即可看会命中哪条策略、发到哪些渠道",
    ]
    spec = [
        ("渠道", "渠道 id、类型、启用开关、Token 配置情况"),
        ("编辑", "Token（入钥匙串）、消息模板、推送通道、超时与重试次数"),
        ("策略", "标签/分组匹配、严重级别 → 渠道路由、重提醒、免打扰时段"),
        ("维护窗口", "起止时间、目标范围、启用开关"),
        ("测试", "发送一条样例告警卡片，确认微信可收到"),
    ]

    @classmethod
    def create_widget(cls, ctx):
        from netops.ui.pages.channels_page import ChannelsPage

        return ChannelsPage(db=ctx.db)


@register_tool()
class MonitorQueueTool(PlaceholderTool):
    tool_id = "monitor.queue"
    title = "告警记录与队列"
    group = NavGroup.MONITOR[1]
    order = 404
    icon = icons.SEND
    stage = Stage("P1", "已实现")
    subtitle = "查看未送达的告警队列与历史通知日志，断网期间告警不丢，恢复后自动补发。"
    features = [
        "通知队列持久化到 SQLite，进程重启、网络中断都不丢告警",
        "失败自动指数退避重试，队列里可看到下次重试时间与最近错误",
        "通知日志保留最近 90 天，记录每次投递的结果与耗时",
        "支持手动重发、单条丢弃、清空已发送记录与清理过期日志",
    ]
    roadmap = [
        "队列消费与探测调度解耦，独立协程每 5 秒扫一次到期项",
        "状态机：pending → sending → sent / failed(backoff)",
        "按渠道 / 严重级别 / 结果筛选队列与日志",
    ]
    spec = [
        ("队列", "待发送项：时间、目标、严重级别、下次重试"),
        ("日志", "历史记录：渠道、结果、错误摘要、耗时"),
        ("操作", "重发 / 丢弃 / 清空已成功记录"),
        ("统计", "待发送 / 死信 / 已发送 / 24h 事件数"),
    ]

    @classmethod
    def create_widget(cls, ctx):
        from netops.ui.pages.queue_page import QueuePage

        return QueuePage(db=ctx.db)
