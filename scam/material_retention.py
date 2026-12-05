"""material_retention.py —— 磁盘侧有界材料保留（线 C2）。

目标：源帧、裁图、请求图、临时库这些**磁盘材料**和内存一样有上限；超限时
**先保全再淘汰**，被淘汰的材料在事件账目上留痕（事件 payload 的
material_evicted 段，以及与 SelectionLedger.gaps 同形的缺口记录），停止后
可以从库里恢复已保全的部分。

为什么不做成"材料账"：事件库（EventStore）已经是材料归属与损失记录的权威
来源。本模块只生产要并入 events.payload / description_versions.payload 的
字段，不建表、不维护第二套计数——否则两套账迟早对不上。

边界（**有界保留，不保证零遗漏**）：
- 只淘汰调用方交给它的材料条目（entries）；根目录下没登记的其它文件不在
  本模块的处置范围内，但会出现在 scan() 的物理用量里，超限时以
  unmanaged_usage_over_limit 如实暴露；
- 保全回调失败的那一条**绝不删除**，计入 failures /
  retained_before_evict_failed，并让 stats()["degraded"] 为 True；
- 淘汰按最旧优先逐条判定，不保证"删到刚好等于上限"；到不了目标（没有可
  淘汰材料 / 全是受保护材料）时记 cannot_reach_target，不假装已经收敛；
- 本模块不调用任何模型、不读图像内容、不判断语义价值。

降级必须暴露：stats() 的 degraded / degrade_reasons 列出所有降级情形
（没配上限、保全失败、删除失败、有材料无法归属事件、淘汰后仍超限、账目明细
被截断）。

清单（接线方按这些字段名读，不要另起）：
  events.payload["material_evicted"] = 逐事件淘汰记录
      （见 merge_eviction_payload 产出的段结构）
  events.payload["material_retention_stats"] = stats() 快照（停机恢复口径）
  缺口记录 kind = "material_evicted" / "material_evict_persist_failed"，
  形状与 scam/l1_material.SelectionLedger.gaps 一致（kind/round/at/detail）。
"""

from __future__ import annotations

import os
import threading
import time

#: 计划 / payload 的身份标（接线方按此读）。
ENTITY = "scam.material-retention/v1"

#: 事件 payload 里的段名：逐事件淘汰记录（复用既有 events.payload，
#: 不新建材料账表）。
MATERIAL_EVICTED = "material_evicted"

#: 事件 payload 里的段名：根目录保留统计快照（停机后恢复的口径）。
MATERIAL_STATS = "material_retention_stats"

#: 缺口类型：与 l1_material.SelectionLedger.gaps 同形，可直接并入事件
#: 作用域账目（kind/round/at/detail）。
GAP_KIND_EVICTED = "material_evicted"
GAP_KIND_PERSIST_FAILED = "material_evict_persist_failed"

#: 单份 payload 里保留的淘汰明细上限（明细有界，累计量单调不丢）。
MAX_EVICTION_RECORDS = 64

#: plan 里受保护/问题/缺失明细的条数上限（plan 自身不得无界）。
MAX_PLAN_DETAIL = 256

#: stats()["recent_evictions"] 保留的最近淘汰条数。
MAX_RECENT_EVICTIONS = 32

#: 受保护条目的原因码（不是"可删"）。
PROTECT_PINNED = "pinned"
PROTECT_OPEN_EVENT = "open_event"
PROTECT_NO_SCOPE = "no_event_scope"


def _int(value, default=0):
    """宽松整数转换：坏值按 default，不抛（统计不能因一条坏数据中断）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _limit(value, name):
    """上限归一化：None 表示不限；负数/非法值直接拒绝（不静默当成不限）。"""
    if value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("%s 必须是整数或 None: %r" % (name, value)) from exc
    if number < 0:
        raise ValueError("%s 不得为负: %r" % (name, value))
    return number


class MaterialRetention:
    """磁盘材料的有界保留：scan 统计 → plan 出候选 → apply 先保全再淘汰。

    调用顺序固定：先 scan() 拿到当前用量，再用 plan(entries) 得到"最旧优先"
    的淘汰候选，最后 apply(plan, persist_cb=...) 落库后再删。
    persist_cb(event_id, info) 必须成功（不抛异常、且不返回 False），该条
    才会被删除；这是"先保全再淘汰"的唯一执行点。
    """

    def __init__(self, root, *, max_bytes=None, max_files=None,
                 high_watermark=0.9):
        text = str(root or "").strip()
        if not text:
            raise ValueError("材料根目录不能为空")
        self.root = os.path.abspath(text)
        self.max_bytes = _limit(max_bytes, "max_bytes")
        self.max_files = _limit(max_files, "max_files")
        watermark = _float(high_watermark, -1.0)
        if not 0.0 < watermark <= 1.0:
            raise ValueError("high_watermark 必须落在 (0, 1]: %r"
                             % (high_watermark,))
        self.high_watermark = watermark
        self._lock = threading.RLock()
        self._usage = None
        self._managed = None
        self._evicted_bytes = 0
        self._evicted_files = 0
        self._persist_failures = 0
        self._delete_failures = 0
        self._unscoped = 0
        self._recent = []
        self._records_truncated = False

    # ---- 路径处理（拒绝根目录之外的目标） ----

    def _absolute(self, raw):
        text = str(raw or "").strip()
        if not text:
            return None
        if os.path.isabs(text):
            return os.path.abspath(text)
        parts = text.replace(os.sep, "/").split("/")
        return os.path.abspath(os.path.join(self.root, *parts))

    def _inside(self, full):
        """目标必须落在根目录之内（按 realpath 判，符号链接不得越界）。"""
        if not full:
            return False
        root = os.path.realpath(self.root)
        target = os.path.realpath(full)
        try:
            if os.path.commonpath([root, target]) != root:
                return False
        except ValueError:                 # 跨盘符无法比较
            return False
        return target != root

    def _relative(self, full):
        if not full:
            return ""
        try:
            return os.path.relpath(full, self.root).replace(os.sep, "/")
        except ValueError:
            return str(full)

    # ---- 1. 统计 ----

    def scan(self):
        """统计根目录下真实文件用量（不跟随符号链接，读不了的文件跳过）。"""
        total_bytes = 0
        total_files = 0
        for base, dirs, names in os.walk(self.root, followlinks=False):
            dirs[:] = [name for name in dirs
                       if not os.path.islink(os.path.join(base, name))]
            for name in names:
                full = os.path.join(base, name)
                try:
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    total_bytes += int(os.path.getsize(full))
                    total_files += 1
                except OSError:
                    continue
        usage = {"bytes": total_bytes, "files": total_files,
                 "root": self.root, "at": time.time()}
        with self._lock:
            self._usage = dict(usage)
        return usage

    # ---- 2. 计划（不删任何文件） ----

    def _prepare(self, entries):
        """把调用方给的材料条目归一化（去重、解析路径、读真实大小）。"""
        prepared = []
        problems = []
        seen = set()
        for index, entry in enumerate(entries or ()):
            if not isinstance(entry, dict):
                problems.append({"index": index, "reason": "invalid_entry"})
                continue
            full = self._absolute(entry.get("path"))
            if full is None:
                problems.append({"index": index,
                                 "reason": "entry_without_path"})
                continue
            if not self._inside(full):
                problems.append({"index": index, "reason": "outside_root",
                                 "path": entry.get("path")})
                continue
            if full in seen:
                problems.append({"index": index, "reason": "duplicate_entry",
                                 "path": self._relative(full)})
                continue
            seen.add(full)
            exists = os.path.isfile(full)
            size = 0
            mtime = None
            if exists:
                try:
                    stat = os.stat(full)
                    size = int(stat.st_size)
                    mtime = float(stat.st_mtime)
                except OSError:
                    exists = False
            created = entry.get("created_at")
            if created is None:
                created = entry.get("observed_at")
            if created is None:
                created = entry.get("t_start")
            if created is None:
                created = mtime
            prepared.append({
                "event_id": (str(entry["event_id"]).strip()
                             if entry.get("event_id") else None),
                "path": self._relative(full),
                "abs_path": full,
                "size_bytes": size,
                "exists": bool(exists),
                "pinned": bool(entry.get("pinned")),
                "state": entry.get("state"),
                "created_at": _float(created, mtime or 0.0),
            })
        return prepared, problems

    def plan(self, entries, *, now=None):
        """给出"先保全再淘汰"的候选；不删除、不落库、不改计数。

        返回体里每条 evict 都带 event_id / path（相对根）/ abs_path /
        size_bytes / reason；受保护材料（置顶、开放事件、无法归属事件）与
        文件已缺失的条目单独列出，并计入 problems / counts，不静默当成
        "可删"。
        """
        stamp = _float(now, time.time())
        prepared, problems = self._prepare(entries)
        missing = [item for item in prepared if not item["exists"]]
        present = [item for item in prepared if item["exists"]]

        protected = []
        unscoped = 0
        candidates = []
        for item in present:
            if item["pinned"]:
                protected.append({"path": item["path"],
                                  "event_id": item["event_id"],
                                  "reason": PROTECT_PINNED})
            elif item["state"] == "open":
                protected.append({"path": item["path"],
                                  "event_id": item["event_id"],
                                  "reason": PROTECT_OPEN_EVENT})
            elif not item["event_id"]:
                # 没有事件作用域 → 淘汰就无处记账；先保留并暴露。
                unscoped += 1
                protected.append({"path": item["path"], "event_id": None,
                                  "reason": PROTECT_NO_SCOPE})
            else:
                candidates.append(item)

        usage_bytes = sum(item["size_bytes"] for item in present)
        usage_files = len(present)
        disk = self.scan()

        over = []
        target_bytes = None
        target_files = None
        if self.max_bytes is not None and usage_bytes > self.max_bytes:
            over.append("bytes")
            target_bytes = int(self.max_bytes * self.high_watermark)
        if self.max_files is not None and usage_files > self.max_files:
            over.append("files")
            target_files = int(self.max_files * self.high_watermark)

        evict = []
        if over:
            remaining_bytes = usage_bytes
            remaining_files = usage_files
            candidates.sort(key=lambda item: (item["created_at"],
                                              item["path"]))
            for item in candidates:
                need_bytes = (target_bytes is not None
                              and remaining_bytes > target_bytes)
                need_files = (target_files is not None
                              and remaining_files > target_files)
                if not (need_bytes or need_files):
                    break
                evict.append({
                    "event_id": item["event_id"],
                    "path": item["path"],
                    "abs_path": item["abs_path"],
                    "size_bytes": item["size_bytes"],
                    "reason": "over_bytes" if need_bytes else "over_files",
                    "created_at": item["created_at"],
                })
                remaining_bytes -= item["size_bytes"]
                remaining_files -= 1
            still_bytes = (target_bytes is not None
                           and remaining_bytes > target_bytes)
            still_files = (target_files is not None
                           and remaining_files > target_files)
            if still_bytes or still_files:
                problems.append({
                    "reason": "cannot_reach_target",
                    "remaining": {"bytes": remaining_bytes,
                                  "files": remaining_files},
                    "target": {"bytes": target_bytes,
                               "files": target_files},
                    "protected": len(protected),
                })

        unmanaged_over = False
        if not over and ((self.max_bytes is not None
                          and disk["bytes"] > self.max_bytes)
                         or (self.max_files is not None
                             and disk["files"] > self.max_files)):
            unmanaged_over = True
            problems.append({
                "reason": "unmanaged_usage_over_limit",
                "disk": {"bytes": disk["bytes"], "files": disk["files"]},
            })

        with self._lock:
            self._managed = {"bytes": usage_bytes, "files": usage_files}
            self._unscoped = unscoped

        return {
            "schema": ENTITY,
            "root": self.root,
            "at": stamp,
            "limits": {"bytes": self.max_bytes, "files": self.max_files},
            "high_watermark": self.high_watermark,
            "target": {"bytes": target_bytes, "files": target_files},
            "usage": {"bytes": usage_bytes, "files": usage_files},
            "disk": {"bytes": disk["bytes"], "files": disk["files"]},
            "over_limit": bool(over),
            "over": over,
            "unmanaged_over_limit": unmanaged_over,
            "evict": evict,
            "protected": protected[:MAX_PLAN_DETAIL],
            "problems": problems[:MAX_PLAN_DETAIL],
            "missing": [{"path": item["path"]}
                        for item in missing][:MAX_PLAN_DETAIL],
            "counts": {"evict": len(evict), "protected": len(protected),
                       "missing": len(missing),
                       "problems": len(problems)},
        }

    # ---- 3. 执行（先保全再淘汰） ----

    def apply(self, plan, *, persist_cb):
        """按计划执行：先 persist_cb(event_id, info) 成功，再删文件。

        保全回调抛异常或返回 False 时，该条**不删**并计入
        retained_before_evict_failed / failures。返回本次执行明细（含
        deleted / retained / missing 与累计统计）。
        """
        if not callable(persist_cb):
            raise TypeError("persist_cb 必须可调用：先保全再淘汰")
        items = list((plan or {}).get("evict") or ())
        stamp = time.time()
        deleted = []
        retained = []
        missing = []
        evicted_bytes = 0
        evicted_files = 0
        persist_failures = 0
        delete_failures = 0

        for item in items:
            if not isinstance(item, dict):
                retained.append({"path": None, "event_id": None,
                                 "size_bytes": 0,
                                 "error": "invalid_plan_item"})
                persist_failures += 1
                continue
            event_id = item.get("event_id")
            full = item.get("abs_path") or self._absolute(item.get("path"))
            rel = item.get("path") or self._relative(full)
            size = max(0, _int(item.get("size_bytes")))
            reason = item.get("reason") or "over_limit"
            info = {"event_id": event_id, "path": rel, "abs_path": full,
                    "size_bytes": size, "reason": reason, "at": stamp}

            if not full or not self._inside(full):
                delete_failures += 1
                retained.append({"event_id": event_id, "path": rel,
                                 "abs_path": full, "size_bytes": size,
                                 "reason": reason,
                                 "error": "outside_root"})
                continue
            if not os.path.isfile(full):
                missing.append({"event_id": event_id, "path": rel,
                                "size_bytes": size, "reason": reason})
                continue

            try:
                outcome = persist_cb(event_id, info)
            except Exception as exc:      # noqa: BLE001
                persist_failures += 1
                retained.append({"event_id": event_id, "path": rel,
                                 "abs_path": full, "size_bytes": size,
                                 "reason": reason,
                                 "error": "%s: %s"
                                          % (type(exc).__name__, exc)})
                continue
            if outcome is False:
                persist_failures += 1
                retained.append({"event_id": event_id, "path": rel,
                                 "abs_path": full, "size_bytes": size,
                                 "reason": reason,
                                 "error": "persist_cb_returned_false"})
                continue

            try:
                os.remove(full)
            except OSError as exc:
                delete_failures += 1
                retained.append({"event_id": event_id, "path": rel,
                                 "abs_path": full, "size_bytes": size,
                                 "reason": reason,
                                 "error": "delete_failed: %s" % (exc,)})
                continue

            record = {"event_id": event_id, "path": rel, "size_bytes": size,
                      "reason": reason, "at": stamp}
            deleted.append(record)
            evicted_bytes += size
            evicted_files += 1
            with self._lock:
                self._recent.append(dict(record))
                if len(self._recent) > MAX_RECENT_EVICTIONS:
                    self._recent = self._recent[-MAX_RECENT_EVICTIONS:]
                    self._records_truncated = True

        with self._lock:
            self._evicted_bytes += evicted_bytes
            self._evicted_files += evicted_files
            self._persist_failures += persist_failures
            self._delete_failures += delete_failures

        usage = self.scan()
        result = {
            "schema": ENTITY,
            "root": self.root,
            "at": stamp,
            "deleted": deleted,
            "retained": retained,
            "missing": missing,
            "evicted_bytes": evicted_bytes,
            "evicted_files": evicted_files,
            "failures": persist_failures + delete_failures,
            "retained_before_evict_failed": persist_failures,
            "persist_failures": persist_failures,
            "delete_failures": delete_failures,
            "usage": {"bytes": usage["bytes"], "files": usage["files"]},
        }
        result["stats"] = self.stats()
        return result

    # ---- 4. 统计 ----

    def stats(self):
        """当前用量 + 累计淘汰 + 失败 + 降级原因（停机恢复只认这个口径）。"""
        with self._lock:
            usage = dict(self._usage) if self._usage else None
            evicted_bytes = self._evicted_bytes
            evicted_files = self._evicted_files
            persist_failures = self._persist_failures
            delete_failures = self._delete_failures
            unscoped = self._unscoped
            managed = dict(self._managed) if self._managed else None
            recent = [dict(item) for item in self._recent]
            truncated = self._records_truncated
        if usage is None:
            usage = self.scan()

        failures = persist_failures + delete_failures
        over_limit = bool(
            (self.max_bytes is not None and usage["bytes"] > self.max_bytes)
            or (self.max_files is not None
                and usage["files"] > self.max_files))

        reasons = []
        if self.max_bytes is None and self.max_files is None:
            reasons.append("no_limit")
        if persist_failures:
            reasons.append("persist_failed")
        if delete_failures:
            reasons.append("delete_failed")
        if unscoped:
            reasons.append("unscoped_materials_retained")
        if over_limit:
            reasons.append("usage_over_limit")
        if truncated:
            reasons.append("eviction_records_truncated")

        return {
            "schema": ENTITY,
            "root": self.root,
            "bytes": int(usage["bytes"]),
            "files": int(usage["files"]),
            "managed_bytes": (None if managed is None
                              else int(managed["bytes"])),
            "managed_files": (None if managed is None
                              else int(managed["files"])),
            "limit_bytes": self.max_bytes,
            "limit_files": self.max_files,
            "high_watermark": self.high_watermark,
            "evicted_bytes": evicted_bytes,
            "evicted_files": evicted_files,
            "failures": failures,
            "retained_before_evict_failed": persist_failures,
            "persist_failures": persist_failures,
            "delete_failures": delete_failures,
            "unscoped_materials": unscoped,
            "recent_evictions": recent,
            "records_truncated": truncated,
            "over_limit": over_limit,
            "degraded": bool(reasons),
            "degrade_reasons": reasons,
            "at": time.time(),
        }


# ---- 事件作用域落库辅助（不新建材料账） ----


def eviction_records(items, *, at=None):
    """把 plan/apply 的淘汰条目压成 JSON 安全记录，供写进事件 payload。"""
    stamp = _float(at, time.time())
    records = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        records.append({
            "event_id": item.get("event_id"),
            "path": item.get("path"),
            "size_bytes": max(0, _int(item.get("size_bytes"))),
            "reason": item.get("reason") or "over_limit",
            "at": _float(item.get("at"), stamp),
        })
    return records


def gap_records(records, *, at=None):
    """把淘汰记录转成与 SelectionLedger.gaps 同形的缺口记录。

    kind/round/at/detail 四段与 scam/l1_material.SelectionLedger 一致，
    接线方可以直接并入事件作用域账目（不另造材料账）。
    """
    stamp = _float(at, time.time())
    gaps = []
    for record in records or ():
        if not isinstance(record, dict):
            continue
        gaps.append({
            "kind": GAP_KIND_EVICTED,
            "round": None,
            "at": _float(record.get("at"), stamp),
            "detail": {"path": record.get("path"),
                       "size_bytes": record.get("size_bytes"),
                       "reason": record.get("reason"),
                       "event_id": record.get("event_id")},
        })
    return gaps


def failure_gaps(failures, *, at=None):
    """保全/删除失败也必须在账目上有位置（降级不能只活在计数里）。"""
    stamp = _float(at, time.time())
    gaps = []
    for item in failures or ():
        if not isinstance(item, dict):
            continue
        gaps.append({
            "kind": GAP_KIND_PERSIST_FAILED,
            "round": None,
            "at": stamp,
            "detail": {"path": item.get("path"),
                       "event_id": item.get("event_id"),
                       "size_bytes": item.get("size_bytes"),
                       "reason": item.get("reason"),
                       "error": item.get("error")},
        })
    return gaps


def merge_eviction_payload(current, records, *, failures=(), stats=None,
                           at=None, limit=MAX_EVICTION_RECORDS):
    """把新淘汰记录并入事件 payload 的 material_evicted 段（不覆盖历史）。

    current 是事件**当前**的 payload（可为 None/空）；返回可直接交给
    EventStore.merge_event_payload(event_id, updates) 的字段字典。
    records / failures 为本次新增记录（plan 的 evict 或 apply 的
    deleted / retained）。明细超过 limit 时保留最近 limit 条并置
    truncated，complete 随之为 False——账目本身也是有界保留。
    """
    stamp = _float(at, time.time())
    existing = {}
    if isinstance(current, dict):
        segment = current.get(MATERIAL_EVICTED)
        if isinstance(segment, dict):
            existing = segment
    cap = max(1, int(limit))
    known = [dict(item) for item in (existing.get("evicted") or ())
             if isinstance(item, dict)]
    added = eviction_records(records, at=stamp)
    merged = known + added
    truncated = len(merged) > cap
    kept = merged[-cap:]
    gaps = [dict(item) for item in (existing.get("gaps") or ())
            if isinstance(item, dict)]
    gaps.extend(gap_records(added, at=stamp))
    gaps.extend(failure_gaps(failures, at=stamp))
    if len(gaps) > cap:
        gaps = gaps[-cap:]
        truncated = True
    added_failures = [item for item in (failures or ())
                      if isinstance(item, dict)]
    failed = _int(existing.get("failed")) + len(added_failures)
    segment = {
        "schema": ENTITY,
        "evicted": kept,
        "evicted_files": _int(existing.get("evicted_files")) + len(added),
        "evicted_bytes": (_int(existing.get("evicted_bytes"))
                          + sum(item["size_bytes"] for item in added)),
        "failed": failed,
        "truncated": bool(truncated or existing.get("truncated")),
        "complete": bool(failed == 0 and not truncated
                         and not existing.get("truncated")),
        "gaps": gaps,
        "at": stamp,
    }
    updates = {MATERIAL_EVICTED: segment}
    if stats is not None:
        updates[MATERIAL_STATS] = stats
    return updates


def restore_from_payload(payload):
    """从事件 payload 读回已保全的淘汰记录与统计（只读，不改写）。

    返回 {records, gaps, stats, complete, failed, truncated}；坏数据按空
    处理而不猜，缺失的统计返回 None（调用方必须如实显示"未知"）。
    """
    data = payload if isinstance(payload, dict) else {}
    segment = data.get(MATERIAL_EVICTED)
    segment = segment if isinstance(segment, dict) else {}
    records = [dict(item) for item in (segment.get("evicted") or ())
               if isinstance(item, dict)]
    gaps = [dict(item) for item in (segment.get("gaps") or ())
            if isinstance(item, dict)]
    stats = data.get(MATERIAL_STATS)
    return {
        "records": records,
        "gaps": gaps,
        "stats": dict(stats) if isinstance(stats, dict) else None,
        "complete": bool(segment.get("complete")),
        "failed": _int(segment.get("failed")),
        "truncated": bool(segment.get("truncated")),
    }
