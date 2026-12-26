"""understanding_worker.py —— 唯一理解调度器（有界队列、单线程、可停止）。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time

from . import image_io
from .bounded_cache import LRUCounter
from .event_store import EventStore
from .l1_material import FrameFact, SelectionLedger, build_request_manifest
from .slow_path import L1Budget, build_l1_handoff
from .understanding_handoff import (
    _attach_boxes_to_records,
    _boxes_for_handoff,
    _boxes_from_newest_frame,
    _boxes_from_observations,
    _complete_source_frame,
    _estimate_call_cost,
    _evidence_meta,
    _evidence_sha256,
    _frame_quality_of,
    _frame_status_of,
    _handoff_material,
    _iou_xyxy,
    _match_status_of,
    _nearest_stale_match,
    _observations_for_frame,
    _render_gaps_for_prompt,
    _row_values,
    _selection_payload,
    _with_observation_frame_id,
    build_frame_facts,
    merge_frames,
    select_frame_facts,
    select_frames,
    serialize_source_frames,
)
from .understanding_layers import UnderstandingLayersMixin

#: 默认提示词。只保留最短一条否定约束，减少漏述与幻觉。
DEFAULT_PROMPT = (
    "描述这张画面中可观察到的内容，用一句话。"
    "只写你能直接看到的东西，不要补充不存在的物体或编造时间。"
)

#: 低于该像素数（宽 x 高）的帧不送模型，避免低分辨率幻觉。
MIN_FRAME_PIXELS = 640 * 360

GAP_BASIS_MODEL_FULL = "model_full_text"
GAP_BASIS_L3_TEXT = "l3_text"
GAP_BASIS_L4_RENDER = "l4_rendered_text"
GAP_BASIS_STORED = "stored_text_only"
GAP_BASIS_NOT_CHECKED = "not_checked_no_gap"
GAP_BASIS_NO_MODEL_TEXT = "no_model_text"

MODEL_FULL_TEXT_MAX_CHARS = 2048
VERSION_CONFLICT_RETRIES = 3

_DEFINITE_CONCLUSION_TERMS = (
    "拿走了", "偷走", "盗走", "抢走", "撬开", "撬门", "破门",
    "闯入", "潜入", "翻越", "进入室内", "已经离开", "正在搬走",
    "搬走", "打开门", "打开了门", "推开门", "撞开门",
    "忙碌", "翻找", "正在搬运", "拆卸", "破坏了",
)


class _PriorityItem:
    """优先队列条目：价值高的先出队，同价值 FIFO。"""

    __slots__ = ("value", "seq", "item")

    def __init__(self, value, seq, item):
        self.value = value
        self.seq = seq
        self.item = item

    def __lt__(self, other):
        if self.value != other.value:
            return self.value > other.value
        return self.seq < other.seq


class _ValueQueue:
    """有界优先队列：满时按价值淘汰。"""

    def __init__(self, maxsize):
        self.maxsize = int(maxsize)
        self._items = []
        self._lock = threading.Lock()
        self._seq = 0
        self._cond = threading.Condition(self._lock)

    def _sort_locked(self):
        self._items.sort()

    def put(self, value, item):
        with self._cond:
            entry = _PriorityItem(value, self._seq, item)
            self._seq += 1
            evicted = None
            if len(self._items) >= self.maxsize:
                self._sort_locked()
                worst = self._items[-1]
                if worst.value >= value:
                    return False, None
                evicted = self._items.pop().item
            self._items.append(entry)
            self._sort_locked()
            self._cond.notify()
            return True, evicted

    def get(self, timeout=None):
        with self._cond:
            if not self._items:
                self._cond.wait(timeout)
            if not self._items:
                return None
            self._sort_locked()
            return self._items.pop(0).item

    def qsize(self):
        with self._lock:
            return len(self._items)

    def snapshot(self):
        with self._lock:
            self._sort_locked()
            return [entry.item for entry in self._items]


def _failure_detail(exc):
    """把异常压成可入库短原因，不带入路径或凭据。"""
    name = type(exc).__name__
    text = str(exc) or ""
    clean = "".join(ch for ch in text
                    if ch.isalnum() or ch in "_:-.= ")[:120].strip()
    return ("%s:%s" % (name, clean)) if clean else name


def _strip_uncertainty_field(text):
    """去掉「不确定：」行，用于在全文上扫描确定结论。"""
    if not isinstance(text, str):
        return ""
    return "\n".join(line for line in text.splitlines()
                     if not line.strip().startswith("不确定"))


def _definite_conclusions(text):
    if not isinstance(text, str):
        return []
    return [term for term in _DEFINITE_CONCLUSION_TERMS if term in text]


def _definite_in_model_output(model_text, stored_text=None):
    for candidate in (model_text, stored_text):
        if not candidate:
            continue
        terms = _definite_conclusions(_strip_uncertainty_field(candidate))
        if terms:
            return terms
    return []


def _block_definite_under_gap(text, gap_note, *, model_text=None):
    terms = _definite_in_model_output(model_text, text)
    if not terms or not gap_note:
        return text, terms
    if "因覆盖缺口无法确认" in text:
        return text, terms
    note = ("\n（因覆盖缺口无法确认：本段材料缺 %s，上文涉及的动作/去向未经完整画面支持。）"
            % ("、".join(terms),))
    return text + note, terms


def _guard_under_gap(text, gap_note, *, model_text=None):
    """统一的缺口下确定结论拦截入口。"""
    if not gap_note:
        return text, []
    return _block_definite_under_gap(text, gap_note, model_text=model_text)


def _gap_guard_basis(model_text, text, *, source=None, gap_note=None):
    """记录本次缺口判定的依据等级。"""
    full = model_text if isinstance(model_text, str) else ""
    if not full.strip():
        full = ""
    if gap_note is not None and not gap_note:
        basis = GAP_BASIS_NOT_CHECKED
    else:
        basis = source or (GAP_BASIS_MODEL_FULL if full else GAP_BASIS_STORED)
    return {
        "gap_guard_basis": basis,
        "model_text_available": bool(full),
        "model_text_chars": len(full),
        "stored_text_chars": len(text) if isinstance(text, str) else 0,
    }


def _bounded_model_text(model_text, limit=None):
    """生成写入描述 payload 的有界模型全文副本。"""
    if not isinstance(model_text, str) or not model_text.strip():
        return None
    cap = int(limit if limit is not None else MODEL_FULL_TEXT_MAX_CHARS)
    if cap < 1:
        cap = MODEL_FULL_TEXT_MAX_CHARS
    body = model_text.strip()
    return {
        "model_full_text": body[:cap],
        "model_full_text_chars": len(body),
        "model_full_text_truncated": len(body) > cap,
    }


class DescriptionVersionConflict(RuntimeError):
    """同一事件的描述版本号在重试上限内始终撞键。"""


def _anchor_payload(store, event_id, payload):
    """给描述 payload 补上它**说的那段时间**，供时间线定位。

    为什么必须在写库时补：描述是按段增量产出的，第 7 条描述属于事件的
    中段而不是开头。只存 t_created（写入时刻）时，界面上只能知道"什么时候
    写的"，不知道"说的是哪一段"——时间线就无法把描述挂到对应时刻上。
    这里取事件当前的 [t_start, t_last] 作为该段覆盖区间，随描述一起落库。
    """
    data = {}
    if isinstance(payload, dict):
        data = dict(payload)
    elif isinstance(payload, str) and payload.strip():
        try:
            loaded = json.loads(payload)
            if isinstance(loaded, dict):
                data = loaded
        except ValueError:
            data = {}
    try:
        row = store.conn.execute(
            "SELECT t_start, t_last FROM events WHERE event_id=?",
            (event_id,)).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    if row is None:
        return data
    try:
        event_start = float(row["t_start"])
        event_last = float(row["t_last"])
    except (TypeError, ValueError, KeyError):
        return data
    # 每段描述覆盖**它自己那一小段时间**，而不是"从头到现在"。
    # 累积式覆盖会让 12 条描述全都从事件开头算起，时间线上就叠成一团，
    # 看不出"第 40 秒发生了什么"。起点取上一条描述的终点，接不上就退回
    # 事件起点——宁可区间宽一点，也不能凭空造一个没观察过的起点。
    start = event_start
    try:
        prev = store.conn.execute(
            "SELECT payload FROM description_versions"
            " WHERE event_id=? ORDER BY version DESC LIMIT 1",
            (event_id,)).fetchone()
        if prev is not None and prev["payload"]:
            old = json.loads(prev["payload"])
            if isinstance(old, dict) and old.get("covers_to") is not None:
                candidate = float(old["covers_to"])
                if event_start <= candidate <= event_last:
                    start = candidate
    except Exception:  # noqa: BLE001
        start = event_start
    data["covers_from"] = start
    data["covers_to"] = event_last
    return data


def _next_description_version(store, event_id):
    """按 MAX(version)+1 取下一描述版本号。"""
    row = store.conn.execute(
        "SELECT MAX(version) AS v FROM description_versions WHERE event_id=?",
        (event_id,)).fetchone()
    current = None
    if row is not None:
        try:
            current = row["v"]
        except (KeyError, IndexError, TypeError):
            current = row[0]
    try:
        return int(current or 0) + 1
    except (TypeError, ValueError):
        return 1


class _HabituationText(str):
    """命中文本（str 子类），附带条目里的模型全文与截断元信息。"""

    model_full_text = ""
    model_full_text_truncated = False
    model_full_text_chars = None


class UnderstandingWorker(UnderstandingLayersMixin):
    """单实例、有界、可停止的理解调度器。"""

    MAX_QUEUE = 16
    LEDGER_PAYLOAD_KEY = "selection_ledger"
    MAX_EVENT_LEDGERS = 256
    MAX_LEDGER_PERSIST_FAILURES = 3
    MAX_LEDGER_RESAVE_ATTEMPTS = 4

    _ATTENTION_WORDS = {"notice": "提示", "urgent": "紧急"}
    _INFERENCE_MARKERS = ("可能", "似乎", "应该是", "大概是", "推测",
                          "或许", "也许", "估计")
    _UNKNOWN_MARKERS = ("不确定", "无法判断", "细节不足", "看不清",
                        "无法确定", "不清楚")
    _UNCERTAINTY_FIELD = re.compile(r"不确定[:：][ \t]*([^|\n]*)")
    _DESCRIPTION_FIELD = re.compile(r"描述[:：][ \t]*([^|\n]*)")
    _TRAILING_PUNCT = "。．.！!，,；;、:： \t\r\n"
    _LABEL_LEAD = "（）()【】[]「」『』）)】］｝｣-*·•—–\u3000 \t"
    _LABEL_ANNOTATION = re.compile(
        r"^[（(【\[「『｢][^（()）【】\[\]」』｣]*[）)\]」』｣]$")
    _NEGATED_VALUES = frozenset([
        "", "无", "没有", "暂无",
        "无不确定", "没有不确定", "暂无不确定",
        "无异常", "没有异常", "无异常情况",
    ])

    def __init__(self, event_db, provider=None, *, model_ref=None,
                 stop_event=None, prompt=DEFAULT_PROMPT, onset_frame_limit=3,
                 narrative_enabled=False, structured_prompt=False,
                 policy=None, max_queue=None, l1_budget=None):
        self.event_db = event_db
        self.provider = provider
        self.model_ref = model_ref or "unknown"
        self.stop_event = stop_event or threading.Event()
        self.prompt = prompt
        self.enhancement = None
        self.config_version = "convergence-v1"
        self.l1_budget = l1_budget if l1_budget is not None else L1Budget()
        self._last_model_output = None
        self._last_model_output_event = None
        self.crop_hook = None
        self.habituation = None
        self.bus = None
        self.onset_frame_limit = max(1, min(3, int(onset_frame_limit or 3)))
        self.structured_prompt = bool(structured_prompt)
        self.policy = dict(policy or {}) if policy else None
        self.narrative_enabled = bool(narrative_enabled)
        self._narrative_attempts = LRUCounter(1024)
        self._last_narrative_at = 0.0
        self.retry_interval_s = 15.0
        self.retry_batch = 2
        self.retry_max_attempts = 3
        self._last_retry_at = 0.0
        self._queue = _ValueQueue(
            maxsize=(self.MAX_QUEUE if max_queue is None
                     else max(1, int(max_queue))))
        self._pending = {}
        self._deferred = {}
        self._event_ledgers = {}
        self._ledger_refs = {}
        self._ledger_gen = {}
        self._ledger_persist_failures = {}
        self._pending_lock = threading.Lock()
        self._thread = None
        self._lock = threading.Lock()
        self._stats = {
            "submitted": 0, "dropped": 0, "ok": 0,
            "failed": 0, "last_error": None,
            "merged": 0, "merged_close": 0, "evicted": 0,
            "enhanced": 0, "narratives": 0, "recovered": 0,
            "abandoned": 0,
        }
        self.block_when_full = False
        self.continuity_enabled = True
        self.merge_mode = "auto"
        self._active = 0
        self._needs_warmup = False
        self._warmup_done = False

    def _with_store(self, fn, default=False):
        """在锁外短连接执行 DB 操作并安全关闭。"""
        try:
            store = EventStore(self.event_db)
        except Exception:  # noqa: BLE001
            return default
        try:
            return fn(store)
        except Exception:  # noqa: BLE001
            return default
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    # ---- 累计选材账目生命周期 ----

    def _retain_ledger(self, event_id):
        self._ledger_refs[event_id] = self._ledger_refs.get(event_id, 0) + 1

    def _release_ledger(self, event_id, *, failed=False):
        """分段加锁释放事件账目（先冻结快照、锁外落库、复核代次后再删）。"""
        with self._pending_lock:
            busy = event_id in self._pending or event_id in self._deferred
            refs = self._ledger_refs.get(event_id, 0)
            ledger = self._event_ledgers.get(event_id)
            if ledger is None:
                self._ledger_refs.pop(event_id, None)
                return True
            generation = self._ledger_gen.get(event_id, 0)
            frozen = ledger.as_dict()
            may_release = not (refs > 0 or busy or failed)

        ok = self._persist_ledger_frozen(event_id, frozen)
        if not ok:
            failures = self._ledger_persist_failures.get(event_id, 0) + 1
            self._ledger_persist_failures[event_id] = failures
            with self._lock:
                self._stats["ledger_persist_failed"] = (
                    self._stats.get("ledger_persist_failed", 0) + 1)
            if failures < self.MAX_LEDGER_PERSIST_FAILURES:
                return False
            self._mark_ledger_damage(event_id, ledger, reason="ledger_persist_dropped")
            with self._lock:
                self._stats["ledger_persist_dropped"] = (
                    self._stats.get("ledger_persist_dropped", 0) + 1)
                self._stats["last_error"] = "ledger_persist_dropped"
        else:
            self._ledger_persist_failures.pop(event_id, None)

        if not may_release:
            return False

        for _attempt in range(self.MAX_LEDGER_RESAVE_ATTEMPTS):
            with self._pending_lock:
                current = self._event_ledgers.get(event_id)
                if current is None:
                    return True
                if (self._ledger_gen.get(event_id, 0) == generation
                        and current is ledger):
                    break
                ledger = current
                generation = self._ledger_gen.get(event_id, 0)
                frozen = ledger.as_dict()
            if not self._persist_ledger_frozen(event_id, frozen):
                return False

        with self._pending_lock:
            if (self._event_ledgers.get(event_id) is not ledger
                    or self._ledger_gen.get(event_id, 0) != generation
                    or self._ledger_refs.get(event_id, 0) > 0
                    or event_id in self._pending
                    or event_id in self._deferred):
                return False
            self._ledger_refs.pop(event_id, None)
            self._event_ledgers.pop(event_id, None)
            self._ledger_gen.pop(event_id, None)
            self._ledger_persist_failures.pop(event_id, None)
            return True

    def _trim_ledgers(self):
        if len(self._event_ledgers) <= self.MAX_EVENT_LEDGERS:
            return
        with self._pending_lock:
            busy_ids = set(self._pending) | set(self._deferred)
        for event_id in list(self._event_ledgers):
            if len(self._event_ledgers) <= self.MAX_EVENT_LEDGERS:
                break
            if event_id in busy_ids or self._ledger_refs.get(event_id, 0) > 0:
                continue
            self._release_ledger(event_id)

    def _ledger_for_event(self, event_id):
        ledger = self._event_ledgers.get(event_id)
        if ledger is not None:
            return ledger
        ledger = self._load_persisted_ledger(event_id) or SelectionLedger()
        if getattr(ledger, "damage", None) is None:
            damage = self._load_ledger_damage(event_id)
            if damage:
                ledger.damage = dict(damage)
        with self._pending_lock:
            self._event_ledgers[event_id] = ledger
            self._ledger_gen[event_id] = self._ledger_gen.get(event_id, 0) + 1
        return ledger

    def record_gap(self, event_id, ledger, *, kind, detail=None):
        """登记一次覆盖缺口（同一 kind + round 不重复）。"""
        if ledger is None:
            return False
        round_no = len(getattr(ledger, "rounds", ()) or ())
        gaps = getattr(ledger, "gaps", None)
        if gaps is None:
            return False
        if any(e.get("kind") == kind and e.get("round") == round_no for e in gaps):
            return False
        gaps.append({
            "kind": str(kind),
            "round": round_no,
            "at": time.time(),
            "detail": (dict(detail) if isinstance(detail, dict)
                       else ({} if detail is None else {"note": str(detail)})),
        })
        with self._pending_lock:
            if self._event_ledgers.get(event_id) is ledger:
                self._ledger_gen[event_id] = self._ledger_gen.get(event_id, 0) + 1
        return True

    def _ledger_append(self, event_id, ledger, *, stage, report, kept_frames):
        ledger.record(stage=stage, report=report, kept_frames=kept_frames)
        with self._pending_lock:
            if self._event_ledgers.get(event_id) is ledger:
                self._ledger_gen[event_id] = self._ledger_gen.get(event_id, 0) + 1
        return ledger

    def _load_persisted_ledger(self, event_id):
        def _load(store):
            versions = store.description_versions(event_id)
            if versions:
                data = json.loads(versions[-1]["payload"] or "{}")
                ledger = SelectionLedger.from_dict(data.get("selection"))
                if ledger is not None:
                    return ledger
            row = store.conn.execute(
                "select payload from events where event_id=?",
                (event_id,)).fetchone()
            if row is None:
                return None
            data = json.loads(row["payload"] or "{}")
            return SelectionLedger.from_dict(data.get(self.LEDGER_PAYLOAD_KEY))

        return self._with_store(_load, default=None)

    @staticmethod
    def _apply_selection_snapshot(store, event_id, snapshot):
        if not isinstance(snapshot, dict):
            return False
        ok = store.merge_event_payload(
            event_id, {UnderstandingWorker.LEDGER_PAYLOAD_KEY: snapshot})
        try:
            versions = store.description_versions(event_id)
            if not versions:
                return bool(ok)
            latest = versions[-1]
            payload = json.loads(latest["payload"] or "{}")
        except Exception:  # noqa: BLE001
            return bool(ok)
        stored = payload.get("selection")
        if stored == snapshot:
            return bool(ok)
        if not isinstance(stored, dict):
            payload["selection"] = snapshot
        elif stored.get("complete") is True:
            return bool(ok)
        elif UnderstandingWorker._ledger_prefix_compatible(stored, snapshot):
            payload["selection"] = snapshot
        else:
            return bool(ok)
        try:
            store.conn.execute(
                "update description_versions set payload=? where description_id=?",
                (json.dumps(payload, ensure_ascii=False),
                 latest["description_id"]))
            store.conn.commit()
        except Exception:  # noqa: BLE001
            return bool(ok)
        return bool(ok)

    @staticmethod
    def _ledger_prefix_compatible(stored, frozen):
        if not isinstance(stored, dict) or not isinstance(frozen, dict):
            return False
        old_rounds = stored.get("rounds") or []
        new_rounds = frozen.get("rounds") or []
        if len(new_rounds) < len(old_rounds):
            return False
        try:
            return all(old_rounds[i] == new_rounds[i] for i in range(len(old_rounds)))
        except (TypeError, IndexError):
            return False

    def _persist_ledger_frozen(self, event_id, frozen):
        if not isinstance(frozen, dict):
            return False
        return self._with_store(
            lambda store: self._apply_selection_snapshot(store, event_id, frozen),
            default=False)

    def _mark_ledger_damage(self, event_id, ledger, *, reason):
        info = {
            "reason": str(reason),
            "at": time.time(),
            "dropped_count": len(getattr(ledger, "dropped", ()) or ()),
            "note": "ledger snapshot could not be persisted; history may be incomplete",
        }
        if ledger is not None and getattr(ledger, "damage", "missing") is None:
            try:
                ledger.damage = dict(info)
            except Exception:  # noqa: BLE001
                pass
        if ledger is not None:
            self._persist_ledger_frozen(event_id, ledger.as_dict())
        return self._with_store(
            lambda store: bool(store.merge_event_payload(
                event_id, {"ledger_damage": info})),
            default=False)

    def _load_ledger_damage(self, event_id):
        def _load(store):
            row = store.conn.execute(
                "select payload from events where event_id=?",
                (event_id,)).fetchone()
            if row is None:
                return None
            data = json.loads(row["payload"] or "{}")
            damage = data.get("ledger_damage")
            return dict(damage) if isinstance(damage, dict) else None

        return self._with_store(_load, default=None)

    def _persist_ledger_snapshot(self, event_id, ledger):
        if ledger is None:
            return True
        return self._persist_ledger_frozen(event_id, ledger.as_dict())

    def _persist_ledger_now(self, event_id):
        return self._persist_ledger_snapshot(
            event_id, self._event_ledgers.get(event_id))

    # ---- 任务投递、队列与调度 ----

    def submit(self, event_id, frame_bgr, evidence_refs=(), observed_at=None,
               *, frames=None, object_facts=None, stage="onset",
               missing_frames=(), priority=0, motions=None,
               source_frames=None, detection_drops=0, gated_skips=0):
        """非阻塞投递；队列满则丢弃/延后，绝不阻塞相机线程。"""
        if self.provider is None:
            with self._lock:
                self._stats["dropped"] += 1
                self._stats["last_error"] = "provider_unavailable"
            self._record_attempt(event_id, "provider_unavailable", "未配置理解模型")
            return False

        shape = getattr(frame_bgr, "shape", None)
        if shape is not None and len(shape) >= 2:
            if int(shape[0]) * int(shape[1]) < MIN_FRAME_PIXELS:
                with self._lock:
                    self._stats["dropped"] += 1
                    self._stats["last_error"] = "frame_too_small"
                self._record_attempt(
                    event_id, "dropped",
                    "帧过小 %dx%d < %d 像素" % (shape[1], shape[0],
                                                 MIN_FRAME_PIXELS))
                return False

        _frame_list = list(frames) if frames else (
            [frame_bgr] if frame_bgr is not None else [])
        _material_budget = self._effective_budget()
        _submit_keep = self.onset_frame_limit if stage == "onset" else 3
        if getattr(self, "enhancement", None) is not None:
            _submit_keep = max(
                _submit_keep,
                int(getattr(_material_budget, "material_frames", 0) or 0))
        _selected_facts, _submit_report = (self._build_frame_facts(
            _frame_list,
            limit=_submit_keep,
            facts=tuple(object_facts or ()),
            motions=(list(motions) if motions else None),
            stage=stage, event_id=event_id, observed_at=observed_at,
            source_frames=source_frames) if _frame_list else ([], None))
        _selected_frames = [record.frame for record in _selected_facts]

        _ledger = self._ledger_for_event(event_id)
        self._ledger_append(event_id, _ledger, stage=stage,
                            report=_submit_report, kept_frames=_selected_facts)
        if int(detection_drops or 0) > 0:
            _ledger.detection_drops = (
                int(getattr(_ledger, "detection_drops", 0) or 0)
                + int(detection_drops))
            self.record_gap(event_id, _ledger, kind="detection_dropped",
                            detail={"count": int(detection_drops)})
        if int(gated_skips or 0) > 0:
            _ledger.gated_skips = (
                int(getattr(_ledger, "gated_skips", 0) or 0)
                + int(gated_skips))
            self.record_gap(event_id, _ledger, kind="detection_gated",
                            detail={"count": int(gated_skips)})

        item = {
            "event_id": event_id,
            "frame": frame_bgr,
            "evidence_refs": tuple(evidence_refs),
            "observed_at": observed_at if observed_at is not None else time.time(),
            "frame_facts": _selected_facts,
            "source_frames": tuple(source_frames or ()),
            "frames": _selected_frames,
            "object_facts": tuple(object_facts or ()),
            "selection_ledger": _ledger,
            "motions": tuple(float(m) for m in motions) if motions else (),
            "missing_frames": tuple(missing_frames or ()),
            "priority": int(priority or 0),
            "stage": stage,
        }
        with self._pending_lock:
            existing = self._pending.get(event_id)
            if existing is not None and not existing.get("started"):
                self._merge_into(existing, item)
                self._ledger_gen[event_id] = self._ledger_gen.get(event_id, 0) + 1
                merged_close = (item.get("stage") == "close"
                                and existing.get("stage") != "close")
                with self._lock:
                    key = "merged_close" if merged_close else "merged"
                    self._stats[key] = self._stats.get(key, 0) + 1
                return True
            self._pending[event_id] = item

        if self.block_when_full:
            while self._queue.qsize() >= self._queue.maxsize \
                    and not self.stop_event.wait(0.05):
                pass
        self._retain_ledger(event_id)
        with self._pending_lock:
            accepted, evicted = self._queue.put(self._item_value(item), item)
        if not accepted:
            with self._pending_lock:
                self._deferred[event_id] = item
        if evicted is not None:
            with self._lock:
                self._stats["evicted"] = self._stats.get("evicted", 0) + 1
            evicted_id = (evicted.get("event_id")
                          if isinstance(evicted, dict) else None)
            if evicted_id:
                _evicted_ledger = self._ledger_for_event(evicted_id)
                if _evicted_ledger is not None:
                    _evicted_ledger.evicted_materials += 1
                    self.record_gap(
                        evicted_id, _evicted_ledger,
                        kind="material_evicted_from_queue",
                        detail={"stage": (evicted.get("stage")
                                          if isinstance(evicted, dict) else None)})
                with self._pending_lock:
                    self._deferred[evicted_id] = evicted
        with self._lock:
            self._stats["submitted"] += 1
        return True

    def _promote_deferred(self):
        with self._pending_lock:
            while self._deferred and self._queue.qsize() < self._queue.maxsize:
                event_id = next(iter(self._deferred))
                item = self._deferred.pop(event_id)
                self._queue.put(self._item_value(item), item)

    @staticmethod
    def _merge_into(existing, incoming):
        """把新素材并入未开始的调用（帧保首尾、事实去重、优先级取高）。"""
        existing_facts = list(existing.get("frame_facts") or ())
        incoming_facts = list(incoming.get("frame_facts") or ())
        if not existing_facts and existing.get("frames"):
            existing_facts = UnderstandingWorker._build_frame_facts(
                list(existing.get("frames") or []), limit=3,
                facts=tuple(existing.get("object_facts") or ()),
                motions=list(existing.get("motions") or ()) or None,
                stage=existing.get("stage") or "onset",
                event_id=existing.get("event_id"),
                observed_at=existing.get("observed_at"))
        if not incoming_facts and incoming.get("frames"):
            incoming_facts = UnderstandingWorker._build_frame_facts(
                list(incoming.get("frames") or []), limit=3,
                facts=tuple(incoming.get("object_facts") or ()),
                motions=list(incoming.get("motions") or ()) or None,
                stage=incoming.get("stage") or "onset",
                event_id=incoming.get("event_id"),
                observed_at=incoming.get("observed_at"))
        raw_existing = [f for f in (
            existing.get("frames") or [existing.get("frame")]) if f is not None]
        raw_incoming = [f for f in (
            incoming.get("frames") or [incoming.get("frame")]) if f is not None]
        if not existing_facts and not incoming_facts:
            merged_raw = [f for grp in (raw_existing, raw_incoming)
                          for f in grp if f is not None]
            existing["frame_facts"] = []
            existing["frames"] = (merged_raw[:3] if len(merged_raw) > 3
                                  else merged_raw)
        else:
            _merged_stage = (
                "close" if (incoming.get("stage") == "close"
                            or existing.get("merged_close"))
                else (existing.get("stage") or "onset"))
            merged_facts, _merge_report = (
                UnderstandingWorker._select_frame_facts(
                    existing_facts, incoming_facts, limit=3,
                    stage=_merged_stage, keep_report=True))
            existing["frame_facts"] = merged_facts
            existing["frames"] = [item.frame for item in merged_facts]
            _ledger = existing.get("selection_ledger")
            if _ledger is None:
                _ledger = SelectionLedger()
                existing["selection_ledger"] = _ledger
            _ledger.record(stage=_merged_stage, report=_merge_report,
                           kept_frames=merged_facts)

        existing["evidence_refs"] = tuple(dict.fromkeys(
            tuple(existing.get("evidence_refs") or ())
            + tuple(incoming.get("evidence_refs") or ())))
        existing["object_facts"] = tuple(dict.fromkeys(
            tuple(existing.get("object_facts") or ())
            + tuple(incoming.get("object_facts") or ())))
        existing["motions"] = tuple(
            item.motion for item in (existing.get("frame_facts") or ())
            if getattr(item, "motion", None) is not None)
        if incoming.get("frame") is not None:
            existing["frame"] = incoming["frame"]
        existing["observed_at"] = max(existing["observed_at"],
                                      incoming["observed_at"])
        existing["priority"] = max(int(existing.get("priority") or 0),
                                   int(incoming.get("priority") or 0))
        existing["missing_frames"] = tuple(dict.fromkeys(
            tuple(existing.get("missing_frames") or ())
            + tuple(incoming.get("missing_frames") or ())))
        if incoming.get("stage") == "close" and existing.get("stage") != "close":
            existing["merged_close"] = True

    def wait_idle(self, timeout=None, poll=0.1):
        """等待队列清空且无在途任务；超时或停止返回 False。"""
        if self.provider is None or self._thread is None:
            return True
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                active = self._active
            with self._pending_lock:
                pending = len(self._pending)
            if active == 0 and pending == 0 and self._queue.qsize() == 0:
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            if self.stop_event.wait(poll):
                return False

    @staticmethod
    def _item_value(item):
        if not isinstance(item, dict):
            return 0
        facts = item.get("object_facts") or ()
        frames = item.get("frames") or ()
        score = int(item.get("priority") or 0)
        if facts:
            score += 100 * len(facts)
        score += 10 * min(len(frames), 3)
        if item.get("frame") is not None:
            score += 1
        return score

    def start(self):
        if self.provider is None or self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run, name="understanding",
                                        daemon=True)
        self._thread.start()
        return self

    def _run_initial_warmup(self):
        """在后台理解线程内首次执行一次模型预热，避免阻塞启动。"""
        if not getattr(self, "_needs_warmup", False):
            return
        self._needs_warmup = False
        if self.provider is None or self.stop_event.is_set():
            return
        warm = getattr(self.provider, "warmup", None)
        if not callable(warm):
            self._warmup_done = True
            return
        try:
            result = warm()
            if isinstance(result, dict) and not result.get("ok"):
                print("[convergence] 后台模型预热失败（%s）；首个事件将自行加载"
                      % (result.get("error"),))
        except Exception as exc:  # noqa: BLE001
            print("[convergence] 后台模型预热异常（%s）；首个事件将自行加载"
                  % (type(exc).__name__,))
        self._warmup_done = True

    def _run(self):
        self._run_initial_warmup()
        while not self.stop_event.is_set():
            try:
                self._promote_deferred()
                item = self._queue.get(timeout=0.5)
                if item is None:
                    self._maybe_retry_missing()
                    self._maybe_run_narrative()
                    continue
                with self._pending_lock:
                    item["started"] = True
                    with self._lock:
                        self._active += 1
                    self._pending.pop(item["event_id"], None)
            except Exception:  # noqa: BLE001
                self._maybe_retry_missing()
                continue
            _failed = False
            try:
                self._understand(item)
            except Exception as exc:  # noqa: BLE001
                _failed = True
                with self._lock:
                    self._stats["failed"] += 1
                    self._stats["last_error"] = type(exc).__name__
            finally:
                with self._lock:
                    self._active -= 1
                _event_id = (item.get("event_id")
                             if isinstance(item, dict) else None)
                if _event_id is not None:
                    _refs = self._ledger_refs.get(_event_id, 0)
                    if _refs > 0:
                        self._ledger_refs[_event_id] = _refs - 1
                    self._release_ledger(_event_id, failed=_failed)
                    self._trim_ledgers()
            self._maybe_retry_missing()

    # ---- 空闲回补与叙事 ----

    def _maybe_retry_missing(self):
        """队列空闲时回补没有任何描述的事件。"""
        if self.provider is None or self.stop_event.is_set():
            return 0
        now = time.monotonic()
        if now - getattr(self, "_last_retry_at", 0.0) < self.retry_interval_s:
            return 0
        self._last_retry_at = now
        try:
            if self._queue.qsize() > 0:
                return 0
        except Exception:  # noqa: BLE001
            pass

        def _retry(store):
            rows = store.conn.execute(
                "SELECT e.event_id, e.camera_id,"
                " (SELECT COUNT(*) FROM understanding_attempts a"
                "  WHERE a.event_id=e.event_id) AS attempts"
                " FROM events e"
                " WHERE NOT EXISTS (SELECT 1 FROM description_versions d"
                "  WHERE d.event_id=e.event_id)"
                " ORDER BY e.t_start DESC LIMIT ?",
                (self.retry_batch,)).fetchall()
            filled = 0
            for row in rows:
                if filled >= self.retry_batch:
                    break
                event_id = row["event_id"]
                if int(row["attempts"] or 0) >= self.retry_max_attempts:
                    continue
                with self._pending_lock:
                    if event_id in self._pending:
                        continue
                frame, evidence_id = self._stored_frame(store, event_id)
                if frame is None:
                    continue
                if self.submit(event_id, frame,
                               evidence_refs=((evidence_id,) if evidence_id else ()),
                               stage="backlog"):
                    filled += 1
            return filled

        filled = self._with_store(_retry, default=0)
        if filled:
            with self._lock:
                self._stats["recovered"] = (
                    self._stats.get("recovered", 0) + filled)
        return filled

    def _maybe_run_narrative(self):
        """队列空闲时为已闭合事件生成叙事（每次最多一条）。"""
        if not self.narrative_enabled or self.provider is None:
            return 0
        if self.stop_event.is_set():
            return 0
        now = time.monotonic()
        if now - self._last_narrative_at < 10.0:
            return 0
        self._last_narrative_at = now
        try:
            if self._queue.qsize() > 0:
                return 0
        except Exception:  # noqa: BLE001
            pass

        def _run_idle(store):
            rows = store.conn.execute(
                "SELECT event_id FROM events WHERE state='closed'"
                " AND EXISTS (SELECT 1 FROM description_versions d"
                "  WHERE d.event_id=events.event_id)"
                " AND NOT EXISTS (SELECT 1 FROM description_versions d2"
                "  WHERE d2.event_id=events.event_id"
                "  AND d2.payload LIKE '%\"layer\": \"narrative\"%')"
                " ORDER BY t_start DESC LIMIT 5").fetchall()
            done = 0
            for row in rows:
                event_id = row["event_id"]
                attempts = self._narrative_attempts.get(event_id, 0)
                if attempts >= 2:
                    continue
                if self._run_narrative(store, event_id):
                    done += 1
                    break
                self._narrative_attempts[event_id] = attempts + 1
            return done

        done = self._with_store(_run_idle, default=0)
        if done:
            with self._lock:
                self._stats["narratives"] = (
                    self._stats.get("narratives", 0) + done)
        return done

    def _run_narrative(self, store, event_id):
        from .l3_narrative import build_payload, build_prompt, parse_narrative, to_text
        event = store.get_event(event_id)
        if event is None:
            return False
        versions = list(store.description_versions(event_id))
        if not versions:
            return False
        base = versions[-1]
        try:
            payload = json.loads(base["payload"] or "{}")
        except Exception:  # noqa: BLE001
            payload = {}
        facts = tuple(payload.get("object_facts") or ())
        # L4 的材料是**整条时间线**，不是最后一句描述：
        # 事件被聚合成一条，中途每段都有各自的描述（covers_from/covers_to）。
        # 只拿 base（最后一条）去叙事，等于把前面几十分钟的过程全丢掉，
        # 编出来的"推断"自然对不上真实经过。这里按时间顺序把它们串起来。
        timeline = []
        for item in versions:
            text = str(item["text"] or "").strip()
            if not text:
                continue
            try:
                item_payload = json.loads(item["payload"] or "{}")
            except Exception:  # noqa: BLE001
                item_payload = {}
            start = None
            if isinstance(item_payload, dict):
                start = item_payload.get("covers_from")
            timeline.append((start, text))
        frame, evidence_id = self._stored_frame(store, event_id)
        if frame is None:
            return False
        window = (event["t_start"],
                  event["t_end"] or event["t_last"] or event["t_start"])
        prompt = build_prompt(window=window, facts=facts,
                              description=base["text"],
                              timeline=timeline)
        try:
            result = self.provider.understand_frames(prompt, [frame], None)
        except Exception:  # noqa: BLE001
            return False
        text = (result.get("text") if isinstance(result, dict) else "") or ""
        narrative, problems = parse_narrative(text)
        if problems:
            return False

        _narr_ledger = None
        try:
            _event_payload = json.loads(event["payload"] or "{}")
        except Exception:  # noqa: BLE001
            _event_payload = {}
        if isinstance(_event_payload, dict):
            _narr_ledger = _event_payload.get(self.LEDGER_PAYLOAD_KEY)
        if not isinstance(_narr_ledger, dict):
            _narr_ledger = payload.get("selection")
        if not isinstance(_narr_ledger, dict):
            _narr_ledger = None

        _gap_note_nr = (_render_gaps_for_prompt(_narr_ledger)
                        if _narr_ledger is not None else None)
        _gap_note_src_nr = ("no_ledger" if _narr_ledger is None
                            else ("event_gaps" if _gap_note_nr else "no_gap"))
        _narr_text = to_text(narrative)
        _guard_basis_nr = _gap_guard_basis(text, _narr_text,
                                          source=GAP_BASIS_MODEL_FULL,
                                          gap_note=_gap_note_nr)
        _narr_text, _blocked_nr = _guard_under_gap(
            _narr_text, _gap_note_nr, model_text=text)
        _narr_payload = dict(
            build_payload(narrative, self.model_ref),
            gap_blocked_terms=list(_blocked_nr),
            gap_note_source=_gap_note_src_nr,
            **(_bounded_model_text(text) or {}),
            **_guard_basis_nr)

        def _build(write_version):
            return {
                "description_id": "desc:%s:v%d" % (event_id, write_version),
                "source": "vlm",
                "text": _narr_text,
                "evidence_refs": ((evidence_id,) if evidence_id else ()),
                "model_ref": self.model_ref,
                "fingerprint": self._fingerprint(_narr_text),
                "payload": _narr_payload,
            }

        self._append_description_version(store, event_id, _build)
        return True

    @staticmethod
    def _stored_frame(store, event_id):
        """取该事件已落库的帧证据并解码，无则返回 (None, None)。"""
        try:
            row = store.frame_evidence_for_event(event_id)
        except Exception:  # noqa: BLE001
            return None, None
        if row is None:
            return None, None
        try:
            base = os.path.dirname(os.path.abspath(store.path))
            full = os.path.join(base, row["path"])
            image = image_io.imread(full)
        except Exception:  # noqa: BLE001
            return None, None
        return (None, None) if image is None else (image, row["evidence_id"])

    # ---- 理解主流程 ----

    def _assemble_prompt(self, event, facts):
        """按策略层 / 结构化模板 / 对象事实组装提示词，返回 (prompt, policy_meta)。"""
        prompt = self.prompt
        policy_meta = None
        if self.policy:
            from .semantic_policy import build_policy
            memories = list(self.policy.get("memories") or [])
            if self.policy.get("facts_db"):
                try:
                    from .venue_facts import as_memories
                    try:
                        camera_id = event["camera_id"]
                    except (IndexError, KeyError, TypeError):
                        camera_id = None
                    memories = as_memories(
                        self.policy["facts_db"], camera_id=camera_id,
                        limit=int(self.policy.get("max_facts") or 5))
                except Exception:  # noqa: BLE001
                    with self._lock:
                        self._stats["facts_error"] = (
                            self._stats.get("facts_error", 0) + 1)
                    memories = []
            role_arg = (None if self.policy.get("role_enabled") is False
                        else (self.policy.get("role") or "guard"))
            prompt, policy_meta = build_policy(
                role_arg,
                user_requirements=self.policy.get("requirements"),
                memories=memories,
                venue_note=self.policy.get("venue_note"))
        elif self.structured_prompt:
            from .understanding_extra import PROMPT as STRUCTURED_PROMPT
            prompt = STRUCTURED_PROMPT
        if facts:
            prompt = prompt + " 已知检测到的对象：" + "、".join(facts) + "。"
        return prompt, policy_meta

    def _understand(self, item):
        event_id = item["event_id"]
        self._last_request_manifest = None
        self._l2_box_fallback_counters = {}
        store = EventStore(self.event_db)
        try:
            event = store.get_event(event_id)
            if event is None:
                raise ValueError("event_missing")
            frames = item.get("frames") or (
                [item["frame"]] if item.get("frame") is not None else [])
            if not frames:
                raise ValueError("no_frames")
            facts = tuple(item.get("object_facts") or ())
            prompt, policy_meta = self._assemble_prompt(event, facts)

            pipeline = getattr(self, "enhancement", None)
            _retention_gap = getattr(self, "retention_degraded_gap", None)
            if _retention_gap:
                _gap_ledger = self._ledger_for_event(event_id)
                if _gap_ledger is not None:
                    self.record_gap(event_id, _gap_ledger,
                                    kind="material_retention_degraded",
                                    detail={"reason": str(_retention_gap)})

            cached = (None if pipeline is not None and pipeline.enabled
                      else self._habituation_hit(event, frames, facts))
            if cached is not None:
                if isinstance(cached, dict):
                    _cached_text = cached.get("text") or ""
                    _cached_full = cached.get("model_full_text") or ""
                else:
                    _cached_text = cached if isinstance(cached, str) else str(cached)
                    _cached_full = getattr(cached, "model_full_text", "") or ""
                self._persist_description(
                    store, event_id, item, _cached_text, frames, facts,
                    source="pattern",
                    extra_payload={"habituation_hit": True},
                    model_text=_cached_full,
                    model_text_from_habituation=bool(_cached_full))
                return

            observations = self._observations_of(store, event_id)
            latest_frame = frames[-1] if frames else None
            (boxes_px, box_labels, box_confidences,
             box_source, _frame_match, _box_kind) = _boxes_for_handoff(
                item, observations, latest_frame, event)
            _match_status = _match_status_of(_frame_match, boxes_px, observations)
            _attach_boxes_to_records(
                item, boxes_px, box_labels, box_confidences, box_source,
                latest_frame, match_status=_match_status,
                match_info=_frame_match, box_kind=_box_kind)

            budget = self._effective_budget()
            self.l1_budget = budget
            (_handoff_frames_list, _handoff_records,
             _handoff_report) = _handoff_material(
                item, frames, facts, budget, event_id, event)
            _ledger = item.get("selection_ledger")
            if _ledger is None:
                _ledger = SelectionLedger()
                item["selection_ledger"] = _ledger
            if _handoff_report is not None:
                self._ledger_append(
                    event_id, _ledger,
                    stage=item.get("stage", "onset"),
                    report=_handoff_report, kept_frames=_handoff_records)
                _dropped_now = _handoff_report.get("dropped") or ()
                if _dropped_now:
                    _ledger.budget_gaps += 1
                    self.record_gap(
                        event_id, _ledger, kind="budget_insufficient",
                        detail={"dropped": len(_dropped_now),
                                "budget": _handoff_report.get("budget")})

            handoff = build_l1_handoff(
                event_id=event_id, camera_id=event["camera_id"],
                run_id=event["run_id"], config_version=self.config_version,
                frames=_handoff_frames_list,
                frame_records=_handoff_records,
                missing_frames=item.get("missing_frames") or (),
                observed_at=item.get("observed_at"),
                stage=item.get("stage", "onset"),
                observations=observations,
                object_facts=facts,
                boxes_px=boxes_px,
                labels=box_labels,
                confidences=box_confidences,
                priority=item.get("priority") or 0,
                budget=budget,
                evidence_refs=item.get("evidence_refs") or ())

            l4_result = l2_summary = l3_text = model_output = None
            self._last_l3_cost = None
            self._last_layer_timings = None
            self._last_l3_fingerprint = None
            self._last_l3_reuse = None
            self._last_gap_note = None
            if handoff is not None and pipeline is not None and pipeline.enabled:
                self._l3_event_ledger = item.get("selection_ledger")
                self._l3_event_id = event_id
                try:
                    (l4_result, l2_summary, l3_text,
                     model_output) = self._run_layers(
                        store, event, event_id, item, handoff, prompt)
                finally:
                    self._l3_event_ledger = None
                    self._l3_event_id = None

            if l3_text is None:
                from .l1_material import render_coverage_prompt_note
                _send_limit = max(
                    1, int(getattr(self.l1_budget, "max_frames", 3) or 3))
                _call_frames_raw = (handoff.frames if handoff is not None else frames)
                _upstream_records = list(getattr(handoff, "frame_records", ()) or ())
                if len(_upstream_records) != len(_call_frames_raw):
                    _upstream_records = [FrameFact(frame) for frame in _call_frames_raw]
                _ledger_ref = (item.get("selection_ledger")
                               if isinstance(item, dict) else None)
                _cov_pkg = None
                if (getattr(self.l1_budget, "coverage_compaction", False)
                        and len(_upstream_records) >= 2):
                    _cov_pkg = self._apply_coverage_compaction(
                        _upstream_records, ledger=_ledger_ref, event_id=event_id)
                if _cov_pkg is not None:
                    _sent_records = list(_cov_pkg["panorama_records"])
                    _crop_specs = list(_cov_pkg["crop_entries"])
                    call_frames = ([r.frame for r in _sent_records]
                                   + [c["image"] for c in _crop_specs])
                    _cov_note = render_coverage_prompt_note(_cov_pkg)
                    if _cov_note:
                        prompt = prompt + " " + _cov_note
                else:
                    call_frames = list(_call_frames_raw)[-_send_limit:]
                    _sent_records = list(_upstream_records)
                    if len(_sent_records) != len(call_frames):
                        _sent_records = [FrameFact(frame) for frame in call_frames]
                    _crop_specs = ()
                _gap_note = _render_gaps_for_prompt(_ledger_ref)
                if _gap_note:
                    prompt = prompt + _gap_note
                    self._last_gap_note = _gap_note
                if _cov_pkg is not None:
                    self._last_l3_cost = _estimate_call_cost(
                        prompt, call_frames, self.model_ref,
                        crops=len(_crop_specs),
                        saved_frames=_cov_pkg["skipped_static_frames"],
                        compacted=True)
                else:
                    self._last_l3_cost = _estimate_call_cost(
                        prompt, call_frames, self.model_ref)
                self._last_request_manifest = build_request_manifest(
                    _sent_records, _crop_specs,
                    upstream_records=_upstream_records)
                started = time.monotonic()
                model_output = self._call_model_once(
                    prompt, call_frames,
                    frames_meta=self._last_request_manifest["images"])
                self._last_layer_timings = {
                    "l3": round((time.monotonic() - started) * 1000.0, 1)}
                l3_text = self._extract_text(model_output)
                if not l3_text:
                    raise ValueError("empty_description")
                self._last_model_output = model_output
                self._last_model_output_event = event_id

            text = l3_text
            structured = None
            structured_problems = []
            attention = None
            if policy_meta is not None and self._last_l3_reuse is None:
                from .semantic_policy import enforce as _enforce, parse_output as _parse_policy
                from .understanding_extra import extract_people
                parsed = _parse_policy(text)
                structured_problems = list(parsed["problems"])
                if not structured_problems and parsed["description"]:
                    objects_text = parsed.get("objects_text") or parsed["description"]
                    people_text = (parsed.get("people_text")
                                   or parsed.get("people_source") or "")
                    count, postures = extract_people(people_text)
                    structured = {
                        "description": parsed["description"],
                        "people_count": count,
                        "postures": postures,
                        "posture": (postures[0] if len(postures) == 1
                                    and count == 1 else None),
                        "relations": parsed["relations"],
                        "objects_text": objects_text,
                        "people_source": parsed.get("people_source"),
                    }
                    guarded = _enforce(
                        parsed, structured, (policy_meta or {}).get("role"))
                    attention = {
                        "attend": guarded["attend"],
                        "level": guarded["level"],
                        "category": guarded["category"],
                        "basis": guarded["basis"],
                        "unknown": guarded["unknown"],
                        "enforced_by": guarded.get("enforced_by") or [],
                    }
                    text = parsed["description"]
            elif self.structured_prompt and self._last_l3_reuse is None:
                from .understanding_extra import parse as _parse_extra
                candidate, structured_problems = _parse_extra(text)
                if not structured_problems and candidate.get("description"):
                    structured = candidate
                    text = candidate["description"]

            item["final_request"] = self._last_request_manifest
            effective_ref = self.model_ref
            if isinstance(model_output, dict) and model_output.get("model_ref"):
                effective_ref = model_output["model_ref"]

            _gap_note_for_block = getattr(self, "_last_gap_note", None)
            _model_text_guard = self._extract_text(model_output)
            _guard_source_terms = (GAP_BASIS_MODEL_FULL if _model_text_guard else None)
            if not _model_text_guard:
                _model_text_guard = l3_text or ""
                _guard_source_terms = (GAP_BASIS_L3_TEXT if _model_text_guard else None)
            _guard_basis_terms = _gap_guard_basis(
                _model_text_guard, text, source=_guard_source_terms,
                gap_note=_gap_note_for_block)
            text, _blocked_terms = _guard_under_gap(
                text, _gap_note_for_block, model_text=_model_text_guard)

            _payload_terms = {
                "frame_count": len(frames),
                "object_facts": list(facts),
                "stage": item.get("stage", "onset"),
                **_selection_payload(item, frames),
                "covers_close": bool(item.get("merged_close")),
                "missing_frames": list(item.get("missing_frames") or ()),
                "kind": self.classify_text(text),
                "gap_blocked_terms": list(_blocked_terms),
                **_guard_basis_terms,
                **(_bounded_model_text(_model_text_guard) or {}),
                "structured": structured,
                "structured_problems": list(structured_problems),
                "attention": attention,
                "habituation_hit": bool(self._last_l3_reuse),
                "l3_material_fingerprint": self._last_l3_fingerprint,
                "l3_reuse": self._last_l3_reuse,
                "layers": self._layer_payload(handoff, l2_summary),
                "policy": ({"role": policy_meta.get("role"),
                            "policy_version": policy_meta.get("policy_version"),
                            "memories": policy_meta.get("memories")}
                           if policy_meta else None),
            }

            def _build(write_version):
                return {
                    "description_id": "desc:%s:v%d" % (event_id, write_version),
                    "source": ("pattern" if self._last_l3_reuse else "vlm"),
                    "text": text,
                    "evidence_refs": item["evidence_refs"],
                    "model_ref": effective_ref,
                    "fingerprint": self._fingerprint(text),
                    "payload": _payload_terms,
                }

            version = self._append_description_version(store, event_id, _build)
            if version is None:
                raise DescriptionVersionConflict(
                    "event %s: 描述版本回调没有产出写入内容" % (event_id,))
            self._publish_description(event_id, version)
            self._notify_attention(
                store, event, event_id, "desc:%s:v%d" % (event_id, version),
                text, attention)
            store.record_understanding_attempt(
                "att:%s:%d" % (event_id, int(time.time() * 1000)),
                event_id, "ok", model_ref=effective_ref)
            if l4_result is not None:
                self._publish_l4(store, event, event_id, l4_result, l2_summary)
            self._link_continuity(event_id, store=store)
        except Exception as exc:
            try:
                _fail_ledger = self._ledger_for_event(event_id)
                if _fail_ledger is not None:
                    self.record_gap(
                        event_id, _fail_ledger,
                        kind="l3_" + type(exc).__name__.lower(),
                        detail={"error": type(exc).__name__,
                                "detail": _failure_detail(exc)})
                    self._persist_ledger_now(event_id)
            except Exception:  # noqa: BLE001
                pass
            self._record_attempt(event_id, "failed", _failure_detail(exc))
            raise
        finally:
            store.close()

    def _habituation_hit(self, event, frames, facts):
        """查习惯化缓存；命中返回 _HabituationText，未命中返回 None。"""
        cache = getattr(self, "habituation", None)
        if cache is None or not frames:
            return None
        try:
            from .p4_habituation import (motion_grid_signature, pattern_key,
                                         scene_baseline_hash)
            baseline = scene_baseline_hash(frames[-1])
            grid = motion_grid_signature([])
            classes = tuple(str(item).split("×")[0]
                            for item in facts if isinstance(item, str))
            key = pattern_key(camera_id=event["camera_id"],
                              baseline_hash=baseline,
                              grid_signature=grid, classes=classes,
                              model_ref=self.model_ref)
            if key is None:
                return None
            hit = cache.get(key)
            if not hit:
                return None
            from .experience import can_reuse, fact_signature, record_reuse
            if not (hit or {}).get("fact_signature"):
                with self._lock:
                    self._stats["experience_rejected"] = (
                        self._stats.get("experience_rejected", 0) + 1)
                return None
            current = fact_signature(None, facts)
            if not can_reuse(hit, signature=current):
                with self._lock:
                    self._stats["experience_rejected"] = (
                        self._stats.get("experience_rejected", 0) + 1)
                return None
            record_reuse(hit)
            with self._lock:
                self._stats["experience_hits"] = (
                    self._stats.get("experience_hits", 0) + 1)
            text = _HabituationText(hit["text"])
            text.model_full_text = hit.get("model_full_text") or ""
            text.model_full_text_truncated = bool(
                hit.get("model_full_text_truncated"))
            text.model_full_text_chars = hit.get("model_full_text_chars")
            return text
        except Exception:  # noqa: BLE001
            return None

    def _continuity_text_judge(self, prompt):
        """用当前理解模型做一次纯文字复核；不支持时返回 None。"""
        provider = self.provider
        fn = getattr(provider, "judge_text", None) if provider is not None else None
        if not callable(fn):
            return None
        try:
            return fn(prompt)
        except Exception:  # noqa: BLE001
            return None

    def _link_continuity(self, event_id, store=None):
        """描述落库后判断与上一条事件是否同一连续事件（失败不影响描述）。"""
        mode = str(getattr(self, "merge_mode", "auto") or "auto").strip().lower()
        if mode == "off" or not getattr(self, "continuity_enabled", True):
            return None
        from .l4_continuity import episode_of, link_event, next_event_id

        text_judge = self._continuity_text_judge if mode == "auto" else None

        def _run(target):
            result = link_event(target, event_id,
                                text_judge=text_judge, mode=mode)
            try:
                nxt = next_event_id(target, event_id)
                if nxt is not None and episode_of(target, nxt) is None:
                    link_event(target, nxt,
                               text_judge=text_judge, mode=mode)
            except Exception:  # noqa: BLE001
                pass
            return result

        if store is not None:
            try:
                episode = _run(store)
            except Exception:  # noqa: BLE001
                episode = None
        else:
            episode = self._with_store(_run, default=None)
        if isinstance(episode, dict) and episode.get("judge") != "pending":
            with self._lock:
                key = ("continuity_same" if episode.get("same_as_prev")
                       else "continuity_new")
                self._stats[key] = self._stats.get(key, 0) + 1
            bus = getattr(self, "bus", None)
            if bus is not None:
                try:
                    bus.publish("event_updated", event_id=event_id,
                                episode=dict(episode))
                except Exception:  # noqa: BLE001
                    pass
        return episode

    def _same_event_model_text(self, event_id):
        try:
            if getattr(self, "_last_model_output_event", None) != event_id:
                return ""
            return self._extract_text(getattr(self, "_last_model_output", None))
        except Exception:  # noqa: BLE001
            return ""

    def _append_description_version(self, store, event_id, build, *, attempts=None):
        """在写事务内原子取 MAX(version)+1 并落库描述版本。"""
        limit = (VERSION_CONFLICT_RETRIES if attempts is None
                 else max(1, int(attempts)))

        def _write(version):
            spec = build(version)
            if spec is None:
                return None
            description_id = (spec.get("description_id")
                              or "desc:%s:v%d" % (event_id, version))
            written = store.add_description(
                description_id, event_id, version, spec["source"],
                spec["text"], spec.get("uncertainty") or "low",
                evidence_refs=spec.get("evidence_refs") or (),
                model_ref=spec.get("model_ref") or self.model_ref,
                fingerprint=(spec.get("fingerprint")
                             or self._fingerprint(spec["text"])),
                t_created=time.time(),
                payload=_anchor_payload(store, event_id,
                                        spec.get("payload")),
                commit=False)
            if not written:
                return None
            with self._lock:
                self._stats["ok"] += 1
                if spec["source"] == "pattern":
                    self._stats["habituation_hits"] = (
                        self._stats.get("habituation_hits", 0) + 1)
            return version

        if store.conn.in_transaction:
            version = _next_description_version(store, event_id)
            if _write(version) is not None:
                return version
            with self._lock:
                self._stats["description_version_conflicts_unresolved"] = (
                    self._stats.get("description_version_conflicts_unresolved", 0) + 1)
            raise DescriptionVersionConflict(
                "event %s: 已在外层事务内，v%d 撞 (event, version) 唯一键"
                % (event_id, version))

        for _attempt in range(limit):
            try:
                store.conn.execute("BEGIN IMMEDIATE")
            except BaseException:
                if store.conn.in_transaction:
                    store.conn.rollback()
                raise
            try:
                version = _next_description_version(store, event_id)
                if _write(version) is not None:
                    store.conn.commit()
                    return version
            except BaseException:
                if store.conn.in_transaction:
                    store.conn.rollback()
                raise
            store.conn.rollback()
            with self._lock:
                self._stats["description_version_conflicts"] = (
                    self._stats.get("description_version_conflicts", 0) + 1)
        with self._lock:
            self._stats["description_version_conflicts_unresolved"] = (
                self._stats.get("description_version_conflicts_unresolved", 0) + 1)
        raise DescriptionVersionConflict(
            "event %s: 连续 %d 次取号仍撞 (event, version) 唯一键"
            % (event_id, limit))

    def _persist_description(self, store, event_id, item, text, frames, facts,
                             *, source="vlm", extra_payload=None,
                             model_text=None, model_text_from_habituation=False):
        """写入一条描述版本（习惯化复用 / 早退通用落库入口）。"""
        payload = {
            "frame_count": len(frames),
            "object_facts": list(facts),
            "stage": item.get("stage", "onset"),
            "kind": self.classify_text(text),
        }
        _ledger = item.get("selection_ledger") if isinstance(item, dict) else None
        if _ledger is not None:
            try:
                payload["selection"] = _ledger.as_dict()
            except Exception:  # noqa: BLE001
                payload["selection"] = {"error": "ledger_serialize_failed"}
        _source_frames = serialize_source_frames(
            item.get("frame_facts") if isinstance(item, dict) else None,
            item.get("source_frames") if isinstance(item, dict) else None)
        if _source_frames is not None:
            payload["source_frames"] = _source_frames
        if extra_payload:
            payload.update(extra_payload)

        _gap_note_pd = getattr(self, "_last_gap_note", None)
        if not _gap_note_pd:
            _gap_note_pd = _render_gaps_for_prompt(
                item.get("selection_ledger") if isinstance(item, dict) else None)

        _model_text_pd = model_text if isinstance(model_text, str) else ""
        _guard_source_pd = None
        _full_text_source = None
        if _model_text_pd.strip():
            _guard_source_pd = GAP_BASIS_MODEL_FULL
            _full_text_source = ("habituation_entry"
                                 if model_text_from_habituation else "caller")
        else:
            _model_text_pd = self._same_event_model_text(event_id)
            if _model_text_pd:
                _guard_source_pd = GAP_BASIS_MODEL_FULL
                _full_text_source = "same_event"
        payload.update(_gap_guard_basis(
            _model_text_pd, text, source=_guard_source_pd, gap_note=_gap_note_pd))
        if _full_text_source:
            payload["model_full_text_source"] = _full_text_source
        _bounded_full_pd = _bounded_model_text(_model_text_pd)
        if _bounded_full_pd:
            payload.update(_bounded_full_pd)
        text, _blocked_pd = _guard_under_gap(
            text, _gap_note_pd, model_text=_model_text_pd)
        payload["gap_blocked_terms"] = list(_blocked_pd)
        if _blocked_pd:
            payload["kind"] = self.classify_text(text)

        def _build(write_version):
            return {
                "description_id": "desc:%s:v%d" % (event_id, write_version),
                "source": source,
                "text": text,
                "evidence_refs": item.get("evidence_refs") or (),
                "model_ref": self.model_ref,
                "fingerprint": self._fingerprint(text),
                "payload": payload,
            }

        version = self._append_description_version(store, event_id, _build)
        if version is None:
            raise DescriptionVersionConflict(
                "event %s: 描述版本回调没有产出写入内容" % (event_id,))
        self._publish_description(event_id, version)

    def _observations_of(self, store, event_id):
        try:
            rows = [dict(row) for row in store.conn.execute(
                "SELECT o.object_ref, o.time_kind, o.payload,"
                " o.frame_id, o.observed_at, o.camera_id, o.run_id, o.kind"
                " FROM event_observations eo"
                " JOIN observations o ON o.observation_id=eo.observation_id"
                " WHERE eo.event_id=?", (event_id,))]
            return [_with_observation_frame_id(row) for row in rows]
        except Exception:  # noqa: BLE001
            return []

    def _call_model_once(self, prompt, frames, frames_meta=None):
        try:
            result = self.provider.understand_frames(
                prompt, list(frames),
                list(frames_meta) if frames_meta else None)
        except TypeError:
            raise ValueError("provider_frame_contract_mismatch") from None
        if isinstance(result, dict) and result.get("error"):
            raise ValueError("provider_error:%s" % (result["error"],))
        return result

    # ---- 通知与发布 ----

    def _notify_attention(self, store, event, event_id, description_id,
                          text, attention):
        if not isinstance(attention, dict) or not attention.get("attend"):
            return False
        level = attention.get("level")
        word = self._ATTENTION_WORDS.get(level)
        if word is None:
            return False
        try:
            camera_id = event["camera_id"]
        except (IndexError, KeyError, TypeError):
            camera_id = None
        quiet = False
        quiet_for = getattr(self, "attention_quiet", None)
        if callable(quiet_for):
            try:
                quiet = bool(quiet_for(camera_id))
            except Exception:  # noqa: BLE001
                quiet = False
        category = attention.get("category") or ""
        payload = {"source": "understanding", "attention": attention,
                   "description_id": description_id}
        if self._publish_gated():
            payload.update({"quiet": True,
                            "quiet_reason": "publish_gated",
                            "publish_gated": True})
        elif quiet:
            payload.update({"quiet": True, "quiet_reason": "rules_only"})
        try:
            return store.add_notification(
                "attention:%s:%s" % (event_id, level), event_id,
                "semantic_update",
                "模型建议关注（%s%s）：%s（未核实，请查看证据）" % (
                    word, ("·" + category) if category else "",
                    str(text)[:120]),
                dedupe_key="attention:%s" % (level,),
                t_event=event["t_start"], created_at=time.time(),
                payload=payload)
        except Exception:  # noqa: BLE001
            with self._lock:
                self._stats["attention_notify_error"] = (
                    self._stats.get("attention_notify_error", 0) + 1)
            return False

    def _publish_description(self, event_id, version):
        bus = getattr(self, "bus", None)
        if bus is None:
            return
        try:
            bus.publish("description_added", event_id=event_id, version=version)
        except Exception:  # noqa: BLE001
            pass

    def _publish_gated(self):
        """集中判定 L4 是否被收益裁决挡在正式发布之外。"""
        pipeline = getattr(self, "enhancement", None)
        return bool(getattr(pipeline, "publish_gated", False))

    def _publish_l4(self, store, event, event_id, result, summary):
        """把 L4 最终记录写入描述版本并经通知与总线发布。"""
        text = result.text
        _gap_note_l4 = getattr(self, "_last_gap_note", None)
        _model_text_l4 = self._same_event_model_text(event_id)
        if _model_text_l4:
            _guard_source_l4 = GAP_BASIS_MODEL_FULL
        else:
            _l3_layer = (result.layers.get("l3")
                         if isinstance(result.layers, dict) else None)
            _model_text_l4 = (
                _l3_layer.get("text") if isinstance(_l3_layer, dict) else "")
            if not isinstance(_model_text_l4, str):
                _model_text_l4 = ""
            _guard_source_l4 = (GAP_BASIS_L3_TEXT if _model_text_l4.strip()
                                else GAP_BASIS_NO_MODEL_TEXT)
        _l4_judged = bool(_model_text_l4.strip())
        _guard_basis_l4 = _gap_guard_basis(
            _model_text_l4, text, source=_guard_source_l4, gap_note=_gap_note_l4)
        if _l4_judged:
            text, _blocked_l4 = _guard_under_gap(
                text, _gap_note_l4, model_text=_model_text_l4)
        else:
            _blocked_l4 = []

        layers = dict(result.layers or {})
        if isinstance(getattr(self, "_last_l3_cost", None), dict):
            layers.setdefault("l3", dict(self._last_l3_cost))
        if getattr(self, "_last_layer_timings", None):
            layers.setdefault("timings_ms", dict(self._last_layer_timings))
        l1 = result.layers.get("l1") if isinstance(result.layers, dict) else None
        frame_count = l1.get("frames") if isinstance(l1, dict) else None

        _l4_payload = {
            "kind": self.classify_text(text),
            "stage": "final",
            "gap_blocked_terms": list(_blocked_l4),
            **_guard_basis_l4,
            "judged": _l4_judged,
            "layer": "l4",
            "frame_count": frame_count,
            "summary": result.summary,
            "fusion_status": result.status,
            "fusion_version_id": result.version_id,
            "evidence_refs": list(result.evidence_refs),
            "recording_refs": list(result.recording_refs),
            "l3_reuse": self._last_l3_reuse,
            "l3_material_fingerprint": self._last_l3_fingerprint,
            "layers": layers,
            "evaluation_only": bool(result.evaluation_only),
            "publish_gated": self._publish_gated(),
        }

        def _build(write_version):
            return {
                "description_id": "desc:%s:v%d" % (event_id, write_version),
                "source": ("pattern" if self._last_l3_reuse else "vlm"),
                "text": text,
                "evidence_refs": result.evidence_refs,
                "model_ref": "local-fusion",
                "fingerprint": self._fingerprint(text),
                "payload": _l4_payload,
            }

        version = self._append_description_version(store, event_id, _build)
        if version is None:
            raise DescriptionVersionConflict(
                "event %s: L4 描述版本回调没有产出写入内容" % (event_id,))
        self._publish_description(event_id, version)
        with self._lock:
            self._stats["l4_published"] = self._stats.get("l4_published", 0) + 1

        quiet = self._camera_is_quiet(event)
        payload = {
            "source": "l4",
            "layer": "l4",
            "description_id": "desc:%s:v%d" % (event_id, version),
            "fusion_version_id": result.version_id,
            "fusion_status": result.status,
            "summary": result.summary,
            "evidence_refs": list(result.evidence_refs),
            "recording_refs": list(result.recording_refs),
            "layers": layers,
            "evaluation_only": bool(result.evaluation_only),
        }
        if self._publish_gated():
            payload.update({"quiet": True,
                            "quiet_reason": "publish_gated",
                            "publish_gated": True})
        elif quiet:
            payload.update({"quiet": True, "quiet_reason": "rules_only"})
        try:
            store.add_notification(
                "l4:%s" % (event_id,), event_id, "semantic_update", text,
                dedupe_key="l4", t_event=event["t_start"],
                created_at=time.time(), payload=payload)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._stats["l4_notify_error"] = (
                    self._stats.get("l4_notify_error", 0) + 1)
                self._stats["last_error"] = "l4_notify:" + type(exc).__name__

        bus = getattr(self, "bus", None)
        if bus is not None:
            try:
                from .convergence_notify import build_l4_content
                content = build_l4_content(
                    summary=result.summary,
                    fusion_status=result.status,
                    fusion_version_id=result.version_id,
                    evidence_refs=result.evidence_refs,
                    recording_refs=result.recording_refs,
                    layers=layers,
                    evaluation_only=bool(result.evaluation_only),
                    text=text,
                    publish_gated=self._publish_gated())
                bus.publish("l4_ready", event_id=event_id,
                            version=version, **content)
            except Exception:  # noqa: BLE001
                pass

    def _camera_is_quiet(self, event):
        quiet_for = getattr(self, "attention_quiet", None)
        if not callable(quiet_for):
            return False
        try:
            camera_id = event["camera_id"]
        except (IndexError, KeyError, TypeError):
            camera_id = None
        if camera_id is None:
            return False
        try:
            return bool(quiet_for(camera_id))
        except Exception:  # noqa: BLE001
            return False

    # ---- 工具方法与生命周期 ----

    def _fit_crop(self, image):
        limit = int(getattr(self.l1_budget, "crop_max_side", 0) or 0)
        try:
            height, width = image.shape[:2]
        except (AttributeError, ValueError):
            return image
        if limit <= 0 or max(height, width) <= limit:
            return image
        try:
            import cv2
            scale = float(limit) / max(height, width)
            return cv2.resize(
                image,
                (max(1, int(width * scale)), max(1, int(height * scale))),
                interpolation=cv2.INTER_AREA)
        except Exception:  # noqa: BLE001
            return image

    def _record_attempt(self, event_id, outcome, detail=None):
        shared = getattr(self, "store", None)
        if shared is not None:
            try:
                shared.record_understanding_attempt(
                    "att:%s:%s" % (event_id, outcome), event_id, outcome,
                    detail=detail, model_ref=self.model_ref)
                return
            except Exception:  # noqa: BLE001
                pass
        self._with_store(
            lambda store: store.record_understanding_attempt(
                "att:%s:%s" % (event_id, outcome), event_id, outcome,
                detail=detail, model_ref=self.model_ref),
            default=None)

    _build_frame_facts = staticmethod(build_frame_facts)
    _select_frame_facts = staticmethod(select_frame_facts)
    _select_frames = staticmethod(select_frames)
    _merge_frames = staticmethod(merge_frames)

    @classmethod
    def _uncertainty_field(cls, text):
        if not isinstance(text, str):
            return None
        match = cls._UNCERTAINTY_FIELD.search(text)
        return None if match is None else match.group(1).strip()

    @classmethod
    def _description_field(cls, text):
        if not isinstance(text, str):
            return None
        for line in text.splitlines():
            stripped = line.strip()
            for match in cls._DESCRIPTION_FIELD.finditer(stripped):
                head = stripped[:match.start()]
                if (not head or all(ch in cls._LABEL_LEAD for ch in head)
                        or cls._LABEL_ANNOTATION.match(head.strip())):
                    return match.group(1).strip()
        return None

    @classmethod
    def _is_negated_uncertainty(cls, value):
        if value is None:
            return False
        return value.strip().strip(cls._TRAILING_PUNCT) in cls._NEGATED_VALUES

    @classmethod
    def classify_text(cls, text):
        """把描述保守分级为 observation / inference / unknown。"""
        if not isinstance(text, str) or not text.strip():
            return "unknown"
        field = cls._uncertainty_field(text)
        description = cls._description_field(text)
        if field is None and description is None:
            body = text
        else:
            if field is not None and not cls._is_negated_uncertainty(field):
                return "unknown"
            body = description or ""
        if any(marker in body for marker in cls._UNKNOWN_MARKERS):
            return "unknown"
        if any(marker in body for marker in cls._INFERENCE_MARKERS):
            return "inference"
        return "observation"

    @staticmethod
    def _extract_text(result):
        if isinstance(result, str):
            return result.strip()
        if isinstance(result, dict):
            for key in ("text", "description", "content"):
                value = result.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    @staticmethod
    def _fingerprint(text):
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]

    def close(self, timeout_s=5.0, *, drain_timeout_s=None):
        """停止理解线程，停机前保全未落地账目并记录遗留任务缺口。"""
        if drain_timeout_s is not None and float(drain_timeout_s) > 0:
            self.wait_idle(timeout=float(drain_timeout_s), poll=0.05)
        self.stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None

        abandoned = []
        while True:
            item = self._queue.get(timeout=0)
            if item is None:
                break
            abandoned.append(item)

        with self._pending_lock:
            abandoned.extend(self._deferred.values())
            self._deferred.clear()
            self._pending.clear()
            _abandoned_events = {}
            for _item in abandoned:
                _eid = _item.get("event_id") if isinstance(_item, dict) else None
                if _eid:
                    _abandoned_events[_eid] = _abandoned_events.get(_eid, 0) + 1
            _pending_gaps = [
                (_eid, self._event_ledgers[_eid], _count)
                for _eid, _count in _abandoned_events.items()
                if _eid in self._event_ledgers
            ]
            _leftover = list(self._event_ledgers.items())

        for _eid, _ledger, _count in _pending_gaps:
            self.record_gap(_eid, _ledger, kind="abandoned_on_stop",
                            detail={"items": _count})

        _stop_failed = 0
        for _event_id, _ledger in _leftover:
            if not self._persist_ledger_snapshot(_event_id, _ledger):
                _stop_failed += 1
                try:
                    self._mark_ledger_damage(
                        _event_id, _ledger,
                        reason="ledger_persist_failed_on_stop")
                except Exception:  # noqa: BLE001
                    pass
        if _stop_failed:
            with self._lock:
                self._stats["ledger_persist_dropped"] = (
                    self._stats.get("ledger_persist_dropped", 0) + _stop_failed)

        with self._pending_lock:
            self._ledger_refs.clear()
            self._event_ledgers.clear()
            self._ledger_gen.clear()
            self._ledger_persist_failures.clear()

        if abandoned:
            with self._lock:
                self._stats["abandoned"] = (
                    self._stats.get("abandoned", 0) + len(abandoned))
                self._stats["last_error"] = "abandoned_on_stop"
        return abandoned

    def status(self):
        with self._lock:
            stats = dict(self._stats, queued=self._queue.qsize(),
                         running=bool(self._thread and self._thread.is_alive()))
        with self._pending_lock:
            stats["deferred"] = len(self._deferred)
        try:
            from .cloud_errors import classify
            stats["cloud_error"] = classify(stats.get("last_error"))
        except Exception:  # noqa: BLE001
            stats["cloud_error"] = None
        return stats
