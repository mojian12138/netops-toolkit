-- 003 监控告警：目标、状态、探测结果、事件、通知队列与日志。
--
-- 设计要点：
-- * 目标与状态分表：netmon 每轮只更新一行状态，UI 读状态时不必扫探测明细；
-- * probe_results 是「明细」，按 result_retention_days 定期裁剪（默认 7 天）；
-- * notify_queue 持久化通知，断网/重启都不丢告警，失败按指数退避重试；
-- * 时间戳统一用 REAL 的 Unix 秒（time.time()），便于 UI 直接格式化；
-- * 队列的 status：pending → sending → sent / failed。

CREATE TABLE IF NOT EXISTS targets (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT    NOT NULL UNIQUE,
    address           TEXT    NOT NULL,
    probe_type        TEXT    NOT NULL DEFAULT 'icmp',
    params_json       TEXT    NOT NULL DEFAULT '{}',
    group_name        TEXT    NOT NULL DEFAULT '',
    tags_json         TEXT    NOT NULL DEFAULT '[]',
    interval_s        INTEGER NOT NULL DEFAULT 30,
    fail_threshold    INTEGER NOT NULL DEFAULT 3,
    recover_threshold INTEGER NOT NULL DEFAULT 2,
    depends_on_json   TEXT    NOT NULL DEFAULT '[]',
    enabled           INTEGER NOT NULL DEFAULT 1,
    remark            TEXT    NOT NULL DEFAULT '',
    created_at        REAL    NOT NULL,
    updated_at        REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_targets_enabled ON targets(enabled, group_name);

CREATE TABLE IF NOT EXISTS monitor_states (
    target_id          INTEGER PRIMARY KEY REFERENCES targets(id) ON DELETE CASCADE,
    state              TEXT    NOT NULL DEFAULT 'UNKNOWN',
    since              REAL    NOT NULL DEFAULT 0,
    last_change        REAL    NOT NULL DEFAULT 0,
    consecutive_fail   INTEGER NOT NULL DEFAULT 0,
    consecutive_ok     INTEGER NOT NULL DEFAULT 0,
    flap_count         INTEGER NOT NULL DEFAULT 0,
    last_check_ts      REAL,
    last_ok_ts         REAL,
    last_latency_ms    REAL,
    last_detail        TEXT    NOT NULL DEFAULT '',
    last_notified_ts   REAL,
    last_notified_state TEXT   NOT NULL DEFAULT '',
    suppressed_by      INTEGER,
    updated_at         REAL    NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS probe_results (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id  INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    ts         REAL    NOT NULL,
    ok         INTEGER NOT NULL,
    latency_ms REAL,
    detail     TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_probe_results_target_ts ON probe_results(target_id, ts DESC);

CREATE TABLE IF NOT EXISTS events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id      INTEGER NOT NULL DEFAULT 0,
    ts             REAL    NOT NULL,
    kind           TEXT    NOT NULL DEFAULT 'transition',
    from_state     TEXT    NOT NULL DEFAULT '',
    to_state       TEXT    NOT NULL DEFAULT '',
    severity       TEXT    NOT NULL DEFAULT 'info',
    message        TEXT    NOT NULL DEFAULT '',
    root_cause_id  INTEGER,
    suppressed     INTEGER NOT NULL DEFAULT 0,
    suppress_reason TEXT   NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_target ON events(target_id, ts DESC);

CREATE TABLE IF NOT EXISTS notify_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_ts    REAL    NOT NULL,
    target_id     INTEGER,
    event_id      INTEGER,
    channel_id    TEXT    NOT NULL,
    severity      TEXT    NOT NULL DEFAULT 'info',
    title         TEXT    NOT NULL DEFAULT '',
    body          TEXT    NOT NULL DEFAULT '',
    refs_json     TEXT    NOT NULL DEFAULT '{}',
    dedup_key     TEXT    NOT NULL DEFAULT '',
    status        TEXT    NOT NULL DEFAULT 'pending',
    retries       INTEGER NOT NULL DEFAULT 0,
    next_retry_ts REAL    NOT NULL DEFAULT 0,
    last_error    TEXT    NOT NULL DEFAULT '',
    claimed_at    REAL,
    sent_ts       REAL
);

CREATE INDEX IF NOT EXISTS idx_notify_queue_due ON notify_queue(status, next_retry_ts);

CREATE TABLE IF NOT EXISTS notify_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL    NOT NULL,
    channel_id TEXT    NOT NULL,
    severity   TEXT    NOT NULL DEFAULT 'info',
    ok         INTEGER NOT NULL,
    target_id  INTEGER,
    title      TEXT    NOT NULL DEFAULT '',
    error      TEXT    NOT NULL DEFAULT '',
    latency_ms REAL
);

CREATE INDEX IF NOT EXISTS idx_notify_log_ts ON notify_log(ts DESC);

CREATE TABLE IF NOT EXISTS monitor_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL
);
