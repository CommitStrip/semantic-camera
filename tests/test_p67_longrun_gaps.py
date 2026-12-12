# -*- coding: utf-8 -*-
"""P67 交付门 · 长跑三项已知缺口的定性与现状固定。

背景：上一轮如实记录了三个可见性缺口（检测丢弃的未认领部分、检测队列实时
深度、understanding.merged 未初始化）。本轮对三项逐项定性，并**独立核验**
它们在当前产品里的真实状态。

重要：三项的修复是本轮**并行工作**落进 scam/ 的，不是本文件写的（本子任务
没有写 scam/ 的权限）。本文件的职责是：

1. 用**生产接口**独立核验修复是否真的生效（不读被测文件的辅助函数返回值）；
2. 把**修复前的历史事实**与**修复后的当前状态**分开固定——历史落盘记录
   work/p66-longrun-record.json 是修复前那次运行的产物，**不回填**；
3. 把**仍未闭合**的部分写清楚，不让"已修"被读成"账目现在是全量"。

三项的最终定性（详见 work/p67-longrun-gaps.json）：

* 检测丢弃的未认领部分 —— **both**：可见性那一半已修（status() 新增
  detection_drops_unclaimed）；归属那一半仍是**下界**，停机后残余可读但
  没有事件可挂，事件账目依然不是全量。
* 检测队列实时深度 —— **fixed**：status() 新增 detection_queue_depth
  （逐相机，未建队列给 None 而不是 0）。
* understanding.merged 未初始化 —— **fixed**：__init__ 给 merged /
  merged_close / evicted / enhanced / narratives / recovered / abandoned
  显式 0 初值，合并发生时仍是 +1。

证据分级（本文件严格照此读取）：

* **落盘记录** work/p66-longrun-record.json：90.7 秒连续运行的真实产物
  （真实录像 Burglary033-1080p.mp4 + 真实 RTMDet 检测器 + **桩** 理解 provider）。
  它是积压/错配数值的**唯一权威来源**。
* **生产状态接口** ConvergenceRuntime.status() / UnderstandingWorker.status()：
  本文件现场装配后直接读，验证字段现在确实存在且取值正确。
* **桩的部分**：理解 provider 只 sleep 后返回固定文本，不产生任何理解语义。
  本文件不含任何理解质量结论。

纪律：只创建本文件；不改 scam/，不改既有测试，不改产品默认。

    python -m pytest -q tests/test_p67_longrun_gaps.py
    SCAM_P67_RERUN=1 python -m pytest -q tests/test_p67_longrun_gaps.py
"""

from __future__ import annotations

import json
import os
import threading
import time

import numpy as np
import pytest

#: 上一轮长跑落盘记录（积压/错配数值的权威来源；修复前产物，不回填）。
RECORD = os.path.join("work", "p66-longrun-record.json")

#: 本轮定性产物。
GAPS = os.path.join("work", "p67-longrun-gaps.json")

#: 三项缺口的稳定 id（与 JSON 的 items[].id 一一对应）。
ITEM_IDS = ("unclaimed_detection_drops",
            "detection_queue_depth_missing",
            "merged_counter_not_initialized")

#: 允许的定性取值。fixed = 本轮已修并核验；both = 一部分已修一部分仍是下界。
CLASSIFICATIONS = ("fixable", "lower_bound", "both", "fixed")

#: 落盘记录在本文件里的规范写法（跨平台统一成 /）。
RECORD_REL = "work/p66-longrun-record.json"


def _norm(path):
    """把路径统一成 / 分隔，仅用于与记录里的字符串比较。"""
    return str(path).replace("\\", "/")


# ---------------------------------------------------------------------------
# 读盘：落盘记录与定性产物
# ---------------------------------------------------------------------------
def _load(path):
    """读 JSON 产物；缺失时跳过（本机没跑过记录时不应算失败）。"""
    if not os.path.isfile(path):
        pytest.skip("缺少产物：%s（先跑产出该文件的联跑）" % (path,))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture(scope="module")
def record():
    return _load(RECORD)


@pytest.fixture(scope="module")
def gaps():
    return _load(GAPS)


# ---------------------------------------------------------------------------
# 现场装配生产接口（合成适配器 + 桩理解 provider）
# ---------------------------------------------------------------------------
class _SlowDetector:
    """慢检测器桩：制造真实的检测队列积压（队列与丢旧保新都是生产实现）。"""

    def __init__(self, delay_s=0.5):
        self.delay_s = float(delay_s)
        self.calls = 0

    def detect(self, frame):
        self.calls += 1
        time.sleep(self.delay_s)
        return [{"cls": "person", "conf": 0.9,
                 "bbox": [0.4, 0.4, 0.1, 0.2], "cx": 0.45, "cy": 0.5}]


class _FastAdapter:
    """不停产出的合成适配器：让检测队列真的溢出，而不是恒空。"""

    run_id = "run1"

    def __init__(self, camera_id="cam1", start=1000.0):
        self.camera_id = camera_id
        self.start = float(start)
        self.reads = 0

    def read_frame(self):
        self.reads += 1
        at = self.start + self.reads * 0.1
        from scam.observation import Observation
        observation = Observation.build(
            camera_id=self.camera_id, run_id=self.run_id, kind="motion",
            observed_at=at, frame_id="f%d" % (self.reads,))
        return (True, np.zeros((360, 640, 3), dtype=np.uint8),
                [observation], at)

    def close(self):
        pass


class _StubProvider:
    """理解模型**桩**：只 sleep 后返回固定文本，不参与任何语义判定。"""

    def __init__(self, delay_s=0.05):
        self.delay_s = float(delay_s)
        self.calls = 0
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls += 1
        time.sleep(self.delay_s)
        return {"text": "一名人员经过。"}


def _wait(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _runtime(tmp_path, *, cameras=1, camera_ids=("cam1",)):
    """装配生产 ConvergenceRuntime；只用合成适配合器与桩 provider。"""
    from scam.convergence_detection import CameraDetection
    from scam.nvr_runtime import ConvergenceRuntime

    adapters = {}
    for camera_id in camera_ids:
        adapters[camera_id] = _FastAdapter(camera_id)

    def adapter_factory(camera):
        # 不在 camera_ids 里的相机故意不给适配器：用于验证"未建队列给 None"。
        return adapters.get(camera["id"])

    configs = [{"id": camera_id, "source": "synthetic"}
               for camera_id in camera_ids]
    if cameras > len(camera_ids):
        configs.append({"id": "cam_idle", "source": "synthetic"})

    return ConvergenceRuntime(
        configs,
        event_db=str(tmp_path / "events.db"),
        adapter_factory=adapter_factory,
        detection_factory=lambda camera: CameraDetection(
            camera, _SlowDetector(delay_s=0.5)),
        understanding_provider=_StubProvider())


# ---------------------------------------------------------------------------
# 1) 检测丢弃的未认领部分：可见性已修，归属仍是下界
# ---------------------------------------------------------------------------
def test_status_exposes_unclaimed_detection_drops(tmp_path):
    """status() 现在直接给出逐相机"尚未写进事件账目"的丢弃数。

    这是**可见性那一半已修**的核验：字段必须在，且必须与运行时内部表
    逐相机一致（不是另算一份）。读状态即可知道事件账目是下界。
    """
    runtime = _runtime(tmp_path)
    runtime.start()
    try:
        assert _wait(lambda: runtime.status()["detection_dropped"] > 0,
                     timeout=10.0), "检测队列从未溢出，缺口无从体现"
        status = runtime.status()
        with runtime._lock:
            internal = {camera_id: int(value or 0)
                        for camera_id, value in
                        runtime._detection_drops.items()
                        if int(value or 0)}
    finally:
        runtime.stop()

    assert status["detection_dropped"] > 0
    assert internal, "没有任何待认领丢弃，这个用例失去意义"

    assert "detection_drops_unclaimed" in status, sorted(status)
    exposed = status["detection_drops_unclaimed"]
    assert isinstance(exposed, dict)
    # 状态字段必须与内部表**逐相机一致**（不是另算一份）。
    assert {str(key): int(value or 0) for key, value in exposed.items()
            if int(value or 0)} == internal
    # 累计计数与未认领数是两个不同字段，不能互相代替。
    assert "detection_dropped" in status
    assert status["detection_dropped"] >= sum(exposed.values())


def test_unclaimed_drops_survive_shutdown_and_are_readable(tmp_path):
    """停机收尾窗口里丢的检测：**可读**，但仍然没有事件可挂（下界）。

    这是第 1 项"归属那一半未闭合"的关键核验。停机顺序是
    projector.shutdown() 先闭合事件、再补投理解、最后 worker 关闭；
    shutdown 之后丢的检测找不到任何 open 事件，于是永远进不了账目。
    修复让这段残余**可读**，但没有（也不应该）伪造归属。
    """
    from scam.event_store import EventStore

    runtime = _runtime(tmp_path)
    runtime.start()
    try:
        assert _wait(lambda: runtime.status()["detection_dropped"] > 20,
                     timeout=15.0)
    finally:
        runtime.stop()

    status = runtime.status()
    unclaimed = status.get("detection_drops_unclaimed") or {}
    unclaimed_sum = sum(int(value or 0) for value in unclaimed.values())

    with EventStore(str(tmp_path / "events.db")) as store:
        rows = store.conn.execute("SELECT event_id FROM events").fetchall()
        ledger_drops = 0
        for row in rows:
            payload = store.conn.execute(
                "SELECT payload FROM events WHERE event_id=?",
                (row["event_id"],)).fetchone()
            ledger = (json.loads(payload["payload"] or "{}") or {}).get(
                "selection_ledger") or {}
            ledger_drops += int(ledger.get("detection_drops") or 0)

    # 停机后状态仍可读（修复点）。
    assert unclaimed_sum >= 0
    # 恒等式：状态累计 - 账目累计 == 未认领合计。这是同一机制的两种读法。
    assert status["detection_dropped"] - ledger_drops == unclaimed_sum, (
        status["detection_dropped"], ledger_drops, unclaimed_sum)
    # 停机残余通常不为零；若恰为零则本用例对该次运行无鉴别力，但恒等式仍成立。
    if unclaimed_sum > 0:
        # 残余确实**没有**进账目——这正是"下界"的含义，不是缺陷。
        assert ledger_drops < status["detection_dropped"]


def test_landed_record_unclaimed_drops_is_status_minus_ledger(record):
    """落盘记录里"未认领丢弃"必须等于 进程级丢弃 - 事件账目丢弃。

    上一轮记录的核心数字是 **302**（运行中最后一个采样点的未认领数），
    停机后 final_status 变成 304——多出的 2 条是收尾窗口里丢的、同样没有
    事件可归属。这是**修复前**的事实，历史记录不回填。
    """
    series = record["time_series"]
    assert series, "落盘记录没有时间序列"
    last = series[-1]
    final = record["final_status"]
    ledger = record["ledger_census"]

    assert last["unclaimed_detection_drops"] == 302, (
        "落盘记录的未认领丢弃数变了（%r）：以记录为准重新定性"
        % (last["unclaimed_detection_drops"],))
    assert last["detection_dropped"] == 481
    assert ledger["detection_drops"] == 179
    assert last["detection_dropped"] - ledger["detection_drops"] == 302

    # 停机窗口的残余：final_status 比最后一个运行中样本多 2。
    assert final["detection_dropped"] - last["detection_dropped"] == 2
    assert final["unclaimed_detection_drops"] == 304
    assert final["detection_dropped"] - ledger["detection_drops"] == 304

    # 账目里确实有事件认领了丢弃，否则"未认领"没有对比意义。
    assert ledger["gap_kinds"].get("detection_dropped", 0) == 6
    assert ledger["events_incomplete"] == ledger["events"] == 11

    items = [item["item"] for item in record.get("visibility_gaps") or ()]
    assert "检测丢弃的未认领部分" in items


# ---------------------------------------------------------------------------
# 2) 检测队列实时深度：已修
# ---------------------------------------------------------------------------
def test_status_exposes_detection_queue_depth(tmp_path):
    """status() 现在逐相机报检测队列实时深度，且与内部 qsize 一致。"""
    runtime = _runtime(tmp_path)
    runtime.start()
    try:
        def _peaked():
            return any(state["queue"].qsize() >= runtime.DETECTION_QUEUE_SIZE
                       for state in runtime._detection_queues.values())

        assert _wait(_peaked, timeout=10.0), "检测队列从未填满"
        status = runtime.status()
        depth = {camera_id: state["queue"].qsize()
                 for camera_id, state in runtime._detection_queues.items()}
    finally:
        runtime.stop()

    assert runtime.DETECTION_QUEUE_SIZE == 2
    assert depth and max(depth.values()) >= 1
    assert "detection_queue_depth" in status, sorted(status)
    exposed = status["detection_queue_depth"]
    assert isinstance(exposed, dict) and exposed
    # 逐相机值必须与内部 qsize 完全相等（同源，不是另算）。
    for camera_id, value in depth.items():
        assert exposed.get(camera_id) == value, (camera_id, exposed, depth)
    # 累计丢弃数仍在（两项不能互相代替）。
    assert "detection_dropped" in status


def test_idle_camera_reports_none_not_zero(tmp_path):
    """从未建检测队列的相机给 None，不编 0。

    编 0 会把"还没起检测"说成"队列很空"，那是另一种假健康。
    """
    runtime = _runtime(tmp_path, cameras=2, camera_ids=("cam1",))
    runtime.start()
    try:
        assert _wait(
            lambda: any(state["queue"].qsize() >= 0
                        for state in runtime._detection_queues.values()),
            timeout=10.0)
        status = runtime.status()
    finally:
        runtime.stop()

    exposed = status.get("detection_queue_depth") or {}
    # 有队列的相机：深度是整数；没队列的相机：None。
    assert exposed.get("cam1") is not None
    assert isinstance(exposed.get("cam1"), int)
    assert "cam_idle" in exposed, "未覆盖所有已配置相机：%r" % (exposed,)
    assert exposed["cam_idle"] is None, (
        "未建队列的相机给了 %r，应给 None（不编 0）" % (exposed["cam_idle"],))


def test_landed_record_documents_missing_depth_field_history(record):
    """落盘记录（修复前那次）里确实没有深度字段——历史事实必须保持可读。

    修复已把 detection_queue_depth 加进 status()，但**落盘记录不能被倒填**：
    它是修复前那次运行的产物，记录里"当时没有这个字段"就是当时的真实状态。
    本用例固定这段历史，同时断言新字段在**当前产品**里确实已存在。
    """
    keys = record["final_status_keys"]
    assert "detection_dropped" in keys
    assert not [key for key in keys if "queue" in key or "depth" in key], (
        "落盘记录被改写了：它是修复前的产物，不该含深度字段")
    assert len(keys) == 16, "状态键集变了（%d 个）：重新核对缺口清单" % (
        len(keys),)
    # 但当前生产状态必须有（修复已落地）。
    from scam.nvr_runtime import ConvergenceRuntime
    assert hasattr(ConvergenceRuntime, "_detection_queue_depths")
    # 瞬时深度在 3 秒采样下几乎采不到——记录自己给出的实测形状。
    series = record["time_series"]
    nonzero = [row["at_s"] for row in series
               if any(int(value or 0) > 0
                      for value in (row["detection_queue_depth"] or {}).values())]
    assert len(series) == 30
    assert len(nonzero) == 4, (
        "非零深度采样点数变了（%r）：抽样形状变化，需重新解释" % (nonzero,))
    gaps = [item["item"] for item in record.get("visibility_gaps") or ()]
    assert "检测队列实时深度" in gaps


# ---------------------------------------------------------------------------
# 3) understanding.merged：已修
# ---------------------------------------------------------------------------
def test_merged_initialized_to_zero(tmp_path):
    """合并类计数现在都有显式 0 初值（键存在且为 0）。

    修复前它们是**懒创建**的：从未合并时 status() 里根本没有该键，
    .get() 读作 None，与 submitted/ok 的 0 语义不一致。
    """
    from scam.understanding_worker import UnderstandingWorker

    worker = UnderstandingWorker(str(tmp_path / "e.db"), _StubProvider(),
                                 model_ref="stub:p67")
    try:
        status = worker.status()
    finally:
        worker.close()

    # 与 submitted/ok 一样有显式 0 初值的字段。
    for key in ("submitted", "dropped", "ok", "failed"):
        assert key in status and status[key] == 0, key
    # 修复点：合并类计数也有显式 0 初值（不再靠懒创建）。
    for key in ("merged", "merged_close", "evicted"):
        assert key in status, (
            "%s 仍缺显式 0 初值：缺口 3 未落地" % (key,))
        assert status[key] == 0, (key, status[key])
    # 下游现在能只凭字段区分「没有合并」（0）与「字段缺失」（不会发生）。
    assert status["queued"] == 0 and status["deferred"] == 0


def test_merged_increments_from_zero_after_real_merge(tmp_path):
    """真的发生一次同事件合并后，merged 从 0 变成 1（初始化没破坏 +1）。

    这一条是上一条的**行为回归**：初值补了 0，但发生时仍然必须递增。
    走的是生产提交/合并路径（UnderstandingWorker.submit）。
    """
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    from scam.understanding_worker import UnderstandingWorker

    db = str(tmp_path / "merge.db")
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [decision.event_id for decision in decisions
                    if decision.action == "opened"][-1]
        store.conn.commit()

    def frame(value):
        return np.full((360, 640, 3), value, dtype=np.uint8)

    worker = UnderstandingWorker(db, _StubProvider(delay_s=0.8), model_ref="m")
    try:
        assert worker.status()["merged"] == 0, "初值不是 0"
    finally:
        pass
    worker.start()
    try:
        assert worker.submit(event_id, frame(1), frames=[frame(1)]) is True
        time.sleep(0.2)                     # 让第一次调用进入执行
        assert worker.submit(event_id, frame(2), frames=[frame(2)]) is True
        assert worker.submit(event_id, frame(3), frames=[frame(3)]) is True
        assert _wait(lambda: worker.status().get("ok", 0) >= 2, timeout=20.0)
        status = worker.status()
    finally:
        worker.close()

    assert status["merged"] >= 1, "合并发生了却没有递增 merged"
    assert status["submitted"] >= 1 and status["ok"] >= 1


def test_landed_record_merged_is_null_everywhere(record):
    """落盘记录（修复前）的每个采样点与 final_status 里 merged 都读作 null。

    这是修复前的真实读法，历史记录不回填。
    """
    series = record["time_series"]
    assert [row["understanding"].get("merged") for row in series] == \
        [None] * len(series), "落盘记录里 merged 不再是 null：历史被改写了"
    assert record["final_status"]["understanding"].get("merged") is None
    # 同一类的 merged_close 在样本里也从未出现（当时是懒创建字段）。
    for row in series:
        assert "merged_close" not in row["understanding"]
    gaps = [item["item"] for item in record.get("visibility_gaps") or ()]
    assert "同事件合并计数未初始化" in gaps


# ---------------------------------------------------------------------------
# 4) 定性产物的结构与口径
# ---------------------------------------------------------------------------
def test_gaps_json_structure(gaps):
    """work/p67-longrun-gaps.json 的结构与三项定性必须齐全。"""
    assert gaps["schema"] == "p67-longrun-gaps/1"
    assert _norm(gaps["source_record"]) == RECORD_REL
    assert isinstance(gaps["limitations"], list) and gaps["limitations"]
    assert any("桩" in line for line in gaps["limitations"]), (
        "必须显式声明 provider 是桩")
    # 必须显式说明修复来自并行工作，不是本子任务所写。
    assert any("并行" in line or "没有写 scam/" in line
               for line in gaps["limitations"]), (
        "必须如实声明本子任务没有写 scam/")

    items = gaps["items"]
    assert [item["id"] for item in items] == list(ITEM_IDS)
    for item in items:
        assert item["classification"] in CLASSIFICATIONS
        assert isinstance(item["evidence"], dict) and item["evidence"]
        assert isinstance(item["fix_plan"], dict)
        assert item["fix_plan"]["file"] and item["fix_plan"]["function"]
        assert item["fix_plan"]["how"], "修复位置必须写到可执行的粒度"
        assert isinstance(item["impact"], str) and item["impact"]
        # 修复前/修复后两套观测必须分开记录，不能只留一份。
        assert isinstance(item["observed_before_fix"], dict)
        assert item["observed_before_fix"]
        assert isinstance(item["observed_after_fix"], dict)
        assert item["observed_after_fix"]
        assert isinstance(item["resolved_this_round"], dict)

    by_id = {item["id"]: item for item in items}
    # 第 1 项：可见性已修 + 归属仍是天然下界 → both（不能写成 fixed）。
    first = by_id["unclaimed_detection_drops"]
    assert first["classification"] == "both"
    assert first["resolved_this_round"]["visibility"] is True
    assert first["resolved_this_round"]["attribution"] is False, (
        "归属那一半未被修复：不能写成已闭合")
    # 第 2、3 项：纯上报/初始化遗漏，已修。
    assert by_id["detection_queue_depth_missing"]["classification"] == "fixed"
    assert by_id["merged_counter_not_initialized"]["classification"] == "fixed"

    # 修复计划指向真实存在的文件。
    allowed_files = {
        "unclaimed_detection_drops": "scam/nvr_runtime.py",
        "detection_queue_depth_missing": "scam/nvr_runtime.py",
        "merged_counter_not_initialized": "scam/understanding_worker.py",
    }
    for item_id, path in allowed_files.items():
        assert by_id[item_id]["fix_plan"]["file"] == path
        assert os.path.isfile(path), "修复计划指向的文件不存在：%s" % (path,)

    # 不许把"已验证无收益"之类的结论写进来（本线只做缺口定性）。
    blob = json.dumps(gaps, ensure_ascii=False)
    assert "已经证明" not in blob
    assert "已经证明 L2 没有收益" not in blob


def test_gaps_json_declares_evidence_class(gaps, record):
    """证据类别必须写明：落盘记录 + 独立核验，且不是理解质量证据。"""
    assert gaps["evidence_class"] == (
        "landed_record_plus_independent_verification")
    # 落盘记录本身也必须标成"桩 provider + 真实录像"，两份记录口径一致。
    assert record["evidence_class"] == "stub_provider_real_video"
    assert record["inputs"]["stub_model_ref"].startswith("stub:")
    # 本文件与两份记录都不含理解质量结论。
    assert any("不是理解质量证据" in line or "不评估理解质量" in line
               for line in gaps["limitations"])
    blob = json.dumps(gaps, ensure_ascii=False)
    for forbidden in ("已经证明 L2 没有收益", "无收益"):
        assert forbidden not in blob


def test_post_fix_note_keeps_history_and_open_items(gaps):
    """post_fix_note 必须同时写清：历史不回填、记录脚本未同步、什么是未闭合的。"""
    note = gaps["post_fix_note"]
    assert isinstance(note, dict)
    assert "p66-longrun-record.json" in note["history_not_backfilled"]
    assert "不回填" in note["history_not_backfilled"] or \
        "保持原样" in note["history_not_backfilled"]
    # 记录脚本的 _sample() 还没导出新字段，这个不一致必须写明。
    assert "_sample()" in note["record_schema_not_yet_followed"]
    # 未闭合项必须明说：归属那一半仍是下界。
    assert "下界" in note["what_remains_open"]
    assert "归属" in note["what_remains_open"]


# ---------------------------------------------------------------------------
# 5) 积压与错配：以落盘记录为准
# ---------------------------------------------------------------------------
def test_backlog_numbers_match_landed_record(gaps, record):
    """积压/错配的对照数字必须以落盘记录为准，且逐项对得上。"""
    backlog = gaps["backlog_and_mismatch"]
    assert _norm(backlog["authoritative"]) == RECORD_REL
    landed = backlog["landed_record"]
    series = record["time_series"]
    last = series[-1]
    final = record["final_status"]
    ledger = record["ledger_census"]

    assert landed["run"]["wall_s"] == record["run"]["wall_s"]
    assert landed["run"]["samples"] == record["run"]["samples"] == len(series)
    assert landed["peak_queued"] == max(
        int((row["understanding"] or {}).get("queued") or 0)
        for row in series)
    assert landed["peak_deferred"] == max(
        int((row["understanding"] or {}).get("deferred") or 0)
        for row in series)
    assert landed["understanding_final"] == final["understanding"]
    assert landed["evicted_final"] == final["understanding"]["evicted"] == 2
    assert landed["ledger_evicted_materials"] == ledger["evicted_materials"]
    assert (landed["gap_material_evicted_from_queue"]
            == ledger["gap_kinds"]["material_evicted_from_queue"])
    assert landed["detection_dropped_last_inrun_sample"] == \
        last["detection_dropped"]
    assert landed["detection_dropped_final"] == final["detection_dropped"]
    assert landed["ledger_detection_drops"] == ledger["detection_drops"]
    assert landed["unclaimed_last_inrun_sample"] == \
        last["unclaimed_detection_drops"]
    assert landed["unclaimed_final"] == final["unclaimed_detection_drops"]
    assert landed["unassociated_last_inrun_sample"] == \
        last["unassociated_observations"]
    assert landed["unassociated_final"] == final["unassociated_observations"]
    assert landed["ledger_events"] == ledger["events"]
    assert landed["gated_skips"] == ledger["gated_skips"]
    assert landed["gap_kinds"] == ledger["gap_kinds"]
    assert landed["match_status_census"] == \
        record["match_status_census"]["census"]

    # 复跑必须如实列出（含修复前后两个阶段），并声明"以落盘记录为准"。
    reruns = backlog["rerun"]
    assert isinstance(reruns, list) and len(reruns) >= 2
    phases = {run["phase"] for run in reruns}
    assert "pre_fix" in phases and "post_fix" in phases, (
        "必须同时保留修复前与修复后的复跑，否则无法看出字段是否真的变了")
    for run in reruns:
        assert run["duration_s"] < record["run"]["wall_s"], (
            "复跑时段更长就不是抽样对照了")
        assert run["samples"] < record["run"]["samples"]
        for key in ("understanding_final", "peak_queued", "peak_deferred",
                    "ledger_events", "match_status_census"):
            assert key in run
    for run in reruns:
        if run["phase"] == "pre_fix":
            assert run["status_had_unclaimed_field"] is False
            assert run["status_had_depth_field"] is False
        else:
            assert run["status_had_unclaimed_field"] is True
            assert run["status_had_depth_field"] is True

    provenance = backlog["rerun_provenance"]
    assert provenance["params"]["duration_s"] < record["run"]["wall_s"]
    assert provenance["params"]["understand_max_queue"] == \
        record["inputs"]["understand_max_queue"]
    assert provenance["params"]["cameras"] == record["inputs"]["cameras"]
    assert "桩" in provenance["params"]["provider"]
    why = provenance["why_not_authoritative"]
    assert "有界抽样" in why and "落盘记录" in why and "权威" in why

    assert backlog["differences"], "必须写清差异原因，而不是只列两套数字"
    for difference in backlog["differences"]:
        assert difference["field"] and difference["reason"]
    assert "落盘记录是" in backlog["conclusion"]


def test_rerun_reproduces_structure_not_numbers(gaps, record):
    """复跑只承诺"结构可复现"：队列打满、挤出计数、缺口恒等式。

    任何与落盘记录不同的**计数**都不得被当成复现；这里只对结构性事实
    做断定，并且这些事实必须在落盘记录里也成立。
    """
    backlog = gaps["backlog_and_mismatch"]
    series = record["time_series"]
    cap = record["inputs"]["understand_max_queue"]

    # 结构事实 1：理解队列真的被打满过（不是恒 0 的假健康）。
    peak_queued = max(int((row["understanding"] or {}).get("queued") or 0)
                      for row in series)
    assert peak_queued == cap == backlog["landed_record"]["peak_queued"]

    # 结构事实 2：挤出计数与账目一致。
    assert (backlog["landed_record"]["evicted_final"]
            == backlog["landed_record"]["ledger_evicted_materials"])

    # 结构事实 3：每条复跑都满足"队列打满""状态丢弃 > 账目丢弃""恒等式成立"。
    for run in backlog["rerun"]:
        assert run["peak_queued"] == cap
        assert run["detection_dropped_final"] > run["ledger_detection_drops"], (
            "复跑里状态丢弃数不再大于账目：第 1 项的机制变了")
        assert (run["detection_dropped_final"] - run["ledger_detection_drops"]
                == run["unclaimed_final"]), (
            "%s 的未认领恒等式不成立" % (run["label"],))

    # 修复前后 merged 的读法必须不同（这正是第 3 项的证据）。
    for run in backlog["rerun"]:
        merged = run["understanding_final"].get("merged")
        if run["phase"] == "pre_fix":
            assert merged is None
        else:
            assert merged == 0, (
                "修复后 merged 应读到 0（不再键缺失），实际 %r" % (merged,))

    # 记录里同样必须成立这条恒等式（不是只有复跑成立）。
    assert (backlog["landed_record"]["detection_dropped_final"]
            - backlog["landed_record"]["ledger_detection_drops"]
            == backlog["landed_record"]["unclaimed_final"])

    # 结构事实 4：门控跳过数在同一段录像上完全一致，证明走同一条路径。
    assert all(run["gated_skips"] == record["ledger_census"]["gated_skips"]
               for run in backlog["rerun"])


# ---------------------------------------------------------------------------
# 6) 复跑数字的再生（显式开关；默认 skip，不进常规回归）
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_regenerate_rerun_numbers(tmp_path):
    """重跑一次 25 秒，核对结构性事实与"字段确实存在"仍成立。

    默认跳过：25 秒连续运行不适合进常规回归。这里的断言只针对**结构**
    （队列打满、挤出次数、未认领恒等式、新字段存在、merged 读 0），
    不重发任何具体计数——计数必须按时长解释，写死只会制造假约束。

        SCAM_P67_RERUN=1 python -m pytest -q tests/test_p67_longrun_gaps.py
    """
    if os.environ.get("SCAM_P67_RERUN") != "1":
        pytest.skip("需要 SCAM_P67_RERUN=1 才重跑 25 秒连续运行")
    # 复用上一轮长跑线的同一套生产路径（真实录像 + 真实检测器 + 桩 provider）。
    from test_p66_longrun_visibility import run_longrun

    record = _load(RECORD)
    gaps_data = _load(GAPS)
    cap = record["inputs"]["understand_max_queue"]

    directory = tmp_path / "rerun"
    directory.mkdir()
    result = run_longrun(os.fspath(directory), duration_s=25.0, sample_s=3.0,
                         retention_cfg={"high_watermark": 0.5})
    series = result["time_series"]
    last = series[-1]
    ledger = result["ledger_census"]
    understanding = last["understanding"] or {}

    assert max(int((row["understanding"] or {}).get("queued") or 0)
               for row in series) == cap
    assert understanding.get("evicted") == ledger["evicted_materials"]
    assert ledger["gap_kinds"].get("material_evicted_from_queue", 0) >= 1
    assert (last["detection_dropped"] - ledger["detection_drops"]
            == last["unclaimed_detection_drops"])
    assert last["detection_dropped"] > ledger["detection_drops"]
    assert understanding.get("merged") == 0, (
        "修复后 merged 应读到 0，实际 %r" % (understanding.get("merged"),))
    assert ledger["gated_skips"] == record["ledger_census"]["gated_skips"]
    # 修复落地后：状态键里必须有这两个新字段。
    keys = result["final_status_keys"]
    assert "detection_queue_depth" in keys
    # 注意：p66 的 _sample() 还没有导出 detection_drops_unclaimed，
    # 所以这里只核对键集，不核对 final_status 的值（见 post_fix_note）。
    assert gaps_data["post_fix_note"]["record_schema_not_yet_followed"]
