"""convergence_notify.py —— 新事件库的通知出口（MQTT/webhook）。

与旧 NotificationHub 的关系：**各自读各自的库**，不共享游标、不双写。
本出口只发布新事件库的已确认事实（事件开始/规则升级/关闭），不含路径、
凭据或自由文本。

纪律：出口失败只计数降级，绝不阻断事件落库；未配置 notify 段则不启动。
"""

from __future__ import annotations

import json
import threading
import time

from .event_store import EventStore
from .notify import MqttOutlet, WebhookOutlet


#: L4 通知 payload 里允许外推的字段（受控白名单，绝不整包透传）。
#: publish_gated 在第 26 轮加入：门控状态必须能被下游读到，
#: 否则外部出口无法区分“正式结论”与“尚未通过裁决的候选内容”。
_L4_FIELDS = ("layer", "summary", "fusion_status", "fusion_version_id",
              "evidence_refs", "recording_refs", "layers", "evaluation_only",
              "publish_gated")


#: L4 完整理解内容的统一字段集：SSE 与 MQTT/webhook **共用**，
#: 避免三通道继续漂移（此前 SSE 缺 layers/fusion_status/fusion_version_id）。
#: publish_gated 是第 26 轮补的：门控状态此前只写在通知 payload 里，
#: SSE 与界面都拿不到，用户看到的是“已经发布”的样子。
L4_CONTENT_FIELDS = ("layer", "summary", "fusion_status",
                     "fusion_version_id", "evidence_refs",
                     "recording_refs", "layers", "evaluation_only",
                     "publish_gated")


def build_l4_content(*, summary=None, fusion_status=None,
                     fusion_version_id=None, evidence_refs=None,
                     recording_refs=None, layers=None,
                     evaluation_only=False, text=None,
                     publish_gated=False):
    """构造 L4 完整理解内容（统一序列化，三通道共用）。

    只放结构化内容与媒体**引用**，绝不内联图片或文件。
    text 与 summary 同时给出：text 是最终描述正文，summary 是摘要；
    两者都保留，调用方各取所需。

    publish_gated：该条内容是否因缺少收益证据而**尚未正式发布**。
    默认 False（未声明的按已发布处理，避免旧调用方被误判为受限）。
    """
    content = {
        "layer": "l4",
        "summary": summary,
        "fusion_status": fusion_status,
        "fusion_version_id": fusion_version_id,
        "evidence_refs": list(evidence_refs or ()),
        "recording_refs": list(recording_refs or ()),
        "layers": dict(layers or {}),
        "evaluation_only": bool(evaluation_only),
        "publish_gated": bool(publish_gated),
    }
    if text is not None:
        content["text"] = text
    return content

def _l4_detail(notification_id, raw_payload):
    """L4 通知 → 推送里追加的分层内容；非 L4 通知返回 {}（不改变旧载荷）。

    只取白名单字段：通知 payload 里可能混入内部诊断，整包透传等于把内部
    结构暴露给外部出口。解析失败也不推断，按"不是 L4 通知"处理。
    """
    if not raw_payload:
        return {}
    try:
        parsed = json.loads(raw_payload)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict) or parsed.get("layer") != "l4":
        return {}
    return {key: parsed[key] for key in _L4_FIELDS if key in parsed}


class ConvergenceNotifier:
    """增量扫描新事件库 notifications 表并投递到已配置出口。"""

    MAX_PER_ROUND = 50

    def __init__(self, event_db, notify_cfg, *, stop_event=None,
                 interval_s=2.0):
        self.event_db = event_db
        self.stop_event = stop_event or threading.Event()
        self.interval_s = max(0.5, float(interval_s))
        self.push_policy = notify_cfg.get("push") or "auto"
        self.desktop_enabled = bool(notify_cfg.get("desktop") is True)
        self._desktop_since = time.time()
        self.mqtt = (MqttOutlet(notify_cfg["mqtt"])
                     if notify_cfg.get("mqtt") else None)
        self.webhook = (WebhookOutlet(notify_cfg["webhook"])
                        if notify_cfg.get("webhook") else None)
        self._thread = None
        self.counters = {"seen": 0, "mqtt_ok": 0, "mqtt_failed": 0,
                         "webhook_ok": 0, "webhook_failed": 0,
                         "desktop_ok": 0, "desktop_failed": 0, "dropped": 0}
        self.last_error = None

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return False
        self._thread = threading.Thread(target=self._run,
                                        name="convergence-notify", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout=5.0):
        self.stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        for outlet in (self.mqtt, self.webhook):
            if outlet is not None:
                outlet.stop()
        return self._thread is None or not self._thread.is_alive()

    def _run(self):
        while not self.stop_event.wait(self.interval_s):
            try:
                self.round()
            except Exception as exc:  # noqa: BLE001
                self.last_error = type(exc).__name__

    # -- 渠道投递账本（第 29 轮） -------------------------------------

    def _delivery_state(self, store, notification_id, outlet):
        """读某条通知在某出口的投递状态；无记录按 pending。"""
        try:
            row = store.conn.execute(
                "SELECT state FROM notification_deliveries"
                " WHERE notification_id=? AND outlet=?",
                (notification_id, outlet)).fetchone()
        except Exception:  # noqa: BLE001
            return "pending"
        return str(row["state"]) if row else "pending"

    def _record_delivery(self, store, notification_id, outlet, state,
                         error=None):
        """记一次投递结果（按 通知×渠道 upsert）。失败不抛，只计数。"""
        try:
            store.conn.execute(
                "INSERT INTO notification_deliveries"
                " (notification_id, outlet, state, attempts, last_error,"
                "  updated_at) VALUES (?,?,?,1,?,?)"
                " ON CONFLICT(notification_id, outlet) DO UPDATE SET"
                "  state=excluded.state,"
                "  attempts=notification_deliveries.attempts + 1,"
                "  last_error=excluded.last_error,"
                "  updated_at=excluded.updated_at",
                (notification_id, outlet, state,
                 (str(error)[:120] if error else None), time.time()))
            store.conn.commit()
        except Exception as exc:  # noqa: BLE001
            self.last_error = "ledger:" + type(exc).__name__

    def round(self):
        store = EventStore(self.event_db)
        try:
            # 第 30 轮：只按已启用渠道选待投任务。
            # 此前按「任意渠道未送达」选，未启用的渠道会留下永久 pending，
            # 让前 MAX_PER_ROUND 条反复占满窗口，第 51 条之后再也轮不到。
            active = tuple(name for name, outlet in (
                ("mqtt", self.mqtt), ("webhook", self.webhook))
                if outlet is not None)
            if not active:
                return          # 没有启用任何出口：无事可做
            marks = ",".join("?" * len(active))
            rows = store.conn.execute(
                "SELECT n.notification_id, n.event_id, n.kind, n.text,"
                " n.created_at, n.payload, e.camera_id, e.t_start, e.state,"
                " e.end_reason FROM notifications n"
                " JOIN events e ON e.event_id=n.event_id"
                # 只取尚未送达的：已送达(available)再发就是每轮重复推送，
                # 出口(MQTT/webhook)本身不去重。安静通知(quiet)只进工作台，
                # 不打扰人——这是“误报学习”生效的地方。
                # 第 29 轮：不再看 n.state（那是工作台可读状态）。
                # 只要任一声明渠道的账本还不是 sent，就有活要干；
                # 工作台先读过、或进程重启，都不会吞掉外发。
                " WHERE COALESCE(CASE WHEN json_valid(n.payload)"
                " THEN json_extract(n.payload, '$.quiet') END, 0) = 0"
                " AND EXISTS (SELECT 1 FROM notification_deliveries d"
                "             WHERE d.notification_id = n.notification_id"
                "             AND d.outlet IN (%s)"
                "             AND d.state != 'sent')"
                # 第 30 轮：优先扫从未尝试过(attempts=0)的任务，再轮到重试。
                # 否则某渠道持续失败时，最早的 50 条每轮都占满窗口，
                # 第 51 条永远不会被尝试。
                " ORDER BY (SELECT MIN(d2.attempts)"
                "           FROM notification_deliveries d2"
                "           WHERE d2.notification_id = n.notification_id"
                "             AND d2.outlet IN (%s)),"
                "          n.created_at LIMIT ?"
                % (marks, marks),
                # marks 在 WHERE 与 ORDER BY 各出现一次，active 要绑定两遍。
                active + active + (self.MAX_PER_ROUND,)).fetchall()
            for row in rows:
                payload = {
                    "schema": "scam.convergence-notify/v1",
                    "notification_id": row["notification_id"],
                    "event_id": row["event_id"],
                    "camera": row["camera_id"],
                    "kind": row["kind"],
                    "text": row["text"],
                    "t_start": row["t_start"],
                    "event_state": row["state"],
                    "end_reason": row["end_reason"],
                }
                # L4 的整理结果不只带一句正文：分层记录、融合状态、证据与
                # 录像引用一并推出去，收到的人不必再回查库才知道"依据是什么"。
                # 只推引用（id/区间），绝不内联图片或文件。
                detail = _l4_detail(row["notification_id"], row["payload"]
                                    if "payload" in row.keys() else None)
                if detail:
                    payload.update(detail)
                self.counters["seen"] += 1
                nid = row["notification_id"]
                # 第 29 轮：逐渠道判定与记账，成功渠道跳过、失败渠道可重试。
                # 这样某个渠道挂了不会连累另一个，也不会在重启后重发已成功的。
                failures = []
                for outlet_name, outlet, body in (
                    ("mqtt", self.mqtt,
                     {**payload, "camera": row["camera_id"]}),
                    ("webhook", self.webhook, payload),
                ):
                    if outlet is None:
                        continue
                    if self._delivery_state(store, nid, outlet_name) == "sent":
                        self.counters["skipped_sent"] = (
                            self.counters.get("skipped_sent", 0) + 1)
                        continue
                    try:
                        delivered = bool(outlet.publish(body))
                    except Exception as exc:  # noqa: BLE001
                        delivered = False
                        self.last_error = type(exc).__name__
                    if delivered:
                        self._record_delivery(store, nid, outlet_name, "sent")
                        self.counters[outlet_name + "_ok"] += 1
                    else:
                        self._record_delivery(store, nid, outlet_name, "failed")
                        self.counters[outlet_name + "_failed"] += 1
                        failures.append(outlet_name)
                # 工作台可读状态与投递状态解耦：外推成功不再改写 n.state。
                # 未送达时只记失败，下一轮按账本重试失败渠道。
                if failures:
                    self.counters["dropped"] += 1
                    self.last_error = "delivery_failed:" + ",".join(failures)
        finally:
            self._round_desktop(store)
            store.close()

    def _round_desktop(self, store):
        """原生 Win11 桌面通知轮询（按 notification_deliveries 去重，不重复弹窗）。"""
        if not getattr(self, "desktop_enabled", False):
            return
        try:
            from . import win11_toast
            if not win11_toast.is_supported():
                return
            since = float(getattr(self, "_desktop_since", 0.0) or 0.0) - 5.0
            rows = store.conn.execute(
                "SELECT n.notification_id, n.event_id, n.kind, n.text,"
                " n.created_at, e.camera_id FROM notifications n"
                " JOIN events e ON e.event_id=n.event_id"
                " WHERE n.created_at >= ?"
                " AND COALESCE(CASE WHEN json_valid(n.payload)"
                "  THEN json_extract(n.payload, '$.quiet') END, 0) = 0"
                " AND NOT EXISTS (SELECT 1 FROM notification_deliveries d"
                "  WHERE d.notification_id = n.notification_id"
                "  AND d.outlet = 'desktop' AND d.state = 'sent')"
                " ORDER BY n.created_at LIMIT ?",
                (since, self.MAX_PER_ROUND)).fetchall()
            for row in rows:
                nid = row["notification_id"]
                cam = row["camera_id"] or "摄像头"
                body = (row["text"] or "画面发生新变化").strip()
                res = win11_toast.send_toast(f"语义摄像头 · {cam}", body)
                if res.get("ok"):
                    self._record_delivery(store, nid, "desktop", "sent")
                    self.counters["desktop_ok"] = (
                        self.counters.get("desktop_ok", 0) + 1)
                else:
                    self._record_delivery(
                        store, nid, "desktop", "failed", res.get("reason"))
                    self.counters["desktop_failed"] = (
                        self.counters.get("desktop_failed", 0) + 1)
        except Exception as exc:  # noqa: BLE001
            self.last_error = "desktop:" + type(exc).__name__

    def status(self):
        return {
            "configured": (self.mqtt is not None or self.webhook is not None
                           or bool(getattr(self, "desktop_enabled", False))),
            "desktop": bool(getattr(self, "desktop_enabled", False)),
            "mqtt": self.mqtt.status() if self.mqtt is not None else None,
            "webhook": (self.webhook.status()
                        if self.webhook is not None else None),
            "counters": dict(self.counters),
            "last_error": self.last_error,
        }
