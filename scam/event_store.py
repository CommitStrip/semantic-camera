"""event_store.py —— 新运行时事件库（收敛设计 §5.1 schema v2 首批表）。

与旧库（scam/db.py，15 张表）物理分离：新运行时写自己的库文件，旧库只读
保留供回退与一次性导入（收敛设计 §5.2），禁止长期双写。

首批表只覆盖阶段 1 的身份/状态合同：
  observations        原始观察（不可变事实，幂等插入）
  events              用户生命周期事件（object_ref 可空——无对象事件是一等公民，
                      这是与旧 event_facts.object_id NOT NULL 的本质区别）
  event_observations  观察↔事件归属（role 区分正常成员与迟到归档）
  evidence            证据资产（哈希+完整性状态，时间与来源）
description_versions / notifications / rule_decisions 在阶段 1 的历史导入需要
完整落点，故随 schema v3 一并建立；理解 worker 的运行时写入仍属阶段 2。

迁移纪律沿本仓 db.py 先例：user_version 钉版本 + 每表必需列校验，防"建表
脚本跑过但结果残缺"被版本号掩盖。

v11（证据与录像引用）：
  observations.time_kind 增加 media_attested / media_relative，并新增
                      media_offset_s（媒体内偏移，录像文件分析时始终记录）；
  evidence_meta       证据旁挂元信息（原为运行时懒建表，现入正式结构）；
  event_evidence      事件↔证据关联（证据按内容哈希存放，一份文件多处引用）；
  recording_refs      事件↔分段录像引用（不再另切片复制录像）；
  runs                运行登记（实时/文件分析、时间基准与流水位）。
升级前先把库文件备份为 <库>.bak-v<旧版本>-<时间>，再迁移。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager

#: 新库 schema 版本（PRAGMA user_version）。结构变更必须递增并写迁移，
#: 且同步修改 init_schema 中的字面量设置语句（PRAGMA 无法参数绑定）。
SCHEMA_VERSION = 13

#: 可升级到当前版本的旧版本号。v4–v10 的表结构彼此一致（v9→v10 只新增
#: 两张 IF NOT EXISTS 表）；升级到 v11 需要重建 observations（时间类型
#: 约束放宽 + 新列），由 _migrate_to_v11 完成，迁移前先备份库文件。
MIGRATABLE_FROM = (4, 5, 6, 7, 8, 9, 10, 11, 12)

#: 观察时间类型（与 observation.TIME_KINDS 一致）。
TIME_KINDS = ("host_receive", "source_capture", "media_attested",
              "media_relative")

#: 事件↔证据关联角色。
EVIDENCE_ROLES = ("best_frame", "crop", "clip")

#: 事件闭合原因白名单（收敛设计 §7：正常停止只记正常原因；崩溃恢复专用于
#: 异常遗留）。投影器是唯一写入者，见 event_projector.py。
END_REASONS = ("quiesce_timeout", "quiesce_gap", "run_end",
               "shutdown", "crash_recovery", "manual_close")

_DDL = """
CREATE TABLE IF NOT EXISTS observations (
  observation_id TEXT PRIMARY KEY,
  camera_id      TEXT NOT NULL,
  run_id         TEXT NOT NULL,
  frame_id       TEXT,
  observed_at    REAL NOT NULL,
  time_kind      TEXT NOT NULL,
  kind           TEXT NOT NULL,
  object_ref     TEXT,
  sub            INTEGER NOT NULL DEFAULT 0,
  payload        TEXT NOT NULL,
  evidence_refs  TEXT NOT NULL DEFAULT '[]',
  received_at    REAL NOT NULL,
  media_offset_s REAL,
  CHECK (kind IN ('change', 'motion', 'object', 'manual')),
  CHECK (time_kind IN ('host_receive', 'source_capture',
                       'media_attested', 'media_relative')),
  CHECK (observed_at > 0),
  CHECK (sub >= 0),
  CHECK (media_offset_s IS NULL OR media_offset_s >= 0)
);
CREATE INDEX IF NOT EXISTS idx_observations_camera_time
  ON observations (camera_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_observations_run
  ON observations (run_id);

CREATE TABLE IF NOT EXISTS events (
  event_id       TEXT PRIMARY KEY,
  camera_id      TEXT NOT NULL,
  run_id         TEXT NOT NULL,
  t_start        REAL NOT NULL,
  t_last         REAL NOT NULL,
  t_end          REAL,
  end_reason     TEXT,
  state          TEXT NOT NULL DEFAULT 'open',
  opened_by_observation TEXT NOT NULL,
  observation_count INTEGER NOT NULL DEFAULT 0,
  kinds_seen     TEXT NOT NULL DEFAULT '[]',
  object_refs    TEXT NOT NULL DEFAULT '[]',
  payload        TEXT,
  pinned         INTEGER NOT NULL DEFAULT 0,
  created_at     REAL NOT NULL,
  updated_at     REAL NOT NULL,
  CHECK (pinned IN (0, 1)),
  CHECK (state IN ('open', 'closed')),
  CHECK (end_reason IS NULL OR end_reason IN
         ('quiesce_timeout', 'quiesce_gap', 'run_end', 'shutdown',
          'crash_recovery', 'manual_close')),
  CHECK (t_last >= t_start),
  CHECK (t_end IS NULL OR t_end >= t_start),
  CHECK (state = 'closed' OR (t_end IS NULL AND end_reason IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_events_camera_time
  ON events (camera_id, t_start DESC);
CREATE INDEX IF NOT EXISTS idx_events_open
  ON events (camera_id) WHERE state = 'open';
-- 一台相机至多一个开放事件：从存储层阻止并行活动容器（沿旧库
-- review_segments 同款先例）。
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_one_open_per_camera
  ON events (camera_id) WHERE state = 'open';

CREATE TABLE IF NOT EXISTS event_observations (
  event_id       TEXT NOT NULL,
  observation_id TEXT NOT NULL,
  role           TEXT NOT NULL,
  attached_at    REAL NOT NULL,
  PRIMARY KEY (event_id, observation_id),
  FOREIGN KEY (event_id) REFERENCES events(event_id),
  FOREIGN KEY (observation_id) REFERENCES observations(observation_id),
  CHECK (role IN ('member', 'late_archive'))
);
CREATE INDEX IF NOT EXISTS idx_event_observations_obs
  ON event_observations (observation_id);

CREATE TABLE IF NOT EXISTS evidence (
  evidence_id TEXT PRIMARY KEY,
  camera_id   TEXT NOT NULL,
  kind        TEXT NOT NULL,
  path        TEXT NOT NULL,
  sha256      TEXT NOT NULL,
  size_bytes  INTEGER NOT NULL,
  t_start     REAL,
  t_end       REAL,
  state       TEXT NOT NULL DEFAULT 'available',
  source      TEXT,
  created_at  REAL NOT NULL,
  CHECK (kind IN ('frame', 'crop', 'clip')),
  CHECK (state IN ('available', 'missing', 'corrupt')),
  CHECK (size_bytes >= 0)
);
CREATE INDEX IF NOT EXISTS idx_evidence_camera_time
  ON evidence (camera_id, t_start DESC);

CREATE TABLE IF NOT EXISTS description_versions (
  description_id   TEXT PRIMARY KEY,
  event_id         TEXT NOT NULL,
  version          INTEGER NOT NULL,
  source           TEXT NOT NULL,
  text             TEXT NOT NULL,
  uncertainty      TEXT NOT NULL,
  evidence_refs    TEXT NOT NULL DEFAULT '[]',
  model_ref        TEXT,
  fingerprint      TEXT,
  t_created        REAL NOT NULL,
  payload          TEXT,
  FOREIGN KEY (event_id) REFERENCES events(event_id),
  UNIQUE (event_id, version),
  CHECK (source IN ('initial_observation', 'pattern', 'vlm', 'human')),
  CHECK (uncertainty IN ('confirmed', 'low', 'high')),
  CHECK (version >= 1)
);
CREATE INDEX IF NOT EXISTS idx_description_versions_event
  ON description_versions (event_id, version);

CREATE TABLE IF NOT EXISTS notifications (
  notification_id  TEXT PRIMARY KEY,
  event_id         TEXT NOT NULL,
  kind             TEXT NOT NULL,
  dedupe_key       TEXT NOT NULL DEFAULT '',
  channel          TEXT NOT NULL DEFAULT 'workbench',
  t_event          REAL,
  created_at       REAL NOT NULL,
  acknowledged_at  REAL,
  user_confirmed_at REAL,
  state            TEXT NOT NULL DEFAULT 'generated',
  text             TEXT NOT NULL,
  payload          TEXT,
  FOREIGN KEY (event_id) REFERENCES events(event_id),
  UNIQUE (event_id, kind, dedupe_key),
  CHECK (kind IN ('initial_fact', 'escalation', 'semantic_update')),
  CHECK (state IN ('generated', 'available', 'acknowledged'))
);
CREATE INDEX IF NOT EXISTS idx_notifications_event
  ON notifications (event_id, created_at);

-- 第 29 轮：外推渠道投递账本。
-- 为什么单独一张表：notifications.state 表达的是"工作台可读取"，
-- 而 MQTT/webhook 各自还要有自己的投递状态。混用一个字段时，
-- 工作台先读就把 state 改成 available，外推扫描 generated 时再也看不到。
CREATE TABLE IF NOT EXISTS notification_deliveries (
  notification_id  TEXT NOT NULL,
  -- 出口名：mqtt / webhook（按渠道分别记录，成功渠道不再重发）
  outlet           TEXT NOT NULL,
  -- pending=待投递 / sent=已成功 / failed=上次失败（可重试）
  state            TEXT NOT NULL DEFAULT 'pending',
  attempts         INTEGER NOT NULL DEFAULT 0,
  last_error       TEXT,
  updated_at       REAL NOT NULL,
  PRIMARY KEY (notification_id, outlet),
  FOREIGN KEY (notification_id) REFERENCES notifications(notification_id),
  CHECK (state IN ('pending', 'sent', 'failed'))
);
CREATE INDEX IF NOT EXISTS idx_deliveries_outlet
  ON notification_deliveries (outlet, state);

CREATE TABLE IF NOT EXISTS rule_decisions (
  decision_id      TEXT PRIMARY KEY,
  event_id         TEXT,
  camera_id        TEXT NOT NULL,
  rule_ref         TEXT NOT NULL,
  zone_id          TEXT,
  severity         TEXT NOT NULL,
  state            TEXT NOT NULL,
  t_start          REAL NOT NULL,
  t_last           REAL NOT NULL,
  t_end            REAL,
  end_reason       TEXT,
  evidence_state   TEXT NOT NULL DEFAULT 'metadata_only',
  payload          TEXT,
  FOREIGN KEY (event_id) REFERENCES events(event_id),
  CHECK (state IN ('open', 'closed')),
  CHECK (severity IN ('low', 'medium', 'high')),
  CHECK (evidence_state IN ('metadata_only', 'image_only', 'full')),
  CHECK (t_last >= t_start),
  CHECK (t_end IS NULL OR t_end >= t_start)
);
CREATE INDEX IF NOT EXISTS idx_rule_decisions_camera_time
  ON rule_decisions (camera_id, t_start DESC);

CREATE TABLE IF NOT EXISTS understanding_attempts (
  attempt_id    TEXT PRIMARY KEY,
  event_id      TEXT NOT NULL,
  outcome       TEXT NOT NULL,
  detail        TEXT,
  model_ref     TEXT,
  t_attempt     REAL NOT NULL,
  FOREIGN KEY (event_id) REFERENCES events(event_id),
  CHECK (outcome IN ('ok', 'failed', 'throttled', 'dropped',
                     'provider_unavailable'))
);
CREATE INDEX IF NOT EXISTS idx_understanding_event
  ON understanding_attempts (event_id, t_attempt DESC);

CREATE TABLE IF NOT EXISTS venue_facts (
  fact_id     TEXT PRIMARY KEY,
  camera_id   TEXT,
  key         TEXT NOT NULL,
  value       TEXT NOT NULL,
  source      TEXT NOT NULL,
  confidence  REAL NOT NULL DEFAULT 1.0,
  t_created   REAL NOT NULL,
  t_expires   REAL,
  CHECK (length(key) > 0),
  CHECK (length(value) > 0)
);
CREATE INDEX IF NOT EXISTS idx_facts_camera
  ON venue_facts (camera_id, t_created DESC);

CREATE TABLE IF NOT EXISTS zones (
  camera TEXT PRIMARY KEY,
  data   TEXT NOT NULL                -- JSON 序列化的区域配置
);

CREATE TABLE IF NOT EXISTS audit_log (
  audit_id    TEXT PRIMARY KEY,
  actor       TEXT NOT NULL,
  role        TEXT NOT NULL,
  action      TEXT NOT NULL,
  target      TEXT,
  result      TEXT NOT NULL,
  detail      TEXT,
  t_audit     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_time
  ON audit_log (t_audit DESC);
CREATE INDEX IF NOT EXISTS idx_audit_action
  ON audit_log (action, t_audit DESC);

CREATE TABLE IF NOT EXISTS pattern_cache (
  pattern_key  TEXT PRIMARY KEY,
  text         TEXT NOT NULL,
  model_ref    TEXT,
  confirmed_at REAL NOT NULL,
  used_at      REAL NOT NULL,
  hits         INTEGER NOT NULL DEFAULT 0,
  -- 事实指纹：重启后复用前仍要核对“是不是同一种情形”。
  -- 没有它，进程重启一次经验就会全部失效（或更糟：被错误复用）。
  fact_signature TEXT,
  reuse_count    INTEGER NOT NULL DEFAULT 0,
  camera_id      TEXT,
  -- 来源事件：回答“这条经验是从哪件事学会的”，便于追溯与撤销判断。
  source_event_id TEXT,
  CHECK (length(pattern_key) > 0),
  CHECK (length(text) > 0),
  CHECK (hits >= 0)
);
CREATE INDEX IF NOT EXISTS idx_pattern_cache_used
  ON pattern_cache (used_at DESC);

-- 情形签名（v10）：事件打开时记下“这是什么情形”，供用户反馈学习匹配。
-- 只描述原始观察（相机、粗场景向量、变化区域、已检出类别），不含模型文本。
CREATE TABLE IF NOT EXISTS situation_signatures (
  event_id      TEXT PRIMARY KEY,
  camera_id     TEXT NOT NULL,
  scene_vector  TEXT,
  regions       TEXT NOT NULL DEFAULT '[]',
  classes       TEXT NOT NULL DEFAULT '[]',
  created_at    REAL NOT NULL,
  -- 学习结果：被哪条用户反馈静默 / 沿用了谁的命名；为空表示未命中。
  quiet_by_event   TEXT,
  label            TEXT,
  label_by_event   TEXT,
  unquieted_at     REAL,
  FOREIGN KEY (event_id) REFERENCES events(event_id)
);
CREATE INDEX IF NOT EXISTS idx_situation_camera
  ON situation_signatures (camera_id, created_at DESC);

-- 用户反馈（v10）：只追加；事件事实与描述版本永不因此改写。
CREATE TABLE IF NOT EXISTS event_feedback (
  feedback_id   TEXT PRIMARY KEY,
  event_id      TEXT NOT NULL,
  display_name  TEXT,
  misreport     INTEGER,
  request_id    TEXT NOT NULL UNIQUE,
  created_at    REAL NOT NULL,
  FOREIGN KEY (event_id) REFERENCES events(event_id),
  CHECK (display_name IS NOT NULL OR misreport IS NOT NULL),
  CHECK (misreport IS NULL OR misreport IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_event_feedback_event
  ON event_feedback (event_id, created_at);

-- 证据旁挂元信息（v11 起入正式结构；此前由裁图写入时懒建，结构相同）。
CREATE TABLE IF NOT EXISTS evidence_meta (
  evidence_id TEXT PRIMARY KEY,
  meta        TEXT NOT NULL,
  created_at  REAL NOT NULL
);

-- 事件↔证据关联（v11）：证据文件按内容哈希存一份，事件只存引用。
CREATE TABLE IF NOT EXISTS event_evidence (
  event_id    TEXT NOT NULL,
  evidence_id TEXT NOT NULL,
  role        TEXT NOT NULL,
  created_at  REAL NOT NULL,
  PRIMARY KEY (event_id, evidence_id, role),
  FOREIGN KEY (event_id) REFERENCES events(event_id),
  FOREIGN KEY (evidence_id) REFERENCES evidence(evidence_id),
  CHECK (role IN ('best_frame', 'crop', 'clip'))
);
CREATE INDEX IF NOT EXISTS idx_event_evidence_evidence
  ON event_evidence (evidence_id);

-- 事件↔分段录像引用（v11）：录像本身一直在录，事件只记"哪一段、段内
-- 第几秒到第几秒"，不再复制切片。跨两段的事件有两条引用。
CREATE TABLE IF NOT EXISTS recording_refs (
  ref_id         TEXT PRIMARY KEY,
  event_id       TEXT NOT NULL,
  camera_id      TEXT NOT NULL,
  segment_path   TEXT NOT NULL,
  segment_start  REAL NOT NULL,
  offset_start_s REAL NOT NULL,
  offset_end_s   REAL NOT NULL,
  t_start        REAL NOT NULL,
  t_end          REAL NOT NULL,
  align          TEXT NOT NULL DEFAULT 'segment_name',
  state          TEXT NOT NULL DEFAULT 'available',
  created_at     REAL NOT NULL,
  FOREIGN KEY (event_id) REFERENCES events(event_id),
  UNIQUE (event_id, segment_path),
  CHECK (state IN ('available', 'missing')),
  CHECK (offset_start_s >= 0),
  CHECK (offset_end_s >= offset_start_s),
  CHECK (t_end >= t_start)
);
CREATE INDEX IF NOT EXISTS idx_recording_refs_event
  ON recording_refs (event_id);
CREATE INDEX IF NOT EXISTS idx_recording_refs_segment
  ON recording_refs (segment_path);

-- 运行登记（v11）：实时值守与文件分析都登记一次运行，记录时间基准
-- （主机接收 / 媒体偏移 + 可信起点 / 仅媒体偏移）与分析流水位。
CREATE TABLE IF NOT EXISTS runs (
  run_id             TEXT PRIMARY KEY,
  camera_id          TEXT NOT NULL,
  mode               TEXT NOT NULL,
  source_ref         TEXT,
  time_kind          TEXT NOT NULL,
  media_anchor       REAL,
  start_trusted      INTEGER NOT NULL DEFAULT 0,
  start_source       TEXT,
  state              TEXT NOT NULL DEFAULT 'running',
  started_at         REAL NOT NULL,
  ended_at           REAL,
  watermark_offset_s REAL,
  frames             INTEGER NOT NULL DEFAULT 0,
  payload            TEXT,
  CHECK (mode IN ('live', 'watch', 'analyze')),
  CHECK (state IN ('running', 'completed', 'interrupted')),
  CHECK (time_kind IN ('host_receive', 'source_capture',
                       'media_attested', 'media_relative')),
  CHECK (start_trusted IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_runs_camera
  ON runs (camera_id, started_at DESC);

-- Candidate hints are local, unconfirmed records. No event/notification FK.
CREATE TABLE IF NOT EXISTS candidate_hints (
  hint_id           TEXT PRIMARY KEY,
  candidate_ref     TEXT NOT NULL,
  camera_id         TEXT NOT NULL,
  run_id            TEXT NOT NULL,
  zone_id           TEXT NOT NULL,
  rule_ref          TEXT NOT NULL,
  status            TEXT NOT NULL DEFAULT 'active',
  first_detected_at REAL NOT NULL,
  hinted_at         REAL NOT NULL,
  threshold_s       REAL NOT NULL,
  transition_at     REAL,
  transition_reason TEXT,
  confirmed_event_id TEXT,
  payload           TEXT NOT NULL,
  CHECK (status IN ('active', 'retracted', 'confirmed_followup'))
);
CREATE INDEX IF NOT EXISTS idx_candidate_hints_camera
  ON candidate_hints (camera_id, hinted_at DESC);

-- 事件间可逆关联（解法②）：同一动作被静默间隔拆成两个事件时，只在此
-- 记一条纯关联行——两事件的 event_id、t_start/t_end、归属与编号全部
-- 零改写，已发通知不重推；可逆=可删（remove_event_link）。理解链可把
-- 两段材料放在一起看，每张帧仍经 event_observations 标明来自哪个事件。
-- 纯增量表：CREATE TABLE IF NOT EXISTS 迁移式建表（init_schema 每次打开
-- 重放 DDL，旧库下一次打开即补齐），不需要版本号推进。
CREATE TABLE IF NOT EXISTS event_links (
  link_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  a_event_id  TEXT NOT NULL,
  b_event_id  TEXT NOT NULL,
  kind        TEXT NOT NULL,
  reason      TEXT,
  created_at  REAL NOT NULL,
  FOREIGN KEY (a_event_id) REFERENCES events(event_id),
  FOREIGN KEY (b_event_id) REFERENCES events(event_id),
  UNIQUE (a_event_id, b_event_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_event_links_a
  ON event_links (a_event_id, kind);
CREATE INDEX IF NOT EXISTS idx_event_links_b
  ON event_links (b_event_id, kind);
"""

#: 迁移后逐表校验的必需列（钉住结构，防残缺建表）。
_REQUIRED_COLUMNS = {
    "zones": ("camera", "data"),
    "observations": ("observation_id", "camera_id", "run_id", "frame_id",
                     "observed_at", "time_kind", "kind", "object_ref",
                     "payload", "evidence_refs", "received_at",
                     "media_offset_s"),
    "events": ("event_id", "camera_id", "run_id", "t_start", "t_last",
               "t_end", "end_reason", "state", "opened_by_observation",
               "observation_count", "kinds_seen", "object_refs", "pinned"),
    "event_observations": ("event_id", "observation_id", "role",
                           "attached_at"),
    "evidence": ("evidence_id", "camera_id", "kind", "path", "sha256",
                 "size_bytes", "state", "created_at"),
    "description_versions": ("description_id", "event_id", "version", "source",
                             "text", "uncertainty", "evidence_refs",
                             "t_created"),
    "notifications": ("notification_id", "event_id", "kind", "dedupe_key",
                      "channel", "created_at", "state", "text"),
    # 第 29 轮：每条通知 × 每个外推渠道的投递状态。
    # 与 workbench 的 state 分开存，避免"工作台读过"吞掉外发。
    "notification_deliveries": ("notification_id", "outlet", "state",
                                "attempts", "updated_at"),
    "rule_decisions": ("decision_id", "camera_id", "rule_ref", "severity",
                       "state", "t_start", "t_last"),
    "understanding_attempts": ("attempt_id", "event_id", "outcome", "detail",
                               "model_ref", "t_attempt"),
    "event_evidence": ("event_id", "evidence_id", "role", "created_at"),
    "recording_refs": ("ref_id", "event_id", "camera_id", "segment_path",
                       "segment_start", "offset_start_s", "offset_end_s",
                       "t_start", "t_end", "state"),
    "runs": ("run_id", "camera_id", "mode", "time_kind", "media_anchor",
             "start_trusted", "state", "started_at", "watermark_offset_s"),
    "candidate_hints": ("hint_id", "candidate_ref", "camera_id", "run_id",
                        "zone_id", "rule_ref", "status", "first_detected_at",
                        "hinted_at", "threshold_s", "transition_at",
                        "transition_reason", "confirmed_event_id", "payload"),
    "event_links": ("link_id", "a_event_id", "b_event_id", "kind",
                    "reason", "created_at"),
}

_PRE_V12_COLUMNS = {table: columns for table, columns in
                    _REQUIRED_COLUMNS.items() if table != "candidate_hints"}

#: 只在 v11 之前就存在的表上做"迁移前"列校验（新列由迁移补上）。
_PRE_V11_COLUMNS = {
    table: tuple(c for c in columns if c not in ("media_offset_s", "pinned"))
    for table, columns in _REQUIRED_COLUMNS.items()
    if table not in ("event_evidence", "recording_refs", "runs",
                     "candidate_hints")
}


def connect(path):
    """打开新运行时事件库（WAL + 外键 + busy 超时）。调用方负责 close。"""
    # 单写者合同由 EventProjector 所在线程串行执行；采集线程与测试线程可能
    # 不同，因此连接必须允许跨线程使用。真正的并发保护由投影器/存储单写者
    # 语义与 SQLite 事务承担，不能依赖 Python 线程归属做隐式互斥。
    raw = str(path)
    if raw != ":memory:" and not raw.startswith("file:"):
        from .platform import to_long_path
        parent = os.path.dirname(os.path.abspath(raw))
        if parent:
            os.makedirs(to_long_path(parent), exist_ok=True)
    conn = sqlite3.connect(raw, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _table_columns(conn, table):
    """表值函数参数绑定取列名——表名不拼接进 SQL。

    用下标取列而不是名字：`init_schema` 可能被未设置 row_factory 的连接调用，
    按名字取会抛 TypeError，把"结构检查"变成"调用方式检查"。
    """
    return {row[0] for row in conn.execute(
        "SELECT name FROM pragma_table_info(?)", (table,))}


def _check_columns(conn, required):
    for table, columns in required.items():
        present = _table_columns(conn, table)
        if present:
            missing = [c for c in columns if c not in present]
            if missing:
                raise RuntimeError("事件库表 %s 缺列 %s——结构残缺，拒绝继续"
                                   % (table, missing))


def _db_file(conn):
    """主库文件路径；内存库/临时库返回 None。"""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            return row[2] or None
    return None


MAX_BACKUPS = 2


def _prune_old_backups(db_path, *, newest=None, keep=MAX_BACKUPS):
    """只保留最近 keep 份 `.bak-v*` 备份文件，其余删除。"""
    import glob
    pattern = glob.escape(str(db_path)) + ".bak-v*"
    candidates = [p for p in glob.glob(pattern) if os.path.isfile(p)]
    if len(candidates) <= keep:
        return
    others = [p for p in candidates if p != newest]
    others.sort(key=lambda p: (
        os.path.getmtime(p) if os.path.exists(p) else 0.0,
        os.path.getctime(p) if os.path.exists(p) else 0.0,
        p,
    ))
    ordered = others + ([newest] if newest and newest in candidates else [])
    for old_path in ordered[:-keep]:
        try:
            os.unlink(old_path)
        except OSError:
            pass


def backup_before_migration(conn, from_version, *, now=None):
    """迁移前整库备份：<库>.bak-v<旧版本>-<YYYYmmdd-HHMMSS>。

    用 SQLite 在线备份接口（含 WAL 中尚未回写的内容），不是裸复制文件。
    备份失败即拒绝迁移——没有退路的结构变更不做。备份只保留最近 2 份。
    返回备份路径；内存库返回 None。
    """
    path = _db_file(conn)
    if not path:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    target = "%s.bak-v%d-%s" % (path, int(from_version), stamp)
    suffix = 1
    while os.path.exists(target):
        target = "%s.bak-v%d-%s-%d" % (path, int(from_version), stamp, suffix)
        suffix += 1
    if conn.in_transaction:
        conn.commit()
    try:
        dest = sqlite3.connect(target)
        try:
            conn.backup(dest)
        finally:
            dest.close()
    except sqlite3.Error as exc:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise RuntimeError("事件库迁移前备份失败，拒绝迁移: %s" % (exc,)) from exc
    if now is not None:
        try:
            os.utime(target, (float(now), float(now)))
        except OSError:
            pass
    _prune_old_backups(path, newest=target, keep=MAX_BACKUPS)
    return target


def _split_sql_statements(sql_script):
    """按 SQLite 语法边界把多条 DDL 拆分为单条语句（不使用 executescript）。"""
    statements = []
    buf = []
    for line in str(sql_script).splitlines():
        stripped = line.strip()
        if not buf and (not stripped or stripped.startswith("--")):
            continue
        buf.append(line)
        candidate = "\n".join(buf)
        if sqlite3.complete_statement(candidate):
            stmt = candidate.strip()
            if stmt:
                statements.append(stmt)
            buf = []
    if buf:
        tail = "\n".join(buf).strip()
        if tail:
            statements.append(tail)
    return statements


def _detect_half_migrated(conn, version):
    """检测半迁移状态；若命中则拒绝启动并提示从 `.bak-v*` 备份恢复。"""
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "observations_v11" in tables:
        raise RuntimeError(
            "检测到事件库处于半迁移状态（残留 observations_v11 临时表），"
            "拒绝启动；请从 .bak-v* 备份文件恢复数据库"
        )
    v11_only_tables = {"event_evidence", "recording_refs", "runs"}
    obs_cols = _table_columns(conn, "observations") if "observations" in tables else set()
    if 0 < version < 11:
        if (v11_only_tables & tables) or ("media_offset_s" in obs_cols):
            raise RuntimeError(
                "检测到事件库处于半迁移状态（版本 v%s 存在部分 v11 表或列），"
                "拒绝启动；请从 .bak-v* 备份文件恢复数据库" % (version,)
            )
    elif version == 0 and obs_cols and "media_offset_s" not in obs_cols:
        if v11_only_tables & tables:
            raise RuntimeError(
                "检测到事件库处于半迁移状态（未定版旧库混入部分 v11 表），"
                "拒绝启动；请从 .bak-v* 备份文件恢复数据库"
            )
    elif version == 11 and "candidate_hints" in tables:
        raise RuntimeError("检测到事件库处于半迁移状态（v11 混入候选提示表）")


def _rebuild_observations_v11_in_tx(conn):
    """在已开启的 BEGIN IMMEDIATE 事务中重建 observations 表（外键已在事务前关闭）。"""
    columns = _table_columns(conn, "observations")
    if "media_offset_s" in columns:
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table'"
            " AND name='observations'").fetchone()[0] or ""
        if "media_relative" in sql:
            return False                     # 已是 v11 结构（幂等）
    ddl = _DDL[_DDL.index("CREATE TABLE IF NOT EXISTS observations ("):
               _DDL.index("CREATE INDEX IF NOT EXISTS idx_observations_camera_time")]
    ddl = ddl.replace("CREATE TABLE IF NOT EXISTS observations (",
                      "CREATE TABLE observations_v11 (")
    old_cols = [c for c in ("observation_id", "camera_id", "run_id",
                            "frame_id", "observed_at", "time_kind", "kind",
                            "object_ref", "sub", "payload", "evidence_refs",
                            "received_at", "media_offset_s")
                if c in columns]
    col_list = ", ".join(old_cols)
    for stmt in _split_sql_statements(ddl):
        conn.execute(stmt)
    conn.execute("INSERT INTO observations_v11 (%s) SELECT %s FROM"
                 " observations" % (col_list, col_list))
    conn.execute("DROP TABLE observations")
    conn.execute("ALTER TABLE observations_v11 RENAME TO observations")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_observations_camera_time"
                 " ON observations (camera_id, observed_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_observations_run"
                 " ON observations (run_id)")
    broken = conn.execute("PRAGMA foreign_key_check").fetchall()
    if broken:
        raise RuntimeError("迁移后外键核对失败（%d 处）" % (len(broken),))
    return True


def _rebuild_observations_v11(conn):
    """observations 重建：独立调用时自带事务与外键开关；已在事务内时直接执行。"""
    if conn.in_transaction:
        return _rebuild_observations_v11_in_tx(conn)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        rebuilt = _rebuild_observations_v11_in_tx(conn)
        conn.commit()
        return rebuilt
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def backfill_evidence_links(conn, *, now=None):
    """把 v11 之前的证据补进 event_evidence（幂等，可重复执行）。

    旧版证据与事件的关系只存在于两处：事件 payload 里的
    best_frame_evidence_id，以及文件名里内嵌的事件号（裁图
    <事件>_<裁图>.jpg、切片 clips/<事件>.mp4）。这里按这两处如实补链，
    找不到对应事件的证据不猜归属。返回新增链接数。
    """
    stamp = now if now is not None else time.time()
    added = 0
    event_ids = {row[0] for row in conn.execute("SELECT event_id FROM events")}
    evidence = {row[0]: (row[1], row[2]) for row in conn.execute(
        "SELECT evidence_id, kind, path FROM evidence")}

    def _link(event_id, evidence_id, role):
        cur = conn.execute(
            "INSERT OR IGNORE INTO event_evidence"
            " (event_id, evidence_id, role, created_at) VALUES (?,?,?,?)",
            (event_id, evidence_id, role, stamp))
        return cur.rowcount == 1

    for event_id, payload in conn.execute(
            "SELECT event_id, payload FROM events WHERE payload IS NOT NULL"
    ).fetchall():
        try:
            data = json.loads(payload or "{}")
        except (TypeError, ValueError):
            continue
        evidence_id = data.get("best_frame_evidence_id") if isinstance(
            data, dict) else None
        if evidence_id in evidence:
            added += _link(event_id, evidence_id, "best_frame")
    for evidence_id, (kind, path) in evidence.items():
        name = str(path or "").replace("\\", "/").rsplit("/", 1)[-1]
        if kind == "crop":
            candidate = name.split("_", 1)[0]
            role = "crop"
        elif kind == "clip" and name.endswith(".mp4"):
            candidate = name[:-4]
            role = "clip"
        else:
            continue
        if candidate in event_ids:
            added += _link(candidate, evidence_id, role)
    return added


def _seed_notification_deliveries(conn, *, outlets=("mqtt", "webhook")):
    """升级 v13：按旧 state 引导渠道投递账本（幂等，绝不重发历史）。

    规则（保守优先）：
    - 旧 state='generated'：当时既没被工作台读过、也没被外推过 ->
      记 pending，允许正常投递（保持它原本的命运）。
    - 旧 state 为 available/acknowledged：已被工作台读过，历史外推语义
      不可考 -> 直接记 sent，**绝不重发**，避免升级瞬间刷屏。
    - quiet 通知：按产品语义只进工作台，两个渠道直接记 sent（零次发送）。
    """
    import json as _json
    now = time.time()
    rows = conn.execute(
        "SELECT notification_id, state, payload FROM notifications"
    ).fetchall()
    for row in rows:
        nid = row[0]
        state = row[1]
        raw = row[2]
        quiet = False
        if raw:
            try:
                parsed = _json.loads(raw)
                quiet = bool(isinstance(parsed, dict) and parsed.get("quiet"))
            except (TypeError, ValueError):
                quiet = False
        if quiet or state in ("available", "acknowledged"):
            seed_state = "sent"       # 不重发
        else:
            seed_state = "pending"    # 原本还没送过，允许投递
        for outlet in outlets:
            conn.execute(
                "INSERT OR IGNORE INTO notification_deliveries"
                " (notification_id, outlet, state, attempts, updated_at)"
                " VALUES (?,?,?,?,?)",
                (nid, outlet, seed_state, 0 if seed_state == "pending" else 1,
                 now))



def init_schema(conn):
    """建表 + 钉 user_version + 逐表校验必需列。幂等；结构残缺即报错。

    旧库（v4–v10）升级到 v11：先校验旧结构完整、拦截半迁移状态，再整库备份，
    然后在 BEGIN IMMEDIATE 事务中逐条 execute（禁止隐式提交）
    建新表、补齐 pinned 列、重建 observations 并补齐证据链接，最后才提升版本号；
    任何一步失败整体 rollback。
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError("事件库 schema 版本不符: 库=%s 代码=%s "
                           "（库版本高于程序，请升级程序）" % (version,
                                                          SCHEMA_VERSION))
    _detect_half_migrated(conn, version)
    migrating = 0 < version < SCHEMA_VERSION
    observation_cols = _table_columns(conn, "observations")
    event_cols = _table_columns(conn, "events")
    unversioned_legacy = (
        version == 0
        and bool(observation_cols)
        and "media_offset_s" not in observation_cols
    )
    needs_pinned = bool(event_cols) and "pinned" not in event_cols
    if unversioned_legacy:
        # 未钉版本号但已有旧结构（建表后未写版本号的残留库）：按旧结构迁移。
        _check_columns(conn, _PRE_V11_COLUMNS if version < 11
                       else _PRE_V12_COLUMNS)
        backup_before_migration(conn, 0)
        migrating = True
    elif migrating:
        if version not in MIGRATABLE_FROM:
            raise RuntimeError(
                "事件库 schema 版本过旧且无迁移路径: 库=%s 代码=%s"
                % (version, SCHEMA_VERSION))
        # 先验已存在的表：残缺结构在跑 DDL 之前就被拦下，错误可定位。
        _check_columns(conn, _PRE_V11_COLUMNS if version < 11
                       else _PRE_V12_COLUMNS)
        backup_before_migration(conn, version)
    else:
        _check_columns(
            conn, _PRE_V11_COLUMNS if needs_pinned else
            (_PRE_V12_COLUMNS if version == 11 else _REQUIRED_COLUMNS)
        )
        if needs_pinned:
            backup_before_migration(conn, version)

    if conn.in_transaction:
        conn.commit()
    if migrating:
        conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in _split_sql_statements(_DDL):
            conn.execute(stmt)
        if "pinned" not in _table_columns(conn, "events"):
            conn.execute(
                "ALTER TABLE events ADD COLUMN pinned INTEGER NOT NULL"
                " DEFAULT 0 CHECK (pinned IN (0, 1))"
            )
        if migrating and version < 11:
            _rebuild_observations_v11(conn)
            backfill_evidence_links(conn)
        if migrating and version < 13:
            # 第 29 轮升级：投递账本从旧 state 引导。
            # 旧库只有 workbench 的 state，没有渠道级状态。为了**不把历史
            # 通知整批重新发出**：
            #   - 旧 state='generated' 的，说明当时还没被工作台读过、也还没
            #     被外推过 -> 记 pending，允许正常投递（这是它本来的命运）；
            #   - 旧 state 已是 available/acknowledged 的，说明已被读过，
            #     历史外推语义不明 -> 直接记 sent，**绝不重发**。
            _seed_notification_deliveries(conn)
        # 必需列校验必须在提升版本号**之前**完成：否则结构残缺的旧库会被
        # 先标成新版本，之后再也不会被检查。
        _check_columns(conn, _REQUIRED_COLUMNS)
        if version == 0 or migrating:
            # 字面量必须与 SCHEMA_VERSION 同步递增（PRAGMA 无法参数绑定；
            # 写后回读钉住两者一致，漏改即在此失败）。
            conn.execute("PRAGMA user_version=13")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise RuntimeError("事件库 schema 版本不符: 库=%s 代码=%s"
                               % (version, SCHEMA_VERSION))
        for table, columns in _REQUIRED_COLUMNS.items():
            present = _table_columns(conn, table)
            missing = [c for c in columns if c not in present]
            if missing:
                raise RuntimeError("事件库表 %s 缺列 %s——结构残缺，拒绝继续"
                                   % (table, missing))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        if migrating:
            conn.execute("PRAGMA foreign_keys=ON")


MAX_UNATTACHED_LIMIT = 200
MAX_CAPACITY_EVICTION_LIMIT = 200


class EventStore:
    #: 外推出口名（投递账本按此分渠道记账）。
    NOTIFY_OUTLETS = ("mqtt", "webhook")
    #: 材料池容量淘汰的**内存账视图**接线点（解法④只读查询用）。
    #: 淘汰账本无 SQLite 持久化（见 list_capacity_evictions docstring）；
    #: 缺省 None = 未接内存账，查询如实返回空列表。
    materials_pool = None

    """新运行时事件库的存储端口（投影器唯一的持久化依赖）。

    事务纪律：独立调用时每个方法自成一个事务；投影器的一次 observe 通过
    ``transaction()`` 把观察、事件、归属与计数合并为单一事务（块内写入传
    ``commit=False``）。幂等插入返回 False 而不是报错，供投影器执行
    "重复投递去重"合同。
    """

    def __init__(self, path):
        self.path = str(path)
        self.conn = connect(path)
        init_schema(self.conn)

    @contextmanager
    def transaction(self):
        """显式事务边界：块内所有写入必须传 ``commit=False``。

        投影器的一次 observe 必须把观察、事件、归属和审计变更作为单一事务提交；
        任一步异常整体回滚，不允许留下空事件或未归属观察。
        """
        if self.conn.in_transaction:
            raise RuntimeError("EventStore.transaction 不允许嵌套或复用在途事务")
        try:
            yield self
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def close(self):
        self.conn.close()

    def add_candidate_hint(self, hint):
        """Insert once; this table has no path to formal event delivery."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO candidate_hints"
            " (hint_id,candidate_ref,camera_id,run_id,zone_id,rule_ref,"
            " first_detected_at,hinted_at,threshold_s,payload)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (hint["hint_id"], hint["candidate_ref"], hint["camera_id"],
             hint["run_id"], hint["zone_id"], hint["rule_ref"],
             hint["first_detected_at"], hint["observed_at"],
             hint["threshold_s"], json.dumps(hint, ensure_ascii=False)))
        self.conn.commit()
        return cur.rowcount == 1

    def transition_candidate_hints(self, candidate_ref, status, transition_at,
                                   transition_reason, confirmed_event_id=None):
        if status not in ("retracted", "confirmed_followup"):
            raise ValueError("invalid candidate status")
        cur = self.conn.execute(
            "UPDATE candidate_hints SET status=?,transition_at=?,"
            "transition_reason=?,confirmed_event_id=?"
            " WHERE candidate_ref=? AND status='active'",
            (status, transition_at, transition_reason, confirmed_event_id,
             candidate_ref))
        self.conn.commit()
        return cur.rowcount

    def list_candidate_hints(self, *, camera_id=None, limit=50):
        sql = "SELECT * FROM candidate_hints"
        params = []
        if camera_id is not None:
            sql += " WHERE camera_id=?"
            params.append(camera_id)
        sql += " ORDER BY hinted_at DESC LIMIT ?"
        params.append(min(max(int(limit), 1), 200))
        rows = []
        for row in self.conn.execute(sql, params):
            item = json.loads(row["payload"])
            item.update({"status": row["status"],
                         "hinted_at": row["hinted_at"],
                         "transition_at": row["transition_at"],
                         "transition_reason": row["transition_reason"],
                         "confirmed_event_id": row["confirmed_event_id"]})
            rows.append(item)
        return rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---- 观察（不可变事实） ----

    def record_observation(self, obs, received_at=None, *, commit=True):
        """插入观察。已存在（同 observation_id）返回 False，行不变。

        ``commit=False`` 仅供 ``transaction()`` 块内使用。
        """
        now = received_at if received_at is not None else time.time()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO observations"
            " (observation_id, camera_id, run_id, frame_id, observed_at,"
            "  time_kind, kind, object_ref, sub, payload, evidence_refs,"
            "  received_at, media_offset_s)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (obs.observation_id, obs.camera_id, obs.run_id, obs.frame_id,
             obs.observed_at, obs.time_kind, obs.kind, obs.object_ref,
             obs.sub, obs.payload_json(),
             json.dumps(list(obs.evidence_refs), ensure_ascii=False), now,
             getattr(obs, "media_offset_s", None)))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def get_observation(self, observation_id):
        return self.conn.execute(
            "SELECT * FROM observations WHERE observation_id=?",
            (observation_id,)).fetchone()

    def latest_observed_at(self, camera_id, run_id=None):
        """已持久化观察的最大原始时间（流水位）。

        用于区分“按时间顺序的新观察”与真正迟到的乱序观察；不能仅凭
        merge_gap 把落在旧事件尾部的顺序观察误归档。

        - 指定 run_id：只看该运行（文件分析按媒体时间轴推进，各次分析的
          时间轴互不可比，必须按运行各算各的流水位）；
        - 不指定：相机级流水位（实时值守跨重启保留），但不含媒体时间轴的
          观察——录像文件的时间可能早于或晚于实时流，不能拿来判乱序。
        """
        if run_id is not None:
            row = self.conn.execute(
                "SELECT MAX(observed_at) AS latest FROM observations"
                " WHERE camera_id=? AND run_id=?",
                (camera_id, run_id)).fetchone()
        else:
            row = self.conn.execute(
                "SELECT MAX(observed_at) AS latest FROM observations"
                " WHERE camera_id=? AND time_kind IN"
                " ('host_receive', 'source_capture')",
                (camera_id,)).fetchone()
        return row["latest"] if row is not None else None

    # ---- 事件生命周期（唯一写入者是 EventProjector） ----

    def open_event(self, event_id, camera_id, run_id, opened_by_observation,
                   t_start, created_at=None, *, commit=True):
        """建开放事件。event_id 已存在返回 False（幂等重放）。"""
        now = created_at if created_at is not None else time.time()
        try:
            self.conn.execute(
                "INSERT INTO events (event_id, camera_id, run_id, t_start,"
                " t_last, state, opened_by_observation, observation_count,"
                " created_at, updated_at)"
                " VALUES (?,?,?,?,?, 'open', ?, 0, ?, ?)",
                (event_id, camera_id, run_id, t_start, t_start,
                 opened_by_observation, now, now))
        except sqlite3.IntegrityError as exc:
            # SQLite 唯一索引冲突报文只含列名（events.camera_id），
            # 不含索引名；两种写法都按"违反唯一开放合同"转译。
            if "events.camera_id" in str(exc) or \
                    "idx_events_one_open_per_camera" in str(exc):
                raise RuntimeError("相机 %s 已有开放事件，投影器违反唯一"
                                   "开放合同: %s" % (camera_id, exc)) from exc
            raise
        if commit:
            self.conn.commit()
        return True

    def advance_event(self, event_id, *, t_last=None, t_start=None,
                      kind=None, object_ref=None, updated_at=None, commit=True):
        """推进开放事件：t_last/t_start 单调、kinds/object_refs 只累积、
        observation_count 自增。事件不存在或已闭合返回 False。"""
        row = self.get_event(event_id)
        if row is None or row["state"] != "open":
            return False
        now = updated_at if updated_at is not None else time.time()
        new_start = min(row["t_start"], t_start) if t_start is not None \
            else row["t_start"]
        new_last = max(row["t_last"], t_last) if t_last is not None \
            else row["t_last"]
        kinds = set(json.loads(row["kinds_seen"]))
        if kind is not None:
            kinds.add(kind)
        objs = set(json.loads(row["object_refs"]))
        if object_ref is not None:
            objs.add(object_ref)
        self.conn.execute(
            "UPDATE events SET t_start=?, t_last=?, observation_count=?,"
            " kinds_seen=?, object_refs=?, updated_at=? WHERE event_id=?"
            " AND state='open'",
            (new_start, new_last, row["observation_count"] + 1,
             json.dumps(sorted(kinds), ensure_ascii=False),
             json.dumps(sorted(objs), ensure_ascii=False), now, event_id))
        if commit:
            self.conn.commit()
        return True

    def close_event(self, event_id, t_end, end_reason, *, updated_at=None,
                    commit=True):
        """闭合事件。t_end 不得早于 t_start；重复闭合返回 False 且行不变。"""
        if end_reason not in END_REASONS:
            raise ValueError("未知 end_reason: %r（白名单 %s）"
                             % (end_reason, END_REASONS))
        now = updated_at if updated_at is not None else time.time()
        row = self.get_event(event_id)
        if row is None or row["state"] != "open":
            return False
        if t_end < row["t_start"]:
            raise ValueError("t_end 早于 t_start: %r < %r"
                             % (t_end, row["t_start"]))
        self.conn.execute(
            "UPDATE events SET t_end=?, end_reason=?, state='closed',"
            " updated_at=? WHERE event_id=? AND state='open'",
            (t_end, end_reason, now, event_id))
        if commit:
            self.conn.commit()
        return True

    def close_all_open(self, end_reason, *, updated_at=None, commit=True,
                       camera_ids=None):
        """批量闭合开放事件（正常停机/崩溃恢复）。事件终止时刻取
        最后一次观察（观察停止即事件结束，诚实口径）。

        camera_ids：只闭合这些相机的开放事件。实时值守与文件分析可能同时
        使用同一个库，一方启动时不得把另一方正在进行的事件当遗留收口。
        """
        if end_reason not in END_REASONS:
            raise ValueError("未知 end_reason: %r" % (end_reason,))
        now = updated_at if updated_at is not None else time.time()
        rows = self.conn.execute(
            "SELECT event_id, t_last, camera_id FROM events WHERE state='open'"
        ).fetchall()
        if camera_ids is not None:
            wanted = set(camera_ids)
            rows = [row for row in rows if row["camera_id"] in wanted]
        for row in rows:
            self.close_event(row["event_id"], row["t_last"], end_reason,
                             updated_at=now, commit=False)
        if commit:
            self.conn.commit()
        return len(rows)

    def get_event(self, event_id):
        return self.conn.execute(
            "SELECT * FROM events WHERE event_id=?",
            (event_id,)).fetchone()

    def get_open_event(self, camera_id):
        return self.conn.execute(
            "SELECT * FROM events WHERE camera_id=? AND state='open'",
            (camera_id,)).fetchone()

    def list_open_events(self):
        return self.conn.execute(
            "SELECT * FROM events WHERE state='open' ORDER BY t_start"
        ).fetchall()

    def find_events_spanning(self, camera_id, t):
        """命中 [t_start, t_end]（闭合）或 [t_start, ∞)（开放）的事件。
        迟到观察归档判定的依据——只按原始时间与相机身份，不看文本。"""
        return self.conn.execute(
            "SELECT * FROM events WHERE camera_id=? AND t_start<=?"
            " AND (t_end IS NULL OR t_end>=?) ORDER BY t_start",
            (camera_id, t, t)).fetchall()

    def find_archive_targets(self, camera_id, run_id, t, window_s):
        """同相机同运行、可承接迟到观察的已闭合事件候选。

        候选条件（按 t_start 升序返回，投影器取最近一个）：
        - 时间窗命中：t_start ≤ t ≤ t_end（观察本就发生在该事件期内）；
        - 缓冲尾邻接：t_end < t ≤ t_end + window_s（事件闭合后才送达的
          同流缓冲观察，按时间相邻归入该段历史）。
        候选查询先以 t_end ≥ t − window_s 收窄，两种命中都不可能落在
        窗口之外，结果与全表判定一致。"""
        return self.conn.execute(
            "SELECT * FROM events WHERE camera_id=? AND run_id=?"
            " AND state='closed' AND t_end IS NOT NULL AND t_end>=?"
            " ORDER BY t_start",
            (camera_id, run_id, t - window_s)).fetchall()

    # ---- 观察↔事件归属 ----

    def attach_observation(self, event_id, observation_id, role,
                           *, attached_at=None, commit=True):
        """登记归属。同一对已存在返回 False；role ∈ {member, late_archive}。"""
        if role not in ("member", "late_archive"):
            raise ValueError("未知归属角色: %r" % (role,))
        now = attached_at if attached_at is not None else time.time()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO event_observations"
            " (event_id, observation_id, role, attached_at)"
            " VALUES (?,?,?,?)", (event_id, observation_id, role, now))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def attachment_of(self, observation_id):
        """观察的当前归属（一条观察至多归属一个事件）。无归属返回 None。"""
        return self.conn.execute(
            "SELECT * FROM event_observations WHERE observation_id=?",
            (observation_id,)).fetchone()

    def list_unattached_observations(self, camera_id=None, from_ts=None,
                                     to_ts=None,
                                     limit=MAX_UNATTACHED_LIMIT):
        """未归属观察按时间升序查询（解法③「未归属可查」）。

        未归属 = 尚无 event_observations 归属行的观察——含迟到但对不上
        任何事件的对象结果。camera_id / from_ts / to_ts 为可选过滤
        （时间闭区间）；limit 截断取最早一批，上限 MAX_UNATTACHED_LIMIT
        （调用方传更大值会被收窄，不炸查询）。
        """
        capped = max(1, min(int(limit), MAX_UNATTACHED_LIMIT))
        sql = ("SELECT o.* FROM observations o"
               " LEFT JOIN event_observations eo"
               " ON eo.observation_id = o.observation_id"
               " WHERE eo.observation_id IS NULL")
        params = []
        if camera_id:
            sql += " AND o.camera_id = ?"
            params.append(str(camera_id))
        if from_ts is not None:
            sql += " AND o.observed_at >= ?"
            params.append(float(from_ts))
        if to_ts is not None:
            sql += " AND o.observed_at <= ?"
            params.append(float(to_ts))
        sql += " ORDER BY o.observed_at ASC, o.observation_id ASC LIMIT ?"
        params.append(capped)
        return self.conn.execute(sql, params).fetchall()

    def max_event_media_offset_s(self, event_id):
        """事件观察里最大的非空 media_offset_s（解法⑤事件级定位）。

        桌面跳回原片时定位优先级：事件级偏移 > run 级 watermark——事件
        的观察可能散布在比 run 水印更深的媒体位置。无观察或所有观察都
        没有媒体偏移时返回 None，调用方如实回退。只读查询，不写任何行。
        """
        row = self.conn.execute(
            "SELECT MAX(o.media_offset_s) AS max_offset"
            " FROM observations o"
            " JOIN event_observations eo"
            " ON eo.observation_id = o.observation_id"
            " WHERE eo.event_id = ?", (event_id,)).fetchone()
        if row is None:
            return None
        return row["max_offset"]

    def list_capacity_evictions(self, event_id=None, camera_id=None,
                                limit=MAX_CAPACITY_EVICTION_LIMIT,
                                ledger=None):
        """材料池容量淘汰账只读查询（解法④「被选帧丢掉后还能取回」）。

        第一版诚实边界（**不伪造持久化**）：容量淘汰账目前**只存在于
        ``event_materials.EventMaterialPool`` 的进程内存**（池级
        ``_evictions`` 与逐事件 ``entry.evictions`` 各自最多 32 条、滚动
        覆盖），SQLite 没有对应表。本查询扫的是传入的**内存账视图**
        （``ledger`` 参数，duck-typed：有 callable ``snapshot()``；缺省
        回退实例属性 ``materials_pool``），不是持久化表。两者都缺席时
        返回空列表——此时"查无记录"**不等于**"没有淘汰"，调用方
        （materials/retrieval 端点）须以 gaps=[{"kind":
        "ledger_unavailable", ...}]（原因写明 ledger_not_persisted）
        如实披露缺口，不得把查不到说成没有损失。

        已知如实缺口（第一版，随内存账形态如实存在）：
        - 账本有界且无持久化：滚出 32 条窗口的旧行取不回；池计数
          ``counts.frames_evicted`` 与可见行数之差即缺口规模，由端点记
          为 ledger_window_truncated；
        - ``task_frame_budget`` 原因的淘汰只记在聚合计划账（FramePlan）
          里，不进池级/事件级账本列表，本查询取不到。

        返回账目行 dict 列表（``snapshot()`` 已深拷贝，再逐行浅拷贝隔离），
        含 ``reason``/``retrieval_ref``/``media_offset_s``/``segment_path``
        等定位字段（凡淘汰时输入行已有的定位字段如实保留）；按
        ``at_mono_ms`` 降序（缺值排后，frame_id 升序保稳定）；
        event_id/camera_id 可选过滤；limit 收窄到 [1, 200]。只读——
        不写库、不改池、不解码媒体。
        """
        view = ledger if ledger is not None else getattr(
            self, "materials_pool", None)
        if view is None or not callable(getattr(view, "snapshot", None)):
            return []
        snap = view.snapshot()
        if not isinstance(snap, dict):
            return []
        seen = set()
        rows = []

        def _collect(candidates):
            for row in candidates or ():
                if not isinstance(row, dict):
                    continue
                key = (row.get("reason"), row.get("event_id"),
                       row.get("frame_id"), row.get("material_id"),
                       row.get("at_mono_ms"))
                if key in seen:
                    continue
                seen.add(key)
                rows.append(dict(row))

        for page in snap.get("events") or ():
            if isinstance(page, dict):
                _collect(page.get("evictions"))
        _collect(snap.get("recent_evictions"))
        if event_id:
            wanted = str(event_id)
            rows = [row for row in rows if row.get("event_id") == wanted]
        if camera_id:
            wanted = str(camera_id)
            rows = [row for row in rows if row.get("camera_id") == wanted]
        rows.sort(key=lambda row: (
            -(row.get("at_mono_ms") if row.get("at_mono_ms") is not None
              else float("-inf")),
            str(row.get("frame_id") or "")))
        capped = max(1, min(int(limit), MAX_CAPACITY_EVICTION_LIMIT))
        return rows[:capped]

    # ---- 事件间可逆关联（解法②：静默拆分的可逆关联） ----

    def add_event_link(self, a_event_id, b_event_id, kind, reason,
                       *, commit=True):
        """登记一条事件间可逆关联；同一 (a, b, kind) 已存在返回 False（幂等）。

        纯关联表：不写 events，不改 event_id/t_start/t_end/归属/编号，
        已发通知不重推（通知面不在本库）。kind 目前由投影器在 quiesce_gap
        拆分分支写 'quiesce_split'（reason 带间隔秒数）；可逆=可用
        remove_event_link 删除。事务内使用传 ``commit=False``。
        """
        now = time.time()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO event_links"
            " (a_event_id, b_event_id, kind, reason, created_at)"
            " VALUES (?,?,?,?,?)",
            (str(a_event_id), str(b_event_id), str(kind), reason, now))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def remove_event_link(self, a_event_id, b_event_id, kind, *,
                          commit=True):
        """删除一条可逆关联（"可逆"的落地入口）。不存在返回 False，
        不假装删过；事件行永远不动。"""
        cur = self.conn.execute(
            "DELETE FROM event_links WHERE a_event_id=? AND b_event_id=?"
            " AND kind=?",
            (str(a_event_id), str(b_event_id), str(kind)))
        if commit:
            self.conn.commit()
        return cur.rowcount > 0

    def list_event_links(self, event_id):
        """双向列出某事件参与的关联（作为 a 或 b 出现的行），按登记顺序。

        只读；返回原始行（含 link_id/kind/reason/created_at），调用方
        （如 scam.process_segments.describe_split）自行判定方向。"""
        return self.conn.execute(
            "SELECT * FROM event_links WHERE a_event_id=? OR b_event_id=?"
            " ORDER BY link_id", (str(event_id), str(event_id))).fetchall()

    # ---- 证据（阶段 1 最小合同：登记与完整性状态） ----

    def upsert_pattern(self, pattern_key, text, *, model_ref=None,
                       confirmed_at=None, fact_signature=None,
                       camera_id=None, source_event_id=None, commit=True):
        """写入/覆盖一条习惯化模式（只有人工确认过的才应调用）。"""
        if not pattern_key or not text:
            raise ValueError("pattern_key 与 text 不得为空")
        now = time.time()
        stamp = confirmed_at if confirmed_at is not None else now
        self.conn.execute(
            "INSERT INTO pattern_cache"
            " (pattern_key, text, model_ref, confirmed_at, used_at, hits,"
            "  fact_signature, reuse_count, camera_id, source_event_id)"
            " VALUES (?,?,?,?,?,0,?,0,?,?)"
            " ON CONFLICT(pattern_key) DO UPDATE SET"
            "  text=excluded.text, model_ref=excluded.model_ref,"
            "  confirmed_at=excluded.confirmed_at,"
            "  fact_signature=excluded.fact_signature,"
            "  camera_id=excluded.camera_id,"
            "  source_event_id=excluded.source_event_id",
            (pattern_key, text, model_ref, stamp, now, fact_signature,
             camera_id, source_event_id))
        if commit:
            self.conn.commit()

    def get_pattern(self, pattern_key, *, touch=True, commit=True):
        """读取一条模式；touch=True 时更新 used_at 与 hits。"""
        row = self.conn.execute(
            "SELECT pattern_key, text, model_ref, confirmed_at, used_at,"
            " hits, fact_signature, reuse_count, camera_id, source_event_id"
            " FROM pattern_cache WHERE pattern_key=?",
            (pattern_key,)).fetchone()
        if row is None:
            return None
        if touch:
            self.conn.execute(
                "UPDATE pattern_cache SET used_at=?, hits=hits+1"
                " WHERE pattern_key=?", (time.time(), pattern_key))
            if commit:
                self.conn.commit()
            return dict(row, hits=row["hits"] + 1, used_at=time.time())
        return dict(row)

    def list_patterns(self, *, camera_id=None, limit=200):
        """列出经验条目（供界面查看/撤销）；按最近使用排序。"""
        sql = ("SELECT pattern_key, text, model_ref, confirmed_at, used_at,"
               " hits, fact_signature, reuse_count, camera_id, source_event_id"
               " FROM pattern_cache WHERE 1=1")
        params = []
        if camera_id:
            sql += " AND (camera_id=? OR camera_id IS NULL)"
            params.append(camera_id)
        sql += " ORDER BY used_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        return [dict(row) for row in self.conn.execute(sql, tuple(params))]

    def delete_pattern(self, pattern_key):
        """删除一条经验；不存在返回 False（不假装删过）。"""
        cursor = self.conn.execute(
            "DELETE FROM pattern_cache WHERE pattern_key=?",
            (str(pattern_key),))
        self.conn.commit()
        return cursor.rowcount > 0

    def pattern_count(self):
        return int(self.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0])

    def evict_patterns(self, keep):
        """只保留最近使用的 keep 条；返回被淘汰条数。"""
        keep = max(0, int(keep))
        before = self.pattern_count()
        if keep == 0:
            self.conn.execute("DELETE FROM pattern_cache")
        else:
            self.conn.execute(
                "DELETE FROM pattern_cache WHERE pattern_key NOT IN ("
                " SELECT pattern_key FROM pattern_cache"
                " ORDER BY used_at DESC LIMIT ?)", (keep,))
        self.conn.commit()
        return max(0, before - self.pattern_count())

    def record_evidence(self, evidence_id, camera_id, kind, path, sha256,
                        size_bytes, *, t_start=None, t_end=None,
                        source=None, created_at=None, commit=True):
        if kind not in ("frame", "crop", "clip"):
            raise ValueError("未知证据类型: %r" % (kind,))
        if size_bytes < 0:
            raise ValueError("size_bytes 不得为负: %r" % (size_bytes,))
        now = created_at if created_at is not None else time.time()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO evidence"
            " (evidence_id, camera_id, kind, path, sha256, size_bytes,"
            "  t_start, t_end, state, source, created_at)"
            " VALUES (?,?,?,?,?,?,?,?, 'available', ?, ?)",
            (evidence_id, camera_id, kind, path, sha256, size_bytes,
             t_start, t_end, source, now))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def mark_evidence_state(self, evidence_id, state, *, commit=True):
        if state not in ("available", "missing", "corrupt"):
            raise ValueError("未知完整性状态: %r" % (state,))
        cur = self.conn.execute(
            "UPDATE evidence SET state=? WHERE evidence_id=?",
            (state, evidence_id))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def merge_event_payload(self, event_id, updates, *, commit=True):
        """把键值并入事件 payload（不覆盖其它键）；事件不存在返回 False。"""
        row = self.conn.execute(
            "SELECT payload FROM events WHERE event_id=?",
            (event_id,)).fetchone()
        if row is None:
            return False
        try:
            current = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            current = {}
        if not isinstance(current, dict):
            current = {"_previous_payload": current}
        current.update(updates or {})
        self.conn.execute("UPDATE events SET payload=? WHERE event_id=?",
                          (json.dumps(current, ensure_ascii=False), event_id))
        if commit:
            self.conn.commit()
        return True

    def link_evidence(self, event_id, evidence_id, role, *, created_at=None,
                      commit=True):
        """登记事件↔证据关联（同一证据可被多个事件引用）。重复返回 False。"""
        if role not in EVIDENCE_ROLES:
            raise ValueError("未知证据角色: %r" % (role,))
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO event_evidence"
            " (event_id, evidence_id, role, created_at) VALUES (?,?,?,?)",
            (event_id, evidence_id, role,
             created_at if created_at is not None else time.time()))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def evidence_of(self, event_id, role=None):
        """事件关联的证据行（含旁挂元信息），按登记时间排序。"""
        sql = ("SELECT v.evidence_id, v.camera_id, v.kind, v.path, v.sha256,"
               " v.size_bytes, v.t_start, v.t_end, v.state, v.source,"
               " v.created_at, l.role, m.meta"
               " FROM event_evidence l"
               " JOIN evidence v ON v.evidence_id=l.evidence_id"
               " LEFT JOIN evidence_meta m ON m.evidence_id=v.evidence_id"
               " WHERE l.event_id=?")
        params = [event_id]
        if role is not None:
            sql += " AND l.role=?"
            params.append(role)
        sql += " ORDER BY l.created_at, v.evidence_id"
        return self.conn.execute(sql, params).fetchall()

    def frame_evidence_for_event(self, event_id, *, available_only=True):
        """事件的帧证据（最新一张）。先查 event_evidence；v11 之前、未能
        补链的旧证据再按旧文件名（内嵌事件号）兜底。没有返回 None。"""
        state_clause = " AND v.state='available'" if available_only else ""
        row = self.conn.execute(
            "SELECT v.evidence_id, v.camera_id, v.path, v.sha256, v.state"
            " FROM event_evidence l JOIN evidence v"
            " ON v.evidence_id=l.evidence_id"
            " WHERE l.event_id=? AND v.kind='frame'" + state_clause +
            " ORDER BY l.created_at DESC, v.created_at DESC LIMIT 1",
            (event_id,)).fetchone()
        if row is not None:
            return row
        return self.conn.execute(
            "SELECT v.evidence_id, v.camera_id, v.path, v.sha256, v.state"
            " FROM evidence v WHERE v.kind='frame' AND v.path LIKE ?"
            + state_clause + " ORDER BY v.created_at DESC LIMIT 1",
            ("%/" + str(event_id) + "%",)).fetchone()

    def set_evidence_meta(self, evidence_id, meta, *, commit=True):
        self.conn.execute(
            "INSERT OR REPLACE INTO evidence_meta (evidence_id, meta,"
            " created_at) VALUES (?,?,?)",
            (evidence_id, json.dumps(meta, ensure_ascii=False, default=str),
             time.time()))
        if commit:
            self.conn.commit()

    # ---- 分段录像引用（v11） ----

    def add_recording_ref(self, ref_id, event_id, camera_id, segment_path,
                          segment_start, offset_start_s, offset_end_s,
                          t_start, t_end, *, align="segment_name",
                          created_at=None, commit=True):
        """登记事件在某个分段录像里的位置；同 (事件, 分段) 重复返回 False。"""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO recording_refs"
            " (ref_id, event_id, camera_id, segment_path, segment_start,"
            "  offset_start_s, offset_end_s, t_start, t_end, align, state,"
            "  created_at) VALUES (?,?,?,?,?,?,?,?,?,?, 'available', ?)",
            (ref_id, event_id, camera_id, segment_path, float(segment_start),
             float(offset_start_s), float(offset_end_s), float(t_start),
             float(t_end), align,
             created_at if created_at is not None else time.time()))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def recording_refs_of(self, event_id):
        return self.conn.execute(
            "SELECT * FROM recording_refs WHERE event_id=?"
            " ORDER BY segment_start, ref_id", (event_id,)).fetchall()

    def get_recording_ref(self, ref_id):
        return self.conn.execute(
            "SELECT * FROM recording_refs WHERE ref_id=?",
            (ref_id,)).fetchone()

    def events_referencing_segments(self, segment_paths):
        """引用了这些分段的未置顶事件号（路径按本机规范化比较；pinned 事件免清理）。"""
        wanted = {os.path.normcase(os.path.abspath(str(p)))
                  for p in segment_paths or ()}
        if not wanted:
            return []
        found = []
        for row in self.conn.execute(
                "SELECT DISTINCT r.event_id, r.segment_path"
                " FROM recording_refs r"
                " JOIN events e ON e.event_id = r.event_id"
                " WHERE COALESCE(e.pinned, 0) = 0"):
            key = os.path.normcase(os.path.abspath(row["segment_path"]))
            if key in wanted and row["event_id"] not in found:
                found.append(row["event_id"])
        return found

    def set_event_pinned(self, event_id, pinned=True, *, commit=True):
        """设置或取消事件的置顶/免清理标记（pinned IN (0, 1)）。"""
        flag = 1 if bool(pinned) else 0
        cur = self.conn.execute(
            "UPDATE events SET pinned=?, updated_at=? WHERE event_id=?",
            (flag, time.time(), str(event_id)))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def detach_recording_segments(self, paths, *, reason='space_cleaned'):
        """Capacity cleanup preserves event facts and marks lost video explicitly."""
        wanted = {os.path.normcase(os.path.abspath(str(p))) for p in paths}
        rows = list(self.conn.execute('SELECT ref_id, event_id, segment_path FROM recording_refs'))
        removed = 0
        with self.transaction():
            for row in rows:
                if os.path.normcase(os.path.abspath(row['segment_path'])) in wanted:
                    self.merge_event_payload(row['event_id'], {
                        'recording_state': reason,
                        'recording_reason': ('录像已按保留期清理' if reason == 'retention_expired'
                                             else '录像已被空间清理')}, commit=False)
                    self.conn.execute('DELETE FROM recording_refs WHERE ref_id=?', (row['ref_id'],))
                    removed += 1
        return removed

    # ---- 运行登记（v11） ----

    def begin_run(self, run_id, camera_id, *, mode, time_kind,
                  media_anchor=None, start_trusted=False, start_source=None,
                  source_ref=None, started_at=None, payload=None,
                  commit=True):
        """登记一次运行；同一运行再次开始（如中断后重跑同一文件）时
        保留原时间基准，只把状态改回 running。返回运行行。"""
        if time_kind not in TIME_KINDS:
            raise ValueError("未知时间类型: %r" % (time_kind,))
        now = started_at if started_at is not None else time.time()
        self.conn.execute(
            "INSERT INTO runs (run_id, camera_id, mode, source_ref, time_kind,"
            " media_anchor, start_trusted, start_source, state, started_at,"
            " payload) VALUES (?,?,?,?,?,?,?,?, 'running', ?, ?)"
            " ON CONFLICT(run_id) DO UPDATE SET state='running', ended_at=NULL",
            (run_id, camera_id, mode, source_ref, time_kind, media_anchor,
             1 if start_trusted else 0, start_source, now,
             json.dumps(payload, ensure_ascii=False)
             if payload is not None else None))
        if commit:
            self.conn.commit()
        return self.get_run(run_id)

    def get_run(self, run_id):
        return self.conn.execute("SELECT * FROM runs WHERE run_id=?",
                                 (run_id,)).fetchone()

    def list_runs_by_camera(self, camera_id):
        """按相机列出全部运行行（started_at 升序），供运行并排与回看状态。"""
        cur = self.conn.execute(
            "SELECT * FROM runs WHERE camera_id=? ORDER BY started_at, run_id",
            (camera_id,))
        return [dict(row) for row in cur.fetchall()]

    def update_run_progress(self, run_id, *, watermark_offset_s=None,
                            frames=None, commit=True):
        """推进分析流水位（只增不减）与已处理帧数。"""
        self.conn.execute(
            "UPDATE runs SET watermark_offset_s=CASE"
            " WHEN ? IS NULL THEN watermark_offset_s"
            " WHEN watermark_offset_s IS NULL OR ? > watermark_offset_s"
            " THEN ? ELSE watermark_offset_s END,"
            " frames=COALESCE(?, frames) WHERE run_id=?",
            (watermark_offset_s, watermark_offset_s, watermark_offset_s,
             frames, run_id))
        if commit:
            self.conn.commit()

    def finish_run(self, run_id, state, *, ended_at=None, commit=True):
        if state not in ("completed", "interrupted"):
            raise ValueError("未知运行结束状态: %r" % (state,))
        cur = self.conn.execute(
            "UPDATE runs SET state=?, ended_at=? WHERE run_id=?",
            (state, ended_at if ended_at is not None else time.time(),
             run_id))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def interrupt_stale_runs(self, camera_ids, *, commit=True):
        """启动时把这些相机仍标 running 的旧运行改为 interrupted。"""
        count = 0
        for camera_id in camera_ids or ():
            cur = self.conn.execute(
                "UPDATE runs SET state='interrupted', ended_at=COALESCE("
                "ended_at, ?) WHERE camera_id=? AND state='running'",
                (time.time(), camera_id))
            count += cur.rowcount
        if commit:
            self.conn.commit()
        return count

    # ---- 保留期级联删除（v11：事件与录像同一保留期） ----

    def delete_events(self, event_ids, *, commit=True):
        """删除事件及其全部从属记录；返回不再被任何事件引用的证据路径。

        录像过期删除时，引用它的事件随之删除（用户确认的统一保留口径）。
        pinned=1 的事件永远免于清理。只删本库记录；证据文件是否删除由调用方
        按返回值决定（同一份内容哈希文件可能还被别处引用，调用方需再核对）。
        """
        ids = [str(e) for e in dict.fromkeys(event_ids or ())]
        if not ids:
            return {"events": 0, "orphan_evidence": []}
        orphan_paths = []
        deleted = 0
        for start in range(0, len(ids), 200):
            raw_chunk = ids[start:start + 200]
            raw_marks = ",".join("?" * len(raw_chunk))
            chunk = [
                row[0] for row in self.conn.execute(
                    "SELECT event_id FROM events WHERE event_id IN (%s)"
                    " AND COALESCE(pinned, 0) = 0" % raw_marks,
                    raw_chunk,
                )
            ]
            if not chunk:
                continue
            marks = ",".join("?" * len(chunk))
            evidence_ids = [row[0] for row in self.conn.execute(
                "SELECT DISTINCT evidence_id FROM event_evidence"
                " WHERE event_id IN (%s)" % marks, chunk)]
            observation_ids = [row[0] for row in self.conn.execute(
                "SELECT DISTINCT observation_id FROM event_observations"
                " WHERE event_id IN (%s)" % marks, chunk)]
            # 第 29 轮：投递账本引用 notifications，必须先删账本再删通知，
            # 否则外键约束会让整批删除失败。
            self.conn.execute(
                "DELETE FROM notification_deliveries WHERE notification_id IN"
                " (SELECT notification_id FROM notifications"
                "  WHERE event_id IN (%s))" % marks, chunk)
            # 可逆关联随事件删除（双向都要清，且必须先于 events 行——
            # event_links 的外键指向 events，留着会阻断保留期删除）。
            self.conn.execute(
                "DELETE FROM event_links WHERE a_event_id IN (%s)"
                " OR b_event_id IN (%s)" % (marks, marks), chunk + chunk)
            for table in ("event_evidence", "recording_refs",
                          "event_observations", "description_versions",
                          "notifications", "understanding_attempts",
                          "rule_decisions", "situation_signatures",
                          "event_feedback"):
                self.conn.execute("DELETE FROM %s WHERE event_id IN (%s)"
                                  % (table, marks), chunk)
            cur = self.conn.execute(
                "DELETE FROM events WHERE event_id IN (%s)" % marks, chunk)
            deleted += cur.rowcount
            # 观察只属于被删事件时一并删除；仍挂在其它事件上的保留。
            for obs_start in range(0, len(observation_ids), 400):
                obs_chunk = observation_ids[obs_start:obs_start + 400]
                obs_marks = ",".join("?" * len(obs_chunk))
                self.conn.execute(
                    "DELETE FROM observations WHERE observation_id IN (%s)"
                    " AND observation_id NOT IN (SELECT observation_id FROM"
                    " event_observations)" % obs_marks, obs_chunk)
            for evidence_id in evidence_ids:
                still = self.conn.execute(
                    "SELECT 1 FROM event_evidence WHERE evidence_id=? LIMIT 1",
                    (evidence_id,)).fetchone()
                if still is not None:
                    continue
                row = self.conn.execute(
                    "SELECT path FROM evidence WHERE evidence_id=?",
                    (evidence_id,)).fetchone()
                self.conn.execute("DELETE FROM evidence_meta"
                                  " WHERE evidence_id=?", (evidence_id,))
                self.conn.execute("DELETE FROM evidence WHERE evidence_id=?",
                                  (evidence_id,))
                if row is not None and row["path"]:
                    orphan_paths.append(row["path"])
        if commit:
            self.conn.commit()
        return {"events": deleted, "orphan_evidence": orphan_paths}

    def closed_events_before(self, cutoff, camera_ids=None):
        """已闭合、未置顶且结束早于 cutoff 的事件号（保留期按天数清理用）。"""
        rows = self.conn.execute(
            "SELECT event_id, camera_id FROM events WHERE state='closed'"
            " AND COALESCE(pinned, 0) = 0"
            " AND COALESCE(t_end, t_last) < ?", (float(cutoff),)).fetchall()
        if camera_ids is not None:
            wanted = set(camera_ids)
            rows = [row for row in rows if row["camera_id"] in wanted]
        return [row["event_id"] for row in rows]

    def prune_unattached_observations(self, before, *, commit=True):
        """删除早于 before、且不属于任何事件的观察（无开放事件时落库的
        对象观察等）。它们不支撑任何事件，保留期过后没有继续保存的理由。"""
        cur = self.conn.execute(
            "DELETE FROM observations WHERE observed_at < ?"
            " AND time_kind IN ('host_receive', 'source_capture')"
            " AND observation_id NOT IN"
            " (SELECT observation_id FROM event_observations)",
            (float(before),))
        if commit:
            self.conn.commit()
        return cur.rowcount

    def evidence_path_referenced(self, path):
        return self.conn.execute(
            "SELECT 1 FROM evidence WHERE path=? LIMIT 1",
            (path,)).fetchone() is not None

    # ---- 描述版本 / 通知 / 规则裁决（阶段 1 历史导入 + 阶段 2 唯一写入面） ----

    def add_description(self, description_id, event_id, version, source, text,
                        uncertainty, *, evidence_refs=(), model_ref=None,
                        fingerprint=None, t_created=None, payload=None,
                        commit=True):
        """追加不可变描述版本。同 (event, version) 重复返回 False。"""
        if source not in ("initial_observation", "pattern", "vlm", "human"):
            raise ValueError("未知描述来源: %r" % (source,))
        if uncertainty not in ("confirmed", "low", "high"):
            raise ValueError("未知不确定性: %r" % (uncertainty,))
        if not isinstance(version, int) or version < 1:
            raise ValueError("描述版本必须为 >=1 整数: %r" % (version,))
        now = t_created if t_created is not None else time.time()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO description_versions"
            " (description_id, event_id, version, source, text, uncertainty,"
            "  evidence_refs, model_ref, fingerprint, t_created, payload)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (description_id, event_id, version, source, text, uncertainty,
             json.dumps(list(evidence_refs), ensure_ascii=False), model_ref,
             fingerprint, now,
             json.dumps(payload, ensure_ascii=False) if payload is not None
             else None))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def add_notification(self, notification_id, event_id, kind, text, *,
                         dedupe_key="", channel="workbench", t_event=None,
                         created_at=None, state="generated", payload=None,
                         commit=True):
        """追加事实提醒/升级/语义更新通知。同唯一键重复返回 False。"""
        if kind not in ("initial_fact", "escalation", "semantic_update"):
            raise ValueError("未知通知类型: %r" % (kind,))
        if state not in ("generated", "available", "acknowledged"):
            raise ValueError("未知通知状态: %r" % (state,))
        now = created_at if created_at is not None else time.time()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO notifications"
            " (notification_id, event_id, kind, dedupe_key, channel, t_event,"
            "  created_at, state, text, payload)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (notification_id, event_id, kind, dedupe_key, channel, t_event,
             now, state, text,
             json.dumps(payload, ensure_ascii=False) if payload is not None
             else None))
        if cur.rowcount == 1:
            # 第 29 轮：新通知同时建立渠道投递账本。
            # 不依赖迁移路径，新库/旧库/重建库都走这里，避免"库是新的、
            # 账本是空的，外推一律跳过"这种静默不投递。
            # quiet 通知只进工作台：两个渠道直接记 sent（零次发送）。
            quiet = bool(isinstance(payload, dict) and payload.get("quiet"))
            seed = "sent" if quiet else "pending"
            for outlet in self.NOTIFY_OUTLETS:
                self.conn.execute(
                    "INSERT OR IGNORE INTO notification_deliveries"
                    " (notification_id, outlet, state, attempts, updated_at)"
                    " VALUES (?,?,?,?,?)",
                    (notification_id, outlet, seed,
                     1 if quiet else 0, now))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def add_rule_decision(self, decision_id, camera_id, rule_ref, severity,
                          state, t_start, t_last, *, event_id=None,
                          zone_id=None, t_end=None, end_reason=None,
                          evidence_state="metadata_only", payload=None,
                          commit=True):
        """写入管理员规则裁决；不创建、不改写观察与事件边界。"""
        if severity not in ("low", "medium", "high"):
            raise ValueError("未知严重度: %r" % (severity,))
        if state not in ("open", "closed"):
            raise ValueError("未知裁决状态: %r" % (state,))
        if evidence_state not in ("metadata_only", "image_only", "full"):
            raise ValueError("未知证据状态: %r" % (evidence_state,))
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO rule_decisions"
            " (decision_id, event_id, camera_id, rule_ref, zone_id, severity,"
            "  state, t_start, t_last, t_end, end_reason, evidence_state,"
            "  payload) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (decision_id, event_id, camera_id, rule_ref, zone_id, severity,
             state, t_start, t_last, t_end, end_reason, evidence_state,
             json.dumps(payload, ensure_ascii=False) if payload is not None
             else None))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def description_versions(self, event_id):
        return self.conn.execute(
            "SELECT * FROM description_versions WHERE event_id=?"
            " ORDER BY version", (event_id,)).fetchall()

    def acknowledge_notification(self, notification_id, *, now=None):
        """客户端显示回执：generated/available → acknowledged（不改事件）。"""
        now = now if now is not None else time.time()
        cur = self.conn.execute(
            "UPDATE notifications SET state='acknowledged',"
            " acknowledged_at=COALESCE(acknowledged_at, ?)"
            " WHERE notification_id=? AND state IN ('generated','available')",
            (now, notification_id))
        if cur.rowcount == 1:
            # 第 29 轮：用户已经处理过的通知不该再外推。
            # 把还没送出的渠道直接记为 sent（= 不再送），
            # 否则确认后仍会被外推扫描捞出来发一遍。
            self.conn.execute(
                "UPDATE notification_deliveries SET state='sent',"
                " updated_at=? WHERE notification_id=? AND state != 'sent'",
                (now, notification_id))
        self.conn.commit()
        return cur.rowcount == 1

    def confirm_notification(self, notification_id, *, now=None):
        """人工确认：只写 user_confirmed_at，不改事件与描述。"""
        now = now if now is not None else time.time()
        cur = self.conn.execute(
            "UPDATE notifications SET user_confirmed_at=COALESCE("
            "user_confirmed_at, ?) WHERE notification_id=?",
            (now, notification_id))
        self.conn.commit()
        return cur.rowcount == 1

    def record_understanding_attempt(self, attempt_id, event_id, outcome,
                                     *, detail=None, model_ref=None,
                                     t_attempt=None, commit=True):
        """记录一次理解尝试的结局，让“没有描述”成为可解释状态。"""
        if outcome not in ("ok", "failed", "throttled", "dropped",
                           "provider_unavailable"):
            raise ValueError("未知理解结局: %r" % (outcome,))
        now = t_attempt if t_attempt is not None else time.time()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO understanding_attempts"
            " (attempt_id, event_id, outcome, detail, model_ref, t_attempt)"
            " VALUES (?,?,?,?,?,?)",
            (attempt_id, event_id, outcome, detail, model_ref, now))
        if commit:
            self.conn.commit()
        return cur.rowcount == 1

    def understanding_attempts_of(self, event_id):
        return self.conn.execute(
            "SELECT attempt_id, event_id, outcome, detail, model_ref,"
            " t_attempt FROM understanding_attempts WHERE event_id=?"
            " ORDER BY t_attempt, attempt_id", (event_id,)).fetchall()

    def understanding_state(self, event_id):
        """汇总事件的理解状态：有描述→described，否则按最近尝试给原因。"""
        described = self.conn.execute(
            "SELECT COUNT(*) FROM description_versions WHERE event_id=?",
            (event_id,)).fetchone()[0]
        if described:
            return {"state": "described", "descriptions": described,
                    "reason": None, "cloud_error": None}
        row = self.conn.execute(
            "SELECT outcome, detail FROM understanding_attempts"
            " WHERE event_id=? ORDER BY t_attempt DESC, attempt_id DESC"
            " LIMIT 1", (event_id,)).fetchone()
        if row is None:
            return {"state": "not_requested", "descriptions": 0,
                    "reason": None, "cloud_error": None}
        # 云端失败细分：界面只认原因码，不再猜 "cloud_http_error:401"。
        from .cloud_errors import classify as _classify_cloud_error
        return {"state": "not_described", "descriptions": 0,
                "reason": row["outcome"], "detail": row["detail"],
                "cloud_error": _classify_cloud_error(row["detail"])}

    def notifications_of(self, event_id):
        return self.conn.execute(
            "SELECT * FROM notifications WHERE event_id=?"
            " ORDER BY created_at, notification_id", (event_id,)).fetchall()

    def rule_decisions_of(self, event_id):
        return self.conn.execute(
            "SELECT * FROM rule_decisions WHERE event_id=?"
            " ORDER BY t_start, decision_id", (event_id,)).fetchall()
