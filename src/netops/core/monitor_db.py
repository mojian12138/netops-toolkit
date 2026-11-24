"""监控数据层：目标、状态、探测结果、事件、通知队列与日志。

为什么单独一层而不是往 ``core/db.py`` 里继续堆：监控有 7 张表、几十个读写口，
混进设备备注 / 脚本收藏会把那个文件撑成一千多行。``Database`` 仍负责连接与迁移，
本模块只做「表 ↔ 结构化数据」的映射，零业务判断（阈值、跃迁在 ``state_machine``，
路由在 ``alert_router``）。

进程模型：netmon 与 UI 各自持有 ``Database`` 实例访问同一个 WAL 文件。
队列的 ``pending → sending → sent`` 认领用条件 UPDATE 完成，避免两边抢同一行。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

from netops.core.db import Database

__all__ = [
    "MAX_INTERVAL_S",
    "MAX_THRESHOLD",
    "MIN_INTERVAL_S",
    "MIN_THRESHOLD",
    "QUEUE_DEAD",
    "QUEUE_PENDING",
    "QUEUE_SENDING",
    "QUEUE_SENT",
    "STATE_DOWN",
    "STATE_FLAPPING",
    "STATE_RECOVERING",
    "STATE_SUSPECT",
    "STATE_UNKNOWN",
    "STATE_UP",
    "STATES",
    "MonitorEvent",
    "MonitorStore",
    "MonitorStoreError",
    "MonitorTarget",
    "NotifyLogEntry",
    "ProbeSample",
    "QueueItem",
    "TargetState",
    "MonitorStats",
]

_log = logging.getLogger(__name__)

STATE_UNKNOWN = "UNKNOWN"
STATE_UP = "UP"
STATE_SUSPECT = "SUSPECT"
STATE_DOWN = "DOWN"
STATE_RECOVERING = "RECOVERING"
STATE_FLAPPING = "FLAPPING"
STATES = (STATE_UNKNOWN, STATE_UP, STATE_SUSPECT, STATE_DOWN, STATE_RECOVERING, STATE_FLAPPING)

QUEUE_PENDING = "pending"
QUEUE_SENDING = "sending"
QUEUE_SENT = "sent"
QUEUE_DEAD = "dead"

MIN_INTERVAL_S = 5
MAX_INTERVAL_S = 86_400
MIN_THRESHOLD = 1
MAX_THRESHOLD = 20
MAX_NAME_LEN = 64
MAX_REMARK_LEN = 500


#: 数据类字段名 → 表列名。UI 只认字段名，SQL 里只认列名。
_FIELD_COLUMNS: dict[str, str] = {
    "name": "name",
    "address": "address",
    "probe_type": "probe_type",
    "params": "params_json",
    "group_name": "group_name",
    "tags": "tags_json",
    "interval_s": "interval_s",
    "fail_threshold": "fail_threshold",
    "recover_threshold": "recover_threshold",
    "depends_on": "depends_on_json",
    "enabled": "enabled",
    "remark": "remark",
}


class MonitorStoreError(RuntimeError):
    """监控数据读写失败或入参非法。消息面向用户，可直接展示。"""


# -- 结构化数据 ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MonitorTarget:
    """一个监控目标。``depends_on`` 存上游目标 id，用于依赖抑制。"""

    id: int
    name: str
    address: str
    probe_type: str
    params: dict[str, Any] = field(default_factory=dict)
    group_name: str = ""
    tags: tuple[str, ...] = ()
    interval_s: int = 30
    fail_threshold: int = 3
    recover_threshold: int = 2
    depends_on: tuple[int, ...] = ()
    enabled: bool = True
    remark: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def endpoint(self) -> str:
        """给用户看的地址描述：TCP 目标补端口。"""
        port = self.params.get("port")
        if self.probe_type == "tcp" and port:
            return f"{self.address}:{port}"
        return self.address


@dataclass(frozen=True, slots=True)
class TargetState:
    """一台目标的最新状态快照。``since`` 是进入当前状态的 Unix 时间戳。"""

    target_id: int
    state: str = STATE_UNKNOWN
    since: float = 0.0
    last_change: float = 0.0
    consecutive_fail: int = 0
    consecutive_ok: int = 0
    flap_count: int = 0
    last_check_ts: float | None = None
    last_ok_ts: float | None = None
    last_latency_ms: float | None = None
    last_detail: str = ""
    last_notified_ts: float | None = None
    last_notified_state: str = ""
    suppressed_by: int | None = None
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class ProbeSample:
    """一次探测结果。"""

    target_id: int
    ts: float
    ok: bool
    latency_ms: float | None = None
    detail: str = ""
    id: int = 0


@dataclass(frozen=True, slots=True)
class MonitorEvent:
    """状态跃迁 / 抑制 / 恢复等事件。``target_id=0`` 表示全局事件。"""

    id: int
    target_id: int
    ts: float
    kind: str = "transition"
    from_state: str = ""
    to_state: str = ""
    severity: str = "info"
    message: str = ""
    root_cause_id: int | None = None
    suppressed: bool = False
    suppress_reason: str = ""


@dataclass(frozen=True, slots=True)
class QueueItem:
    """一条待发送通知。``dedup_key`` 用于分组聚合去重。"""

    id: int
    created_ts: float
    channel_id: str
    title: str = ""
    body: str = ""
    target_id: int | None = None
    event_id: int | None = None
    severity: str = "info"
    refs: dict[str, str] = field(default_factory=dict)
    dedup_key: str = ""
    status: str = QUEUE_PENDING
    retries: int = 0
    next_retry_ts: float = 0.0
    last_error: str = ""
    claimed_at: float | None = None
    sent_ts: float | None = None


@dataclass(frozen=True, slots=True)
class NotifyLogEntry:
    """一次发送尝试的结果。"""

    id: int
    ts: float
    channel_id: str
    severity: str
    ok: bool
    title: str = ""
    target_id: int | None = None
    error: str = ""
    latency_ms: float | None = None


@dataclass(frozen=True, slots=True)
class MonitorStats:
    """看板用的汇总数字。"""

    total: int = 0
    enabled: int = 0
    by_state: dict[str, int] = field(default_factory=dict)
    queue_pending: int = 0
    queue_dead: int = 0
    events_24h: int = 0
    avg_latency_ms: float | None = None


# -- 校验 ---------------------------------------------------------------------


def _text(value: Any, *, field_name: str, limit: int, required: bool = True) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise MonitorStoreError(f"{field_name}不能为空")
    if len(text) > limit:
        raise MonitorStoreError(f"{field_name}过长（最多 {limit} 个字符）")
    return text


def _interval(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise MonitorStoreError("探测周期必须是整数秒") from None
    if not MIN_INTERVAL_S <= number <= MAX_INTERVAL_S:
        raise MonitorStoreError(f"探测周期必须在 {MIN_INTERVAL_S}-{MAX_INTERVAL_S} 秒之间")
    return number


def _threshold(value: Any, *, field_name: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise MonitorStoreError(f"{field_name}必须是整数") from None
    if not MIN_THRESHOLD <= number <= MAX_THRESHOLD:
        raise MonitorStoreError(f"{field_name}必须在 {MIN_THRESHOLD}-{MAX_THRESHOLD} 之间")
    return number


def _tags(values: Any) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = [part for part in values.replace("，", ",").split(",")]
    cleaned: list[str] = []
    for item in values:
        text = str(item).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return tuple(cleaned)


def _ids(values: Any) -> tuple[int, ...]:
    if values is None:
        return ()
    if isinstance(values, (int, str)):
        values = [values]
    result: list[int] = []
    for item in values:
        try:
            number = int(item)
        except (TypeError, ValueError):
            raise MonitorStoreError(f"依赖目标 id 非法：{item!r}") from None
        if number > 0 and number not in result:
            result.append(number)
    return tuple(result)


def _json_load(text: str, fallback: Any) -> Any:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


# -- Store --------------------------------------------------------------------


class MonitorStore:
    """监控表的读写门面。所有方法都在调用方线程上同步执行。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def database(self) -> Database:
        return self._db

    @property
    def conn(self) -> sqlite3.Connection:
        return self._db.conn

    # -- 目标 ---------------------------------------------------------------
    def targets(self, *, enabled_only: bool = False) -> list[MonitorTarget]:
        sql = "SELECT * FROM targets"
        if enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY group_name, name"
        return [_row_to_target(row) for row in self.conn.execute(sql).fetchall()]

    def target(self, target_id: int) -> MonitorTarget | None:
        row = self.conn.execute("SELECT * FROM targets WHERE id=?", (target_id,)).fetchone()
        return _row_to_target(row) if row else None

    def target_by_name(self, name: str) -> MonitorTarget | None:
        row = self.conn.execute("SELECT * FROM targets WHERE name=?", (name.strip(),)).fetchone()
        return _row_to_target(row) if row else None

    def add_target(
        self,
        *,
        name: str,
        address: str,
        probe_type: str = "icmp",
        params: dict[str, Any] | None = None,
        group_name: str = "",
        tags: Any = None,
        interval_s: int = 30,
        fail_threshold: int = 3,
        recover_threshold: int = 2,
        depends_on: Any = None,
        enabled: bool = True,
        remark: str = "",
    ) -> MonitorTarget:
        clean_name = _text(name, field_name="目标名称", limit=MAX_NAME_LEN)
        if self.target_by_name(clean_name) is not None:
            raise MonitorStoreError(f"目标名称已存在：{clean_name}")
        now = time.time()
        values = (
            clean_name,
            _text(address, field_name="目标地址", limit=255),
            _text(probe_type, field_name="探测类型", limit=32),
            json.dumps(dict(params or {}), ensure_ascii=False),
            str(group_name or "").strip(),
            json.dumps(list(_tags(tags)), ensure_ascii=False),
            _interval(interval_s),
            _threshold(fail_threshold, field_name="失败阈值"),
            _threshold(recover_threshold, field_name="恢复阈值"),
            json.dumps(list(_ids(depends_on))),
            1 if enabled else 0,
            _text(remark, field_name="备注", limit=MAX_REMARK_LEN, required=False),
            now,
            now,
        )
        try:
            with self._db.transaction() as conn:
                cursor = conn.execute(
                    "INSERT INTO targets(name, address, probe_type, params_json, group_name,"
                    " tags_json, interval_s, fail_threshold, recover_threshold, depends_on_json,"
                    " enabled, remark, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    values,
                )
        except sqlite3.IntegrityError as exc:
            raise MonitorStoreError(f"目标名称已存在：{clean_name}") from exc
        target = self.target(int(cursor.lastrowid))
        assert target is not None
        self.ensure_state(target.id)
        return target

    def update_target(self, target_id: int, **changes: Any) -> MonitorTarget:
        """按字段名更新；未识别的键直接报错，避免静默丢字段。"""
        encoders: dict[str, Any] = {
            "name": lambda v: _text(v, field_name="目标名称", limit=MAX_NAME_LEN),
            "address": lambda v: _text(v, field_name="目标地址", limit=255),
            "probe_type": lambda v: _text(v, field_name="探测类型", limit=32),
            "params": lambda v: json.dumps(dict(v or {}), ensure_ascii=False),
            "group_name": lambda v: str(v or "").strip(),
            "tags": lambda v: json.dumps(list(_tags(v)), ensure_ascii=False),
            "interval_s": _interval,
            "fail_threshold": lambda v: _threshold(v, field_name="失败阈值"),
            "recover_threshold": lambda v: _threshold(v, field_name="恢复阈值"),
            "depends_on": lambda v: json.dumps(list(_ids(v))),
            "enabled": lambda v: 1 if v else 0,
            "remark": lambda v: _text(v, field_name="备注", limit=MAX_REMARK_LEN, required=False),
        }
        unknown = set(changes) - set(encoders)
        if unknown:
            raise MonitorStoreError(f"不支持更新的字段：{', '.join(sorted(unknown))}")
        if not changes:
            target = self.target(target_id)
            if target is None:
                raise MonitorStoreError(f"目标不存在：{target_id}")
            return target
        if "name" in changes:
            existing = self.target_by_name(str(changes["name"]))
            if existing is not None and existing.id != target_id:
                raise MonitorStoreError(f"目标名称已存在：{existing.name}")
        columns: dict[str, Any] = {}
        for key, value in changes.items():
            columns[_FIELD_COLUMNS[key]] = encoders[key](value)
        assignments = ", ".join(f"{column}=?" for column in columns)
        try:
            with self._db.transaction() as conn:
                conn.execute(
                    f"UPDATE targets SET {assignments}, updated_at=? WHERE id=?",
                    [*columns.values(), time.time(), target_id],
                )
        except sqlite3.IntegrityError as exc:
            raise MonitorStoreError("目标名称重复") from exc
        target = self.target(target_id)
        if target is None:
            raise MonitorStoreError(f"目标不存在：{target_id}")
        return target

    def delete_target(self, target_id: int) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM targets WHERE id=?", (target_id,))
        return cursor.rowcount > 0

    def set_enabled(self, target_id: int, enabled: bool) -> MonitorTarget:
        return self.update_target(target_id, enabled=enabled)

    # -- 状态 ---------------------------------------------------------------
    def states(self) -> dict[int, TargetState]:
        rows = self.conn.execute("SELECT * FROM monitor_states").fetchall()
        return {int(row["target_id"]): _row_to_state(row) for row in rows}

    def state(self, target_id: int) -> TargetState:
        row = self.conn.execute(
            "SELECT * FROM monitor_states WHERE target_id=?", (target_id,)
        ).fetchone()
        if row is not None:
            return _row_to_state(row)
        return self.ensure_state(target_id)

    def ensure_state(self, target_id: int) -> TargetState:
        """确保状态行存在；目标不存在时返回一个不落库的 UNKNOWN 快照。"""
        row = self.conn.execute(
            "SELECT * FROM monitor_states WHERE target_id=?", (target_id,)
        ).fetchone()
        if row is not None:
            return _row_to_state(row)
        now = time.time()
        if self.target(target_id) is None:
            return TargetState(target_id=target_id, state=STATE_UNKNOWN, since=now, last_change=now)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO monitor_states(target_id, state, since, last_change,"
                " updated_at) VALUES(?,?,?,?,?)",
                (target_id, STATE_UNKNOWN, now, now, now),
            )
        return TargetState(target_id=target_id, state=STATE_UNKNOWN, since=now, last_change=now)

    def save_state(self, state: TargetState) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO monitor_states(target_id, state, since, last_change,"
                " consecutive_fail, consecutive_ok, flap_count, last_check_ts, last_ok_ts,"
                " last_latency_ms, last_detail, last_notified_ts, last_notified_state,"
                " suppressed_by, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(target_id) DO UPDATE SET"
                " state=excluded.state, since=excluded.since, last_change=excluded.last_change,"
                " consecutive_fail=excluded.consecutive_fail,"
                " consecutive_ok=excluded.consecutive_ok, flap_count=excluded.flap_count,"
                " last_check_ts=excluded.last_check_ts, last_ok_ts=excluded.last_ok_ts,"
                " last_latency_ms=excluded.last_latency_ms, last_detail=excluded.last_detail,"
                " last_notified_ts=excluded.last_notified_ts,"
                " last_notified_state=excluded.last_notified_state,"
                " suppressed_by=excluded.suppressed_by, updated_at=excluded.updated_at",
                (
                    state.target_id,
                    state.state,
                    state.since,
                    state.last_change,
                    state.consecutive_fail,
                    state.consecutive_ok,
                    state.flap_count,
                    state.last_check_ts,
                    state.last_ok_ts,
                    state.last_latency_ms,
                    state.last_detail,
                    state.last_notified_ts,
                    state.last_notified_state,
                    state.suppressed_by,
                    state.updated_at or time.time(),
                ),
            )

    # -- 探测明细 -----------------------------------------------------------
    def record_sample(self, sample: ProbeSample) -> int:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO probe_results(target_id, ts, ok, latency_ms, detail)"
                " VALUES(?,?,?,?,?)",
                (
                    sample.target_id,
                    sample.ts,
                    1 if sample.ok else 0,
                    sample.latency_ms,
                    sample.detail[:500],
                ),
            )
        return int(cursor.lastrowid)

    def recent_samples(self, target_id: int, *, limit: int = 30) -> list[ProbeSample]:
        rows = self.conn.execute(
            "SELECT * FROM probe_results WHERE target_id=? ORDER BY ts DESC, id DESC LIMIT ?",
            (target_id, int(limit)),
        ).fetchall()
        return [_row_to_sample(row) for row in rows]

    def prune_results(self, *, retention_days: int, now: float | None = None) -> int:
        cutoff = (now if now is not None else time.time()) - max(retention_days, 1) * 86400
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM probe_results WHERE ts < ?", (cutoff,))
        return int(cursor.rowcount or 0)

    def latency_average(self, *, hours: int = 24, now: float | None = None) -> float | None:
        since = (now if now is not None else time.time()) - hours * 3600
        row = self.conn.execute(
            "SELECT AVG(latency_ms) AS avg FROM probe_results"
            " WHERE ts >= ? AND ok=1 AND latency_ms IS NOT NULL",
            (since,),
        ).fetchone()
        value = row["avg"] if row else None
        return float(value) if value is not None else None

    # -- 事件 ---------------------------------------------------------------
    def add_event(
        self,
        *,
        target_id: int,
        ts: float | None = None,
        kind: str = "transition",
        from_state: str = "",
        to_state: str = "",
        severity: str = "info",
        message: str = "",
        root_cause_id: int | None = None,
        suppressed: bool = False,
        suppress_reason: str = "",
    ) -> int:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO events(target_id, ts, kind, from_state, to_state, severity, message,"
                " root_cause_id, suppressed, suppress_reason) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    int(target_id),
                    ts if ts is not None else time.time(),
                    kind,
                    from_state,
                    to_state,
                    severity,
                    message[:1000],
                    root_cause_id,
                    1 if suppressed else 0,
                    suppress_reason[:200],
                ),
            )
        return int(cursor.lastrowid)

    def events(
        self,
        *,
        limit: int = 50,
        target_id: int | None = None,
        since: float | None = None,
        include_suppressed: bool = True,
    ) -> list[MonitorEvent]:
        clauses: list[str] = []
        values: list[Any] = []
        if target_id is not None:
            clauses.append("target_id=?")
            values.append(int(target_id))
        if since is not None:
            clauses.append("ts>=?")
            values.append(float(since))
        if not include_suppressed:
            clauses.append("suppressed=0")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(int(limit))
        rows = self.conn.execute(
            f"SELECT * FROM events{where} ORDER BY ts DESC, id DESC LIMIT ?", values
        ).fetchall()
        return [_row_to_event(row) for row in rows]

    def count_events_since(self, since: float) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM events WHERE ts>=? AND suppressed=0", (since,)
        ).fetchone()
        return int(row["c"] or 0)

    # -- 通知队列 -----------------------------------------------------------
    def enqueue(
        self,
        *,
        channel_id: str,
        title: str,
        body: str,
        severity: str = "info",
        target_id: int | None = None,
        event_id: int | None = None,
        refs: dict[str, str] | None = None,
        dedup_key: str = "",
        now: float | None = None,
    ) -> int:
        moment = now if now is not None else time.time()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO notify_queue(created_ts, target_id, event_id, channel_id, severity,"
                " title, body, refs_json, dedup_key, status, retries, next_retry_ts)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,0,?)",
                (
                    moment,
                    target_id,
                    event_id,
                    _text(channel_id, field_name="渠道", limit=64),
                    severity,
                    title[:200],
                    body[:4000],
                    json.dumps(dict(refs or {}), ensure_ascii=False),
                    dedup_key[:200],
                    QUEUE_PENDING,
                    moment,
                ),
            )
        return int(cursor.lastrowid)

    def due_items(self, *, now: float | None = None, limit: int = 20) -> list[QueueItem]:
        moment = now if now is not None else time.time()
        rows = self.conn.execute(
            "SELECT * FROM notify_queue WHERE status=? AND next_retry_ts<=?"
            " ORDER BY next_retry_ts, id LIMIT ?",
            (QUEUE_PENDING, moment, int(limit)),
        ).fetchall()
        return [_row_to_queue(row) for row in rows]

    def claim(self, item_id: int, *, now: float | None = None) -> bool:
        """把一条 pending 认领成 sending；并发下只有一个调用方成功。"""
        moment = now if now is not None else time.time()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE notify_queue SET status=?, claimed_at=? WHERE id=? AND status=?",
                (QUEUE_SENDING, moment, item_id, QUEUE_PENDING),
            )
        return (cursor.rowcount or 0) > 0

    def mark_sent(self, item_id: int, *, now: float | None = None) -> None:
        moment = now if now is not None else time.time()
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE notify_queue SET status=?, sent_ts=?, last_error='' WHERE id=?",
                (QUEUE_SENT, moment, item_id),
            )

    def mark_failed(
        self,
        item_id: int,
        *,
        error: str,
        next_retry_ts: float,
        dead: bool = False,
        now: float | None = None,
    ) -> None:
        moment = now if now is not None else time.time()
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE notify_queue SET status=?, retries=retries+1, last_error=?,"
                " next_retry_ts=?, claimed_at=NULL WHERE id=?",
                (QUEUE_DEAD if dead else QUEUE_PENDING, error[:300], next_retry_ts, item_id),
            )
            _ = moment

    def recover_stuck(self, *, stale_s: float = 300.0, now: float | None = None) -> int:
        """把进程崩溃时卡在 sending 的项放回队列。"""
        moment = now if now is not None else time.time()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE notify_queue SET status=?, claimed_at=NULL"
                " WHERE status=? AND (claimed_at IS NULL OR claimed_at<?)",
                (QUEUE_PENDING, QUEUE_SENDING, moment - stale_s),
            )
        return int(cursor.rowcount or 0)

    def queue_items(self, *, status: str | None = None, limit: int = 100) -> list[QueueItem]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM notify_queue WHERE status=? ORDER BY id DESC LIMIT ?",
                (status, int(limit)),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM notify_queue ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [_row_to_queue(row) for row in rows]

    def queue_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS c FROM notify_queue GROUP BY status"
        ).fetchall()
        return {str(row["status"]): int(row["c"]) for row in rows}

    def requeue(self, item_id: int, *, now: float | None = None) -> bool:
        """手动重发：重置次数与错误，立即进入待发送。"""
        moment = now if now is not None else time.time()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE notify_queue SET status=?, retries=0, next_retry_ts=?, last_error='',"
                " claimed_at=NULL, sent_ts=NULL WHERE id=?",
                (QUEUE_PENDING, moment, item_id),
            )
        return (cursor.rowcount or 0) > 0

    def drop(self, item_id: int) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM notify_queue WHERE id=?", (item_id,))
        return (cursor.rowcount or 0) > 0

    def clear_sent(self) -> int:
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM notify_queue WHERE status=?", (QUEUE_SENT,))
        return int(cursor.rowcount or 0)

    # -- 发送日志 -----------------------------------------------------------
    def add_log(
        self,
        *,
        channel_id: str,
        ok: bool,
        severity: str = "info",
        title: str = "",
        target_id: int | None = None,
        error: str = "",
        latency_ms: float | None = None,
        ts: float | None = None,
    ) -> int:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO notify_log(ts, channel_id, severity, ok, target_id, title, error,"
                " latency_ms) VALUES(?,?,?,?,?,?,?,?)",
                (
                    ts if ts is not None else time.time(),
                    channel_id,
                    severity,
                    1 if ok else 0,
                    target_id,
                    title[:200],
                    error[:300],
                    latency_ms,
                ),
            )
        return int(cursor.lastrowid)

    def logs(self, *, limit: int = 100) -> list[NotifyLogEntry]:
        rows = self.conn.execute(
            "SELECT * FROM notify_log ORDER BY ts DESC, id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [_row_to_log(row) for row in rows]

    def prune_logs(self, *, retention_days: int = 90, now: float | None = None) -> int:
        cutoff = (now if now is not None else time.time()) - max(retention_days, 1) * 86400
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM notify_log WHERE ts < ?", (cutoff,))
        return int(cursor.rowcount or 0)

    # -- 元数据 -------------------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM monitor_meta WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO monitor_meta(key, value, updated_at) VALUES(?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                " updated_at=excluded.updated_at",
                (key, str(value), time.time()),
            )

    # -- 汇总 ---------------------------------------------------------------
    def stats(self, *, now: float | None = None) -> MonitorStats:
        moment = now if now is not None else time.time()
        targets = self.targets()
        states = self.states()
        by_state: dict[str, int] = {state: 0 for state in STATES}
        for target in targets:
            state = states.get(target.id)
            key = state.state if state else STATE_UNKNOWN
            by_state[key] = by_state.get(key, 0) + 1
        counts = self.queue_counts()
        return MonitorStats(
            total=len(targets),
            enabled=sum(1 for target in targets if target.enabled),
            by_state=by_state,
            queue_pending=counts.get(QUEUE_PENDING, 0) + counts.get(QUEUE_SENDING, 0),
            queue_dead=counts.get(QUEUE_DEAD, 0),
            events_24h=self.count_events_since(moment - 86400),
            avg_latency_ms=self.latency_average(hours=24, now=moment),
        )


# -- 行 → 数据类 ---------------------------------------------------------------


def _row_to_target(row: sqlite3.Row) -> MonitorTarget:
    return MonitorTarget(
        id=int(row["id"]),
        name=row["name"],
        address=row["address"],
        probe_type=row["probe_type"],
        params=_json_load(row["params_json"], {}),
        group_name=row["group_name"] or "",
        tags=tuple(_json_load(row["tags_json"], [])),
        interval_s=int(row["interval_s"]),
        fail_threshold=int(row["fail_threshold"]),
        recover_threshold=int(row["recover_threshold"]),
        depends_on=tuple(int(item) for item in _json_load(row["depends_on_json"], [])),
        enabled=bool(row["enabled"]),
        remark=row["remark"] or "",
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _row_to_state(row: sqlite3.Row) -> TargetState:
    return TargetState(
        target_id=int(row["target_id"]),
        state=row["state"],
        since=float(row["since"] or 0),
        last_change=float(row["last_change"] or 0),
        consecutive_fail=int(row["consecutive_fail"] or 0),
        consecutive_ok=int(row["consecutive_ok"] or 0),
        flap_count=int(row["flap_count"] or 0),
        last_check_ts=_opt_float(row["last_check_ts"]),
        last_ok_ts=_opt_float(row["last_ok_ts"]),
        last_latency_ms=_opt_float(row["last_latency_ms"]),
        last_detail=row["last_detail"] or "",
        last_notified_ts=_opt_float(row["last_notified_ts"]),
        last_notified_state=row["last_notified_state"] or "",
        suppressed_by=int(row["suppressed_by"]) if row["suppressed_by"] is not None else None,
        updated_at=float(row["updated_at"] or 0),
    )


def _row_to_sample(row: sqlite3.Row) -> ProbeSample:
    return ProbeSample(
        id=int(row["id"]),
        target_id=int(row["target_id"]),
        ts=float(row["ts"]),
        ok=bool(row["ok"]),
        latency_ms=_opt_float(row["latency_ms"]),
        detail=row["detail"] or "",
    )


def _row_to_event(row: sqlite3.Row) -> MonitorEvent:
    return MonitorEvent(
        id=int(row["id"]),
        target_id=int(row["target_id"]),
        ts=float(row["ts"]),
        kind=row["kind"] or "transition",
        from_state=row["from_state"] or "",
        to_state=row["to_state"] or "",
        severity=row["severity"] or "info",
        message=row["message"] or "",
        root_cause_id=int(row["root_cause_id"]) if row["root_cause_id"] is not None else None,
        suppressed=bool(row["suppressed"]),
        suppress_reason=row["suppress_reason"] or "",
    )


def _row_to_queue(row: sqlite3.Row) -> QueueItem:
    return QueueItem(
        id=int(row["id"]),
        created_ts=float(row["created_ts"]),
        channel_id=row["channel_id"],
        title=row["title"] or "",
        body=row["body"] or "",
        target_id=int(row["target_id"]) if row["target_id"] is not None else None,
        event_id=int(row["event_id"]) if row["event_id"] is not None else None,
        severity=row["severity"] or "info",
        refs={str(key): str(value) for key, value in _json_load(row["refs_json"], {}).items()},
        dedup_key=row["dedup_key"] or "",
        status=row["status"] or QUEUE_PENDING,
        retries=int(row["retries"] or 0),
        next_retry_ts=float(row["next_retry_ts"] or 0),
        last_error=row["last_error"] or "",
        claimed_at=_opt_float(row["claimed_at"]),
        sent_ts=_opt_float(row["sent_ts"]),
    )


def _row_to_log(row: sqlite3.Row) -> NotifyLogEntry:
    return NotifyLogEntry(
        id=int(row["id"]),
        ts=float(row["ts"]),
        channel_id=row["channel_id"],
        severity=row["severity"] or "info",
        ok=bool(row["ok"]),
        title=row["title"] or "",
        target_id=int(row["target_id"]) if row["target_id"] is not None else None,
        error=row["error"] or "",
        latency_ms=_opt_float(row["latency_ms"]),
    )


def _opt_float(value: Any) -> float | None:
    return float(value) if value is not None else None
