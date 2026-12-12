"""第 61 轮线 C2：磁盘有界材料保留（先保全再淘汰 / 账目留痕 / 可恢复）。

模型边界桩：本文件**不调用任何模型**，也不起进程；被保留/淘汰的都是
tmp_path 下的真实文件。事件作用域一律走真实 EventStore（真实 SQLite 库），
不用字典代替库——"淘汰记录必须落在事件账目上"只有读回真实库才算证据。

证明目标（线 C2）：
  1. 未超限时不淘汰任何东西（apply 不动文件）；
  2. 超限时按最旧优先淘汰，且 persist_cb 在删除**之前**被调用（回调里
     断言文件仍存在）；
  3. persist_cb 抛错时该文件不删、失败计数增加（先保全再淘汰）；
  4. 淘汰结果写进真实事件 payload（merge_event_payload），读回来一致；
  5. 停止后可从库恢复已保全部分：stats 与淘汰清单写进事件 payload，
     重新打开 store 读回一致；
  6. 账目自身有界：明细超上限时截断并暴露 truncated/complete=False；
  7. 受保护材料（置顶 / 开放事件 / 无事件作用域）不被淘汰，且到不了
     目标时如实暴露，不假装收敛。

纪律：本文件是新增文件，不修改 scam/ 与既有 tests/。行尾 LF、4 空格缩进。
"""

from __future__ import annotations

import json
import os

import pytest


def _write(root, name, size, *, mtime=None, sub=""):
    """在根目录（或子目录）下造一个**真实文件**，内容字节数可控。"""
    base = (root / sub) if sub else root
    base.mkdir(parents=True, exist_ok=True)
    path = base / name
    path.write_bytes(b"x" * size)
    if mtime is not None:
        os.utime(path, (float(mtime), float(mtime)))
    return path


def _entry(event_id, path, created_at):
    """材料条目：路径相对根（正斜杠），事件作用域与"最旧优先"排序键显式给。"""
    return {"event_id": event_id, "path": path, "created_at": created_at}


def _files(root):
    """根目录下当前真实文件（相对路径，正斜杠），用于断言"删了哪些"。"""
    found = []
    for base, dirs, names in os.walk(root):
        dirs[:] = [name for name in dirs
                   if not os.path.islink(os.path.join(base, name))]
        for name in names:
            full = os.path.join(base, name)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            found.append(os.path.relpath(full, root).replace(os.sep, "/"))
    return sorted(found)


def _shrink(retention, plan, persist_cb):
    """执行一次计划并返回结果（测试里反复用，保持断言口径一致）。"""
    return retention.apply(plan, persist_cb=persist_cb)


# ============ 1. 未超限：不淘汰任何东西 ============


def test_under_limit_evicts_nothing_and_keeps_every_file(tmp_path):
    """未超限时 plan 无候选、apply 不动文件、stats 无淘汰无降级。

    这是"有界保留"的前一半：上限之内**不许**自作主张删材料。
    """
    from scam.material_retention import MaterialRetention

    root = tmp_path / "materials"
    for index in range(3):
        _write(root, "frame%d.jpg" % index, 100)
    entries = [_entry("e%d" % index, "frame%d.jpg" % index, 1000.0 + index)
               for index in range(3)]

    retention = MaterialRetention(root, max_bytes=1000, max_files=10)
    usage = retention.scan()
    assert usage["bytes"] == 300, usage
    assert usage["files"] == 3, usage

    plan = retention.plan(entries)
    assert plan["over_limit"] is False, plan
    assert plan["evict"] == [], plan["evict"]
    assert plan["counts"]["evict"] == 0, plan["counts"]

    called = []

    def persist(event_id, info):
        called.append((event_id, info["path"]))
        return True

    result = _shrink(retention, plan, persist)
    assert called == [], "未超限却要求保全：%r" % (called,)
    assert result["deleted"] == [], result["deleted"]
    assert result["retained"] == [], result["retained"]
    # 文件一个都不能少。
    assert _files(root) == ["frame0.jpg", "frame1.jpg", "frame2.jpg"]
    stats = retention.stats()
    assert stats["bytes"] == 300 and stats["files"] == 3, stats
    assert stats["limit_bytes"] == 1000 and stats["limit_files"] == 10, stats
    assert stats["evicted_bytes"] == 0 and stats["evicted_files"] == 0, stats
    assert stats["failures"] == 0, stats
    assert stats["over_limit"] is False, stats
    assert stats["degraded"] is False, stats["degrade_reasons"]


# ============ 2. 超限：最旧优先，先保全再删除 ============


def test_over_limit_evicts_oldest_first_and_persists_before_delete(tmp_path):
    """超限时按 created_at 最旧优先淘汰，且回调时文件**仍然存在**。

    回调里断言 os.path.isfile 为真，是"先保全再淘汰"唯一可验证的顺序证据：
    若实现先删后保全，这里必然先看到 False（或抛断言）。
    """
    from scam.material_retention import MaterialRetention

    root = tmp_path / "materials"
    for index in range(4):
        _write(root, "frame%d.jpg" % index, 100)
    # 故意把 entries 顺序打乱：淘汰顺序必须按 created_at，不按传入顺序。
    entries = [_entry("e3", "frame3.jpg", 1003.0),
               _entry("e0", "frame0.jpg", 1000.0),
               _entry("e2", "frame2.jpg", 1002.0),
               _entry("e1", "frame1.jpg", 1001.0)]

    # 400 字节 > 350；水量线 0.5 → 目标 175 字节：要淘汰最旧 3 张剩 100。
    retention = MaterialRetention(root, max_bytes=350, high_watermark=0.5)
    plan = retention.plan(entries)
    assert plan["over_limit"] is True, plan
    assert plan["over"] == ["bytes"], plan["over"]
    assert plan["target"]["bytes"] == 175, plan["target"]
    assert [item["path"] for item in plan["evict"]] == [
        "frame0.jpg", "frame1.jpg", "frame2.jpg"], plan["evict"]
    assert [item["event_id"] for item in plan["evict"]] == [
        "e0", "e1", "e2"], plan["evict"]
    for item in plan["evict"]:
        assert item["size_bytes"] == 100, item
    # plan 本身不删文件。
    assert _files(root) == ["frame0.jpg", "frame1.jpg", "frame2.jpg",
                            "frame3.jpg"]

    seen = []

    def persist(event_id, info):
        seen.append((event_id, info["path"], info["size_bytes"],
                     os.path.isfile(os.path.join(root, info["path"]))))
        return True

    result = _shrink(retention, plan, persist)
    # 保全调用在删除之前：每次回调都还能看到文件。
    assert seen == [("e0", "frame0.jpg", 100, True),
                    ("e1", "frame1.jpg", 100, True),
                    ("e2", "frame2.jpg", 100, True)], seen
    assert [item["path"] for item in result["deleted"]] == [
        "frame0.jpg", "frame1.jpg", "frame2.jpg"], result["deleted"]
    assert result["failures"] == 0, result
    # 只剩最新的那张。
    assert _files(root) == ["frame3.jpg"]
    stats = retention.stats()
    assert stats["bytes"] == 100 and stats["files"] == 1, stats
    assert stats["evicted_bytes"] == 300, stats
    assert stats["evicted_files"] == 3, stats
    assert stats["failures"] == 0, stats
    assert stats["over_limit"] is False, stats
    assert [item["path"] for item in stats["recent_evictions"]] == [
        "frame0.jpg", "frame1.jpg", "frame2.jpg"], stats["recent_evictions"]


# ============ 3. 保全失败：不删 + 失败计数 ============


def test_persist_failure_keeps_the_file_and_counts_the_failure(tmp_path):
    """persist_cb 抛错的那一条不删，失败计数增加，降级被暴露。

    先保全再淘汰的硬约束：**没保全成功就不许删**。这里第一条故意失败，
    第二条成功，用同一次 apply 同时证明"失败的不删、成功的照删"。
    """
    from scam.material_retention import MaterialRetention

    root = tmp_path / "materials"
    for index in range(3):
        _write(root, "crop%d.jpg" % index, 200)
    entries = [_entry("e%d" % index, "crop%d.jpg" % index, 2000.0 + index)
               for index in range(3)]

    # 600 字节 > 500；水量线 1.0 → 目标就是 500：淘汰最旧一张即可（剩 400）。
    retention = MaterialRetention(root, max_bytes=500, high_watermark=1.0)
    plan = retention.plan(entries)
    assert [item["path"] for item in plan["evict"]] == ["crop0.jpg"], plan

    def persist(event_id, info):
        if event_id == "e0":
            raise RuntimeError("event store unavailable")
        assert os.path.isfile(os.path.join(root, info["path"]))
        return True

    result = _shrink(retention, plan, persist)
    # 失败的那张原样留在盘上。
    assert _files(root) == ["crop0.jpg", "crop1.jpg", "crop2.jpg"]
    assert result["deleted"] == [], result["deleted"]
    assert [item["path"] for item in result["retained"]] == ["crop0.jpg"], (
        result["retained"],)
    assert "event store unavailable" in result["retained"][0]["error"]
    assert result["failures"] == 1, result
    assert result["retained_before_evict_failed"] == 1, result
    stats = retention.stats()
    assert stats["failures"] == 1, stats
    assert stats["retained_before_evict_failed"] == 1, stats
    assert stats["evicted_files"] == 0, stats
    assert stats["over_limit"] is True, stats      # 仍超限，不假装收敛
    assert stats["degraded"] is True, stats
    assert "persist_failed" in stats["degrade_reasons"], stats
    assert "usage_over_limit" in stats["degrade_reasons"], stats

    # 再跑一次：这次保全成功的那张会被删，失败计数继续累加。
    plan2 = retention.plan(entries)
    assert [item["path"] for item in plan2["evict"]] == ["crop0.jpg"], plan2

    def persist_ok(event_id, info):
        return True

    result2 = _shrink(retention, plan2, persist_ok)
    assert _files(root) == ["crop1.jpg", "crop2.jpg"]
    assert [item["path"] for item in result2["deleted"]] == ["crop0.jpg"], (
        result2["deleted"],)
    stats2 = retention.stats()
    # 累计失败量单调，不会因为后来成功就被洗掉。
    assert stats2["failures"] == 1, stats2
    assert stats2["persist_failures"] == 1, stats2
    assert stats2["evicted_bytes"] == 200, stats2
    assert stats2["evicted_files"] == 1, stats2


# ============ 4. 淘汰结果写进真实事件 payload ============


def _seed_events(db, event_ids, *, t=1000.0):
    """用真实 EventStore 建事件（复用既有 events 表，不新建材料账表）。

    每个事件一台相机（存储层有"一相机至多一个开放事件"的唯一索引），
    建完立刻按正常结束闭合——这些事件在用例里都是"已停止"的历史事件。
    """
    from scam.event_store import EventStore

    with EventStore(db) as store:
        for offset, event_id in enumerate(event_ids):
            camera = "cam%d" % offset
            store.open_event(event_id, camera, "run%d" % offset,
                             "obs:%s" % event_id, t + offset,
                             created_at=t + offset)
            store.close_event(event_id, t + offset, "run_end",
                              updated_at=t + offset)
    return list(event_ids)


def _event_payload(db, event_id):
    from scam.event_store import EventStore

    with EventStore(db) as store:
        row = store.get_event(event_id)
    assert row is not None, "事件不存在：%r" % (event_id,)
    return json.loads(row["payload"] or "{}")


def test_eviction_is_recorded_in_real_event_payload(tmp_path):
    """淘汰落进真实 events.payload.material_evicted，读回与执行结果一致。

    persist_cb 就是生产接线要用的形状：读当前 payload → merge 新段 →
    merge_event_payload 写回。断言同时看三处：盘上文件、apply 结果、库。
    """
    from scam.event_store import EventStore
    from scam.material_retention import (MaterialRetention,
                                         MATERIAL_EVICTED,
                                         merge_eviction_payload,
                                         restore_from_payload)

    db = str(tmp_path / "events-v3.db")
    _seed_events(db, ["e0", "e1"])

    root = tmp_path / "materials"
    _write(root, "src0.jpg", 300, sub="frames")
    _write(root, "src1.jpg", 300, sub="frames")
    _write(root, "src2.jpg", 300, sub="frames")
    entries = [_entry("e0", "frames/src0.jpg", 5000.0),
               _entry("e1", "frames/src1.jpg", 5001.0),
               _entry("e1", "frames/src2.jpg", 5002.0)]

    retention = MaterialRetention(root, max_bytes=700, high_watermark=1.0)
    plan = retention.plan(entries)
    assert [item["path"] for item in plan["evict"]] == ["frames/src0.jpg"], (
        plan["evict"],)

    def persist(event_id, info):
        record = {"event_id": event_id, "path": info["path"],
                  "size_bytes": info["size_bytes"],
                  "reason": info["reason"], "at": info["at"]}
        with EventStore(db) as store:
            row = store.get_event(event_id)
            current = json.loads(row["payload"] or "{}")
            updates = merge_eviction_payload(current, [record])
            return store.merge_event_payload(event_id, updates)

    result = _shrink(retention, plan, persist)
    assert [item["path"] for item in result["deleted"]] == [
        "frames/src0.jpg"], result["deleted"]
    assert _files(root) == ["frames/src1.jpg", "frames/src2.jpg"]

    payload = _event_payload(db, "e0")
    segment = payload.get(MATERIAL_EVICTED)
    assert segment, "淘汰记录没有落进事件 payload：%r" % (payload,)
    assert segment["evicted_files"] == 1, segment
    assert segment["evicted_bytes"] == 300, segment
    assert segment["failed"] == 0, segment
    assert segment["complete"] is True, segment
    assert segment["evicted"][0]["path"] == "frames/src0.jpg", segment
    assert segment["evicted"][0]["reason"] == "over_bytes", segment
    # 事件作用域缺口：与 SelectionLedger.gaps 同形（kind/round/at/detail）。
    gap = segment["gaps"][0]
    assert gap["kind"] == "material_evicted", gap
    assert gap["round"] is None, gap
    assert gap["detail"]["path"] == "frames/src0.jpg", gap
    assert gap["detail"]["size_bytes"] == 300, gap

    # 另一事件名下没有淘汰记录：材料账按事件作用域分开，不串账。
    other = _event_payload(db, "e1")
    assert MATERIAL_EVICTED not in other, other

    # 只读恢复口径。
    restored = restore_from_payload(payload)
    assert len(restored["records"]) == 1, restored
    assert restored["records"][0]["path"] == "frames/src0.jpg", restored
    assert restored["failed"] == 0 and restored["complete"] is True, restored


# ============ 5. 停止后可从库恢复已保全部分 ============


def test_preserved_eviction_list_and_stats_survive_reopen(tmp_path):
    """把 stats 与淘汰清单写进事件 payload，重开库读回完全一致。

    这是"停止后可从库恢复已保全部分"的库侧证据：内存里的 MaterialRetention
    实例被丢弃后，只剩库里的记录能说明"哪些材料被回收、当时用量多少"。
    """
    from scam.event_store import EventStore
    from scam.material_retention import (MaterialRetention,
                                         MATERIAL_EVICTED,
                                         MATERIAL_STATS,
                                         merge_eviction_payload,
                                         restore_from_payload)

    db = str(tmp_path / "events-v3.db")
    _seed_events(db, ["e0", "e1", "e2"])

    root = tmp_path / "materials"
    for index in range(5):
        _write(root, "req%d.jpg" % index, 128)
    entries = [_entry("e%d" % min(index, 2), "req%d.jpg" % index,
                      9000.0 + index) for index in range(5)]

    retention = MaterialRetention(root, max_bytes=400, max_files=10,
                                  high_watermark=0.5)
    plan = retention.plan(entries)
    assert plan["over_limit"] is True, plan
    assert len(plan["evict"]) >= 1, plan

    def persist(event_id, info):
        # 每条淘汰记录并入其事件 payload（只追加本条，不重放历史）。
        record = {"event_id": event_id, "path": info["path"],
                  "size_bytes": info["size_bytes"],
                  "reason": info["reason"], "at": info["at"]}
        with EventStore(db) as store:
            row = store.get_event(event_id)
            current = json.loads(row["payload"] or "{}")
            updates = merge_eviction_payload(current, [record])
            return store.merge_event_payload(event_id, updates)

    result = _shrink(retention, plan, persist)
    assert result["failures"] == 0, result
    evicted_paths = [item["path"] for item in result["deleted"]]
    assert evicted_paths, "没有淘汰任何材料，本用例未验证到上限"
    final_stats = retention.stats()
    remaining = _files(root)
    assert sorted(remaining + evicted_paths) == [
        "req0.jpg", "req1.jpg", "req2.jpg", "req3.jpg", "req4.jpg"]
    assert final_stats["files"] == len(remaining), final_stats

    # 停机前把根目录统计快照落库（与淘汰清单同属事件作用域，不另起账）。
    last_event = "e2"
    with EventStore(db) as store:
        row = store.get_event(last_event)
        current = json.loads(row["payload"] or "{}")
        assert store.merge_event_payload(
            last_event,
            merge_eviction_payload(current, [], stats=final_stats)) is True

    # 丢弃实例（模拟停机），只重开库读回。
    del retention
    events_with_records = [event for event in ("e0", "e1", "e2")
                           if MATERIAL_EVICTED in _event_payload(db, event)]
    assert events_with_records, "没有任何事件留下淘汰记录"

    recovered_records = []
    recovered_stats = None
    with EventStore(db) as store:
        for event in events_with_records:
            row = store.get_event(event)
            payload = json.loads(row["payload"] or "{}")
            restored = restore_from_payload(payload)
            recovered_records.extend(restored["records"])
        # 统计快照落在停机前那次合并写入的事件上（e2）。
        marker = json.loads(store.get_event(last_event)["payload"] or "{}")
        recovered_stats = marker.get(MATERIAL_STATS)
        assert recovered_stats, "停机时没有把 stats 落库"

    # 淘汰清单：从库读回 == 执行结果（按路径+大小+原因，忽略时间戳精度）。
    recovered_paths = [item["path"] for item in recovered_records]
    assert sorted(recovered_paths) == sorted(evicted_paths), (
        recovered_paths, evicted_paths)
    for item in recovered_records:
        assert item["size_bytes"] == 128, item
        assert item["reason"] in ("over_bytes", "over_files"), item
    # stats：从库读回 == 停机前的统计（用量、上限、累计淘汰都要一致）。
    assert recovered_stats is not None
    for field in ("bytes", "files", "limit_bytes", "limit_files",
                  "evicted_bytes", "evicted_files", "failures"):
        assert recovered_stats[field] == final_stats[field], (
            field, recovered_stats[field], final_stats[field])
    assert recovered_stats["bytes"] == final_stats["bytes"]
    # 盘上剩下的就是"已保全但未淘汰"的部分：重新扫描与落库统计相符。
    fresh = MaterialRetention(root, max_bytes=400, max_files=10,
                              high_watermark=0.5)
    rescanned = fresh.scan()
    assert rescanned["bytes"] == recovered_stats["bytes"], (
        rescanned, recovered_stats)
    assert rescanned["files"] == recovered_stats["files"], (
        rescanned, recovered_stats)
    assert sorted(_files(root)) == sorted(remaining)


# ============ 6. 账目自身有界 ============


def test_eviction_payload_is_itself_bounded_and_exposes_truncation():
    """明细超上限时保留最近若干条并置 truncated / complete=False。

    有界保留对账目同样适用：不能因为"要留痕"就让 payload 无界膨胀。
    累计量（evicted_files/evicted_bytes/failed）不随明细截断而丢失。
    """
    from scam.material_retention import (MATERIAL_EVICTED,
                                         merge_eviction_payload,
                                         restore_from_payload)

    def record(index):
        return {"event_id": "e0", "path": "f%d.jpg" % index,
                "size_bytes": 10, "reason": "over_bytes",
                "at": 1000.0 + index}

    current = {}
    for index in range(30):
        current = merge_eviction_payload(current, [record(index)], limit=8)

    segment = current[MATERIAL_EVICTED]
    assert len(segment["evicted"]) == 8, len(segment["evicted"])
    assert len(segment["gaps"]) == 8, len(segment["gaps"])
    assert segment["truncated"] is True, segment
    assert segment["complete"] is False, segment
    # 累计量单调、不因明细截断而缩水。
    assert segment["evicted_files"] == 30, segment["evicted_files"]
    assert segment["evicted_bytes"] == 300, segment["evicted_bytes"]
    # 保留的是最近的 8 条。
    assert [item["path"] for item in segment["evicted"]] == [
        "f%d.jpg" % index for index in range(22, 30)], segment["evicted"]

    restored = restore_from_payload(current)
    assert len(restored["records"]) == 8, restored
    assert restored["truncated"] is True, restored
    assert restored["complete"] is False, restored

    # 保全失败也必须留在账目里（降级不能只活在计数器里）。
    failed = merge_eviction_payload(
        current, [], failures=[{"event_id": "e0", "path": "f30.jpg",
                               "size_bytes": 10, "reason": "over_bytes",
                               "error": "RuntimeError: db down"}], limit=8)
    failed_segment = failed[MATERIAL_EVICTED]
    assert failed_segment["failed"] == 1, failed_segment
    assert failed_segment["complete"] is False, failed_segment
    kinds = [gap["kind"] for gap in failed_segment["gaps"]]
    assert "material_evict_persist_failed" in kinds, kinds
    assert "f30.jpg" not in [item["path"]
                             for item in failed_segment["evicted"]], (
        "失败的条目不应当被记成已淘汰")


# ============ 7. 受保护材料与到不了目标 ============


def test_protected_materials_are_never_evicted_and_shortfall_is_exposed(
        tmp_path):
    """置顶 / 开放事件 / 无事件作用域的材料不淘汰；删不到目标时如实暴露。

    "有界保留"不等于"一定删到上限"：没有可淘汰材料时宁可仍然超限，
    也不能把在途（开放事件）或永久（置顶）材料当垃圾清掉。
    """
    from scam.material_retention import MaterialRetention

    root = tmp_path / "materials"
    _write(root, "pinned.jpg", 300)
    _write(root, "open.jpg", 300)
    _write(root, "loose.jpg", 300)
    entries = [
        {"event_id": "e0", "path": "pinned.jpg", "created_at": 1.0,
         "pinned": True},
        {"event_id": "e1", "path": "open.jpg", "created_at": 2.0,
         "state": "open"},
        {"path": "loose.jpg", "created_at": 3.0},
    ]

    retention = MaterialRetention(root, max_bytes=100, high_watermark=1.0)
    plan = retention.plan(entries)
    assert plan["evict"] == [], plan["evict"]
    reasons = [item["reason"] for item in plan["protected"]]
    assert reasons == ["pinned", "open_event", "no_event_scope"], reasons
    assert plan["counts"]["protected"] == 3, plan["counts"]
    problem_kinds = [item["reason"] for item in plan["problems"]]
    assert "cannot_reach_target" in problem_kinds, plan["problems"]

    def persist(event_id, info):
        raise AssertionError("受保护材料不许触发保全/淘汰")

    result = _shrink(retention, plan, persist)
    assert result["deleted"] == [], result["deleted"]
    assert _files(root) == ["loose.jpg", "open.jpg", "pinned.jpg"]
    stats = retention.stats()
    assert stats["degraded"] is True, stats
    assert "unscoped_materials_retained" in stats["degrade_reasons"], stats
    assert "usage_over_limit" in stats["degrade_reasons"], stats


# ============ 8. 根目录之外的路径不处置 ============


def test_paths_outside_root_are_reported_and_never_deleted(tmp_path):
    """交给模块的越界路径只登记为问题，绝不被删除（不越权删别人的文件）。

    材料根之外的文件可能属于别的产品/相机；只有根内的材料归本模块处置。
    """
    from scam.material_retention import MaterialRetention

    root = tmp_path / "materials"
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "inside.jpg", 100)
    outside = _write(tmp_path / "elsewhere", "outside.jpg", 100)
    assert outside.is_file()

    entries = [{"event_id": "e0", "path": str(outside), "created_at": 1.0},
               {"event_id": "e0", "path": "inside.jpg", "created_at": 2.0},
               {"event_id": "e0", "path": "missing.jpg", "created_at": 3.0}]

    retention = MaterialRetention(root, max_bytes=10, high_watermark=1.0)
    plan = retention.plan(entries)
    problem_kinds = [item["reason"] for item in plan["problems"]]
    assert "outside_root" in problem_kinds, plan["problems"]
    assert [item["path"] for item in plan["evict"]] == ["inside.jpg"], (
        plan["evict"],)
    assert plan["counts"]["missing"] == 1, plan["counts"]

    def persist(event_id, info):
        return True

    result = _shrink(retention, plan, persist)
    assert [item["path"] for item in result["deleted"]] == ["inside.jpg"]
    # 越界文件必须还在。
    assert outside.is_file(), "根目录之外的文件被删了"
    assert not (root / "inside.jpg").exists()


# ============ 9. 构造参数与降级口径 ============


def test_limits_are_validated_and_unbounded_is_reported_as_degraded(tmp_path):
    """非法上限直接拒绝；完全没配上限时 stats 必须显示 degraded=no_limit。

    "不配上限"等于没有有界保留，不能静默当作正常；也不能把负数当成不限。
    """
    from scam.material_retention import MaterialRetention

    root = tmp_path / "materials"
    root.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError):
        MaterialRetention(root, max_bytes=-1)
    with pytest.raises(ValueError):
        MaterialRetention(root, max_files=-5)
    with pytest.raises(ValueError):
        MaterialRetention(root, high_watermark=0)
    with pytest.raises(ValueError):
        MaterialRetention("")

    _write(root, "a.jpg", 64)
    unbounded = MaterialRetention(root)
    stats = unbounded.stats()
    assert stats["limit_bytes"] is None and stats["limit_files"] is None
    assert stats["degraded"] is True, stats
    assert "no_limit" in stats["degrade_reasons"], stats
    assert stats["files"] == 1 and stats["bytes"] == 64, stats
