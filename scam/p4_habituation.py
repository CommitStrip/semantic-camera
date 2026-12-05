"""p4_habituation.py —— 有界习惯化模式缓存（设计 P4）。

用途：同一相机反复出现**同一常规场景**时，复用已确认描述，省一次模型调用。

铁律（防把旧结论套到新场景）：
- 身份键必须包含：相机、场景基线哈希、运动网格签名、对象类别集、模型版本；
- 任一字段变化即**不命中**，绝不做“差不多就复用”；
- 只复用**人工确认过**的模式（未确认不缓存）；
- 缓存有界，超出按最久未用淘汰；
- 命中只作为**候选描述**，仍标注来源为缓存，不冒充本次模型输出。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time

#: 缓存容量上限（有界，防无限增长）。
MAX_ENTRIES = 256
#: 条目默认存活 7 天：确认过的描述不是永久真理，场景会变。
DEFAULT_TTL_S = 7 * 24 * 3600

#: 第 72 轮：重启后回查到的模型全文从哪来。
#: pattern_cache 没有全文列（本轮不升 schema），落盘条目只带 source_event_id；
#: 全文由该事件的描述 payload（第 71 轮起有界写入 model_full_text）回查得到。
#: 判定侧据此记 gap_guard_basis=model_full_text；本常量说明这份全文不是
#: 确认入缓存时内存里那份，而是从描述 payload 还原的——读库的人要能分开。
FULL_TEXT_SOURCE_DESCRIPTION = "description_payload"


def _digest(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:32]


def _payload_dict(row):
    """把一行描述版本的 payload 解析成 dict；取不到/不是对象时返回 {}。

    为什么单独抽出来：payload 在库里是 JSON 文本，回查侧只认“能解析成对象”
    的那一种；解析失败必须当成“没有全文来源”，不能把半截字符串当全文。
    """
    try:
        raw = row["payload"]
    except (KeyError, IndexError, TypeError):
        return {}
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _row_text(row):
    """取一行的 text 列（字符串）；取不到返回 None。"""
    try:
        value = row["text"]
    except (KeyError, IndexError, TypeError):
        return None
    return value if isinstance(value, str) else None


def scene_baseline_hash(frame_bgr, *, grid=8):
    """场景基线哈希：缩到 grid×grid 灰度后取哈希。

    这是**粗粒度**基线，用于区分“明显不同的场景”，不做像素级比对。
    """
    if frame_bgr is None:
        return None
    try:
        import cv2
        import numpy as np
        array = np.asarray(frame_bgr)
        gray = cv2.cvtColor(array, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (grid, grid), interpolation=cv2.INTER_AREA)
        quantized = (small // 16).astype(np.uint8)      # 量化到 16 级，抗噪声
        return _digest(quantized.tobytes())
    except Exception:  # noqa: BLE001
        return None


def motion_grid_signature(boxes_norm, *, rows=18, cols=22):
    """运动网格签名：把归一化框中心映射到网格并排序取哈希。"""
    cells = []
    for box in boxes_norm or ():
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        try:
            x, y, w, h = (float(v) for v in box)
        except (TypeError, ValueError):
            continue
        cx, cy = x + w / 2.0, y + h / 2.0
        col = min(cols - 1, max(0, int(cx * cols)))
        row = min(rows - 1, max(0, int(cy * rows)))
        cells.append("%d.%d" % (row, col))
    if not cells:
        return "empty"
    return _digest(",".join(sorted(cells)))


def pattern_key(*, camera_id, baseline_hash, grid_signature, classes,
                model_ref):
    """完整模式身份键；任一必需字段缺失返回 None（不猜）。"""
    if not camera_id or not baseline_hash or not grid_signature:
        return None
    if not model_ref:
        return None
    class_text = ",".join(sorted(str(c) for c in (classes or ())))
    return _digest("|".join([str(camera_id), str(baseline_hash),
                             str(grid_signature), class_text,
                             str(model_ref)]))


def layer_pattern_key(base_key, material_fingerprint):
    """Versioned L3 key; legacy approximate keys cannot match by accident."""
    if not base_key or not material_fingerprint:
        return None
    return _digest("l3-material-v1|%s|%s" % (base_key, material_fingerprint))


class HabituationCache:
    """有界、线程安全的模式缓存。"""

    def __init__(self, max_entries=MAX_ENTRIES, event_db=None,
                 ttl_s=DEFAULT_TTL_S):
        if max_entries < 1:
            raise ValueError("max_entries 必须 >= 1")
        self.max_entries = int(max_entries)
        self._entries = {}
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        # 事件库路径：给出即持久化；None 表示仅内存（测试/临时）。
        self.event_db = event_db
        self.persist_errors = 0
        self.expired = 0
        # 第 72 轮：重启后回查全文的计数（取到 / 取不到 / 有来源但副本被截断）。
        # 分开计数是为了读状态时能区分“没有全文来源”与“有来源但不敢当全文用”。
        self.full_text_recovered = 0
        self.full_text_recovery_missed = 0
        self.full_text_recovery_truncated = 0
        # 条目存活时长（秒）：0 或 None 表示永不过期。
        self.ttl_s = ttl_s if ttl_s else None

    def _store(self):
        """按需打开事件库；失败返回 None（持久化降级为内存，不影响主流程）。"""
        if not self.event_db:
            return None
        try:
            from .event_store import EventStore
            return EventStore(str(self.event_db))
        except Exception:  # noqa: BLE001
            self.persist_errors += 1
            return None

    def _recover_model_full_text(self, store, row):
        """回查落盘条目对应的模型全文（第 72 轮）。

        重启链路（本轮实测的就是这一条）：进程重启 → 内存 _entries 为空 →
        get() 回查 pattern_cache → 拿到该条目的 source_event_id → 回查
        description_versions 里同事件同文本那一版的 payload → 取
        model_full_text。取到了，判定侧就按 model_full_text 判；取不到就是
        没有，如实退回 stored_text_only。

        为什么要求“同文本”：同一事件会写多版描述（首版、L4 终版……），各版
        全文互不相干。拿另一版的全文判这一版的复用，是跨版本错配，和跨事件
        错配是同一类错误。所以只认 text 与本条目一致的那一版。

        为什么截断过就放弃：payload 里的副本是有界副本（第 71 轮 2048 字符
        上限）。截断副本不是模型全文——被截掉的部分里可能正有该拦的措辞，
        拿它判会漏拦却记成“全文判过”。宁可退回 stored_text_only。

        返回 {} 或 {model_full_text, model_full_text_chars,
        model_full_text_truncated, model_full_text_source,
        model_full_text_event_id}。任何异常都当成“没有全文来源”，
        绝不让回查失败影响主流程。
        """
        try:
            event_id = (row.get("source_event_id") if hasattr(row, "get")
                        else row["source_event_id"])
        except (KeyError, IndexError, TypeError, AttributeError):
            event_id = None
        if not event_id:
            self.full_text_recovery_missed += 1
            return {}
        try:
            rows = list(store.description_versions(event_id) or ())
        except Exception:  # noqa: BLE001
            self.persist_errors += 1
            self.full_text_recovery_missed += 1
            return {}
        wanted = _row_text(row)
        wanted = wanted.strip() if isinstance(wanted, str) else None
        for version in reversed(rows):
            payload = _payload_dict(version)
            full = payload.get("model_full_text")
            if not isinstance(full, str) or not full.strip():
                continue
            if wanted is not None:
                candidate = _row_text(version)
                if not isinstance(candidate, str) or candidate.strip() != wanted:
                    continue
            if payload.get("model_full_text_truncated"):
                # 有全文来源，但副本被截断：不是同级全文，如实放弃。
                self.full_text_recovery_truncated += 1
                return {}
            body = full.strip()
            chars = payload.get("model_full_text_chars")
            if not isinstance(chars, int) or chars < len(body):
                chars = len(body)
            self.full_text_recovered += 1
            return {"model_full_text": body,
                    "model_full_text_chars": chars,
                    "model_full_text_truncated": False,
                    "model_full_text_source": FULL_TEXT_SOURCE_DESCRIPTION,
                    "model_full_text_event_id": event_id}
        self.full_text_recovery_missed += 1
        return {}

    def put(self, key, text, *, confirmed=False, now=None, extra=None):
        """只有**人工确认过**的描述才允许入缓存。

        extra：附加元数据（如事实指纹）。复用前要靠它核对“是不是同一种情形”，
        没有指纹的条目在理解侧不会被复用。

        第 71 轮：extra 里可以带 model_full_text（源描述的模型全文，写入侧
        已有界）。它随内存条目一起保存，命中时由理解侧取回做同级判定。

        第 72 轮：pattern_cache 仍没有全文列（本轮不升 schema）。落盘条目带
        source_event_id，get() 回查时用它在同事件同文本的描述 payload 里
        还原全文（见 _recover_model_full_text）——重启后仍能拿到同级全文。
        还原不到（事件不存在、版本被清理、payload 无全文或副本已截断）就
        没有全文，那种条目只能标 stored_text_only，不得被说成全文判定。
        """
        if not key or not isinstance(text, str) or not text.strip():
            return False
        if not confirmed:
            return False
        stamp = now if now is not None else time.time()
        entry = {"text": text.strip(), "confirmed_at": stamp,
                 "used_at": stamp, "hits": 0}
        if isinstance(extra, dict):
            entry.update({k: v for k, v in extra.items() if k != "text"})
            # 第 71 轮：全文只接受非空字符串；没有就是没有（不拿 text 顶替，
            # 否则命中侧会把落库文本当成模型全文做判定）。
            _full = entry.get("model_full_text")
            if not isinstance(_full, str) or not _full.strip():
                entry.pop("model_full_text", None)
                entry.pop("model_full_text_chars", None)
                entry.pop("model_full_text_truncated", None)
        with self._lock:
            self._entries[key] = entry
            while len(self._entries) > self.max_entries:
                oldest = min(self._entries,
                             key=lambda k: self._entries[k]["used_at"])
                self._entries.pop(oldest, None)
                self.evictions += 1
        store = self._store()
        if store is not None:
            try:
                store.upsert_pattern(
                    key, text.strip(), confirmed_at=stamp,
                    fact_signature=(extra or {}).get("fact_signature")
                    if isinstance(extra, dict) else None,
                    camera_id=(extra or {}).get("camera_id")
                    if isinstance(extra, dict) else None,
                    source_event_id=(extra or {}).get("source_event_id")
                    if isinstance(extra, dict) else None)
                store.evict_patterns(self.max_entries)
            except Exception:  # noqa: BLE001
                self.persist_errors += 1
            finally:
                store.close()
        return True

    def get(self, key, *, now=None):
        if not key:
            return None
        stamp = now if now is not None else time.time()
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            # 内存未命中时回查事件库：重启后仍能复用已确认模式。
            store = self._store()
            if store is not None:
                _recovered = {}
                _expired_in_store = False
                try:
                    row = store.get_pattern(key)
                    if row is not None:
                        # 第 72 轮：先判 TTL 再回查全文——过期条目不该白查一次，
                        # 也不该把“过期”记成一次全文回查失败。
                        _expired_in_store = bool(
                            self.ttl_s and (stamp - float(row["confirmed_at"]))
                            > float(self.ttl_s))
                        if not _expired_in_store:
                            # 全文不在 pattern_cache 里，回查该事件的描述 payload
                            # 还原（不升 schema）。必须在 close() 前做。
                            _recovered = self._recover_model_full_text(store, row)
                except Exception:  # noqa: BLE001
                    row = None
                    self.persist_errors += 1
                finally:
                    store.close()
                if row is not None:
                    # 持久化条目同样受 TTL 约束。
                    if _expired_in_store:
                        self.expired += 1
                        return None
                    # 指纹必须一起带回来：否则重启后“复用前核对”永远失败，
                    # 经验会在重启后整体失效（实测复现）。
                    # 第 71 轮：落盘条目没有 model_full_text 列（不改库结构）。
                    # 第 72 轮：全文由 _recovered 从该事件的描述 payload 还原；
                    # 还原不到时这里只有文本，理解侧据此如实标 stored_text_only。
                    record = {"text": row["text"],
                              "confirmed_at": row["confirmed_at"],
                              "used_at": stamp, "hits": int(row["hits"]),
                              "fact_signature": row["fact_signature"],
                              "reuse_count": int(row["reuse_count"] or 0),
                              "camera_id": row["camera_id"],
                              "source_event_id": row["source_event_id"]}
                    record.update(_recovered)
                    with self._lock:
                        self._entries[key] = dict(record)
                        self.hits += 1
                    record.update({"source": "habituation",
                                   "from_store": True})
                    return record
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and self._is_expired(entry, stamp):
                # 过期条目按未命中处理并立即移除：旧确认不能无限期生效。
                self._entries.pop(key, None)
                self.expired += 1
                entry = None
            if entry is None:
                self.misses += 1
                return None
            entry["used_at"] = stamp
            entry["hits"] += 1
            self.hits += 1
            return dict(entry, source="habituation")

    def _is_expired(self, entry, now):
        if not self.ttl_s:
            return False
        confirmed_at = entry.get("confirmed_at")
        if confirmed_at is None:
            return False
        return (float(now) - float(confirmed_at)) > float(self.ttl_s)

    def purge_expired(self, *, now=None):
        """清理过期条目；返回清理条数。"""
        stamp = now if now is not None else time.time()
        removed = 0
        with self._lock:
            for key in list(self._entries):
                if self._is_expired(self._entries[key], stamp):
                    self._entries.pop(key, None)
                    removed += 1
            self.expired += removed
        return removed

    def invalidate(self, key):
        with self._lock:
            return self._entries.pop(key, None) is not None

    def clear(self):
        with self._lock:
            self._entries.clear()

    def status(self):
        with self._lock:
            return {"entries": len(self._entries),
                    "max_entries": self.max_entries, "hits": self.hits,
                    "misses": self.misses, "evictions": self.evictions,
                    "expired": self.expired, "ttl_s": self.ttl_s,
                    # 第 72 轮：重启后回查全文的计数（区分取到/取不到/截断放弃）。
                    "full_text_recovered": self.full_text_recovered,
                    "full_text_recovery_missed":
                        self.full_text_recovery_missed,
                    "full_text_recovery_truncated":
                        self.full_text_recovery_truncated}
