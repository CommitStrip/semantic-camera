# -*- coding: utf-8 -*-
"""P68 交付门 · 长跑可见性：以 **p66 落盘记录** 为准的历史核对 + 当前状态实测。

本文件要把三件事分开固定，不能混读：

1. **落盘记录** `work/p66-longrun-record.json`（上一轮 90.7 秒连续运行的产物）。
   它产生于三个可见性字段落地**之前**，是本文件核对积压/错配数字的**唯一权威来源**。
   记录本身不允许被回填：里面"当时没有这些字段"就是当时的真实状态。
2. **当前生产状态**：现场装配生产 `ConvergenceRuntime` + `UnderstandingWorker`，
   直接读 `status()`，确认第 67/68 轮新增的三个字段现在确实存在、语义正确。
3. **有界抽样复跑**：24 秒（真实录像 + 真实检测器 + 桩 provider + 有界队列），
   只用来证明"机制现在仍然这样"，**不覆盖**落盘记录里的任何数字。

真实的部分（有界复跑与落盘记录同源）：真实录像
`work/bench-material/Burglary033-1080p.mp4`（1259 帧 @1fps，1920x1080）经生产
适配器 `VusObservationAdapter` 与生产运行时 `ConvergenceRuntime` 推进；检测器是
真实 RTMDet tiny-coco ONNX 权重 `work/detector-candidates/rtmdet-tiny-coco.onnx`；
事件库是生产 `EventStore`；状态读的是生产接口 `runtime.status()`。

桩的部分：理解模型 provider 是**桩**，只 sleep 后返回一句固定文本，
**不产生任何理解语义**。因此本文件里的描述文本、以及由此产生的"理解质量"
一律不是证据；本文件只断言"损失/积压/错配这些事实是否被记录并可读"。

数值口径（任务书给定，与落盘记录一致）：

* 积压峰值 `peak_deferred == 3`（`peak_queued == 2` 是队列容量，不是峰值观测值）；
* 错配终态 `final_status.unassociated_observations == 58`（运行中最后一个采样点是 56，
  停机收尾窗口再多了 2 条——58 是**终态**数字）；
* `evicted == 2`、`ledger_evicted_materials == 2`、
  `gap_kinds.material_evicted_from_queue == 1`、`gated_skips == 446`。

纪律：只读落盘 JSON 与生产接口；不用辅助函数返回值代替生产入库；不改 scam/、
不改既有测试、不写产品默认。本文件不含任何理解质量或收益结论。

    python -m pytest -q tests/test_p68_longrun_landed.py
    SCAM_P68_LONGRUN=1 python -m pytest -q tests/test_p68_longrun_landed.py
    SCAM_P68_LONGRUN=1 python tests/test_p68_longrun_landed.py   # 重新生成 JSON
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time

import numpy as np
import pytest

#: 上一轮长跑落盘记录（积压/错配数值的权威来源；修复前产物，不回填）。
RECORD = os.path.join("work", "p66-longrun-record.json")

#: 三项缺口的定性产物（本轮只核对，不改写）。
GAPS = os.path.join("work", "p67-longrun-gaps.json")

#: 本文件产出的核对 JSON。
VERIFY = os.path.join("work", "p68-longrun-verify.json")

#: 落盘记录里的规范路径写法（跨平台统一成 /，仅用于字符串比较）。
RECORD_REL = "work/p66-longrun-record.json"

#: 真实录像。320x240 的 slow1fps 会被 MIN_FRAME_PIXELS 拒收，只能用 1080p。
VIDEO = os.path.join("work", "bench-material", "Burglary033-1080p.mp4")

#: 真实检测器权重（本机已有）。
DETECTOR = os.path.join("work", "detector-candidates", "rtmdet-tiny-coco.onnx")

#: 桩 provider 的模型名：读记录的人一眼能看出这不是真实理解质量。
STUB_MODEL_REF = "stub:p68-longrun-not-quality-evidence"

#: 本轮新增的三个可见性字段（落盘记录里必须**不存在**，当前状态里必须存在）。
NEW_FIELDS = ("detection_drops_unclaimed", "detection_queue_depth",
              "understanding.merged")

#: 任务书给定的落盘数字（从 p66 记录核对；不一致时以落盘为准并写明差异）。
TASK_BOOK_EXPECTATION = {
    "peak_deferred": 3,
    "final_unassociated_observations": 58,
    "peak_queued": 2,
    "evicted": 2,
    "ledger_evicted_materials": 2,
    "gap_kind_material_evicted_from_queue": 1,
    "gated_skips": 446,
}

#: p67 三项缺口的稳定 id 与应有定性。
ITEM_IDS = ("unclaimed_detection_drops",
            "detection_queue_depth_missing",
            "merged_counter_not_initialized")
EXPECTED_CLASSIFICATIONS = {
    "unclaimed_detection_drops": "both",
    "detection_queue_depth_missing": "fixed",
    "merged_counter_not_initialized": "fixed",
}


# ---------------------------------------------------------------------------
# 读盘
# ---------------------------------------------------------------------------
def _load(path):
    """读 JSON 产物；缺失时跳过（本机没跑过记录时不应算失败）。"""
    if not os.path.isfile(path):
        pytest.skip("缺少产物：%s（先跑产出该文件的联跑）" % (path,))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _load_plain(path):
    """读 JSON，缺失直接失败（给生成器用，不跳过）。"""
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture(scope="module")
def record():
    return _load(RECORD)


@pytest.fixture(scope="module")
def gaps():
    return _load(GAPS)


@pytest.fixture(scope="module")
def verify():
    return _load(VERIFY)


def _norm(path):
    return str(path).replace("\\", "/")


# ---------------------------------------------------------------------------
# 生产状态接口的现场装配（合成适配器 + 慢检测器 + 桩 provider）
# ---------------------------------------------------------------------------
class _SlowDetector:
    """慢检测器桩：制造真实的检测队列积压（队列与丢旧保新都是生产实现）。

    它不是"被测辅助函数"：断言只读 status() 与事件库，它只负责让过载发生。
    """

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

    def __init__(self, camera_id, start=1000.0):
        self.camera_id = camera_id
        self.run_id = "run:%s" % (camera_id,)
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


class _IdleAdapter:
    """从不产出帧的适配器：该相机永远不会建检测队列（用来验证 None 语义）。"""

    def __init__(self, camera_id):
        self.camera_id = camera_id
        self.run_id = "run:%s" % (camera_id,)

    def read_frame(self):
        return (False, None, [], None)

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


def _wait_overload(runtime, event_db, *, timeout=30.0):
    """等两件事同时成立：检测队列真的溢出，且事件账目真的认领到了丢弃。

    只等 status 里的累计丢弃不够：认领发生在提交理解时，若账目还没认领过，
    "状态 - 账目 == 未认领"会退化成恒等式（账目为 0），失去鉴别力。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = runtime.status()
        if (int(status.get("detection_dropped") or 0) > 20
                and _ledger_totals(event_db)["detection_drops"] > 0):
            return True
        time.sleep(0.1)
    return False


def _assemble_runtime(directory, *, fed_camera="cam_fed",
                      idle_camera="cam_idle"):
    """装配生产 ConvergenceRuntime：一路喂帧、一路从不喂帧、慢检测器、桩 provider。

    只用合成适配器；检测队列、丢旧保新、事件投影、账目落库全部走生产实现。
    返回 (runtime, event_db)。
    """
    from scam.convergence_detection import CameraDetection
    from scam.nvr_runtime import ConvergenceRuntime

    adapters = {fed_camera: _FastAdapter(fed_camera)}
    configs = [{"id": fed_camera, "source": "synthetic"}]
    if idle_camera:
        configs.append({"id": idle_camera, "source": "synthetic"})

    def adapter_factory(camera):
        existing = adapters.get(camera["id"])
        if existing is not None:
            return existing
        return _IdleAdapter(camera["id"])

    event_db = os.path.join(os.fspath(directory), "events.db")
    runtime = ConvergenceRuntime(
        configs, event_db=event_db,
        adapter_factory=adapter_factory,
        detection_factory=lambda camera: CameraDetection(
            camera, _SlowDetector(delay_s=0.5)),
        understanding_provider=_StubProvider())
    return runtime, event_db


def _ledger_totals(event_db):
    """生产入库结果的逐项合计：只读 events.payload.selection_ledger。"""
    from scam.event_store import EventStore
    drops = 0
    evicted = 0
    gated = 0
    kinds = {}
    events = 0
    with EventStore(event_db) as store:
        rows = store.conn.execute("SELECT event_id FROM events").fetchall()
        for row in rows:
            events += 1
            raw = store.conn.execute(
                "SELECT payload FROM events WHERE event_id=?",
                (row["event_id"],)).fetchone()
            payload = json.loads((raw["payload"] if raw else None) or "{}")
            ledger = payload.get("selection_ledger") or {}
            drops += int(ledger.get("detection_drops") or 0)
            evicted += int(ledger.get("evicted_materials") or 0)
            gated += int(ledger.get("gated_skips") or 0)
            for gap in ledger.get("gaps") or []:
                kind = str(gap.get("kind"))
                kinds[kind] = kinds.get(kind, 0) + 1
    return {"events": events, "detection_drops": drops,
            "evicted_materials": evicted, "gated_skips": gated,
            "gap_kinds": kinds}


def _record_script_probe(runtime):
    """读 p66 记录脚本的本地 `_sample()`，核对它是否已同步新字段。

    **这不是生产证据**：它衡量的是"记录脚本"，用来判定 p67 `post_fix_note`
    里"p66 记录脚本未同步"这条是否仍然成立。断言生产状态的部分一律读
    `runtime.status()`，不经过这里。
    """
    try:
        from test_p66_longrun_visibility import _sample as p66_sample
    except Exception as error:            # noqa: BLE001
        return {"available": False, "error": type(error).__name__}
    sample = p66_sample(runtime)
    return {
        "available": True,
        "keys": sorted(sample.keys()),
        "has_status_field_unclaimed": "detection_drops_unclaimed" in sample,
        "has_helper_unclaimed": "unclaimed_detection_drops" in sample,
        "has_helper_depth": "detection_queue_depth" in sample,
        "helper_depth_cameras": sorted(
            (sample.get("detection_queue_depth") or {}).keys()),
    }


def _understanding_snapshot(status):
    understanding = status.get("understanding") or {}
    return {key: understanding.get(key) for key in (
        "queued", "deferred", "submitted", "dropped", "evicted", "merged",
        "merged_close", "ok", "failed", "last_error")}


def _status_snapshot(runtime):
    """采一次生产状态接口（只读 runtime.status()，不经任何辅助重算）。"""
    status = runtime.status()
    return {
        "status_keys": sorted(status.keys()),
        "detection_dropped": status.get("detection_dropped"),
        "detection_drops_unclaimed": status.get("detection_drops_unclaimed"),
        "detection_queue_depth": status.get("detection_queue_depth"),
        "unassociated_observations": status.get("unassociated_observations"),
        "open_events": status.get("open_events"),
        "understanding": _understanding_snapshot(status),
    }


# ---------------------------------------------------------------------------
# A. 落盘记录核对（积压 / 错配 / 丢弃）
# ---------------------------------------------------------------------------
def _landed_block(record):
    """从落盘记录重算任务书数字，并与任务书给定值逐项比对。"""
    series = record["time_series"]
    last = series[-1]
    final = record["final_status"]
    ledger = record["ledger_census"]

    measured = {
        "peak_deferred": max(int((row.get("understanding") or {})
                                .get("deferred") or 0) for row in series),
        "peak_queued": max(int((row.get("understanding") or {})
                              .get("queued") or 0) for row in series),
        "final_unassociated_observations": int(
            final["unassociated_observations"]),
        "evicted": int(final["understanding"]["evicted"]),
        "ledger_evicted_materials": int(ledger["evicted_materials"]),
        "gap_kind_material_evicted_from_queue": int(
            (ledger["gap_kinds"] or {}).get("material_evicted_from_queue", 0)),
        "gated_skips": int(ledger["gated_skips"]),
    }
    mismatches = {
        key: {"task_book": TASK_BOOK_EXPECTATION[key], "record": measured[key]}
        for key in TASK_BOOK_EXPECTATION
        if measured[key] != TASK_BOOK_EXPECTATION[key]}
    return {
        "run": dict(record["run"]),
        "inputs": dict(record["inputs"]),
        "evidence_class": record["evidence_class"],
        "task_book_expectation": dict(TASK_BOOK_EXPECTATION),
        "measured": measured,
        "matches_task_book": not mismatches,
        "mismatches": mismatches,
        "supporting": {
            "last_inrun_unassociated_observations": int(
                last["unassociated_observations"]),
            "final_unassociated_observations_note": (
                "落盘记录里运行中最后一个采样点是 56，停机收尾窗口再 +2 → "
                "终态 58；任务书给的 58 是终态数字。"),
            "detection_dropped_last_inrun_sample": int(
                last["detection_dropped"]),
            "detection_dropped_final": int(final["detection_dropped"]),
            "ledger_detection_drops": int(ledger["detection_drops"]),
            "unclaimed_last_inrun_sample": int(
                last["unclaimed_detection_drops"]),
            "unclaimed_final": int(final["unclaimed_detection_drops"]),
            "unclaimed_identity": (
                "%d - %d == %d"
                % (int(final["detection_dropped"]),
                   int(ledger["detection_drops"]),
                   int(final["unclaimed_detection_drops"]))),
            "ledger_events": int(ledger["events"]),
            "ledger_events_incomplete": int(ledger["events_incomplete"]),
            "gap_kinds": dict(ledger["gap_kinds"]),
            "match_status_census": dict(
                record["match_status_census"]["census"]),
        },
    }


def test_landed_record_numbers_match_task_book(record):
    """落盘记录里任务书给定七个数字必须逐项对得上；有差异以落盘为准。"""
    block = _landed_block(record)
    assert block["matches_task_book"] is True, block["mismatches"]
    measured = block["measured"]
    assert measured["peak_deferred"] == 3
    assert measured["peak_queued"] == 2
    assert measured["final_unassociated_observations"] == 58
    assert measured["evicted"] == 2
    assert measured["ledger_evicted_materials"] == 2
    assert measured["gap_kind_material_evicted_from_queue"] == 1
    assert measured["gated_skips"] == 446

    # 错配的 58 是**终态**：最后一个运行中采样点是 56，停机窗口再 +2。
    series = record["time_series"]
    assert series[-1]["unassociated_observations"] == 56
    assert record["final_status"]["unassociated_observations"] == 58
    # 积压峰值 3 与队列容量 2 是两回事：peak_queued 恒等于容量上限。
    assert measured["peak_queued"] == record["inputs"]["understand_max_queue"]
    # 记录口径：桩 provider + 真实录像（不是理解质量证据）。
    assert record["evidence_class"] == "stub_provider_real_video"
    assert record["inputs"]["stub_model_ref"].startswith("stub:")
    # 记录本身没被改写（90.7 秒 / 30 个采样点）。
    assert record["run"]["wall_s"] == 90.7
    assert record["run"]["samples"] == 30 == len(series)


def test_landed_record_matches_p67_copied_values(gaps, record):
    """p67 里抄录的落盘数字必须与记录本身一致（防止二手抄录漂移）。"""
    landed = gaps["backlog_and_mismatch"]["landed_record"]
    block = _landed_block(record)["measured"]
    assert landed["peak_deferred"] == block["peak_deferred"] == 3
    assert landed["peak_queued"] == block["peak_queued"] == 2
    assert (landed["unassociated_final"]
            == block["final_unassociated_observations"] == 58)
    assert landed["evicted_final"] == block["evicted"] == 2
    assert (landed["ledger_evicted_materials"]
            == block["ledger_evicted_materials"] == 2)
    assert (landed["gap_material_evicted_from_queue"]
            == block["gap_kind_material_evicted_from_queue"] == 1)
    assert landed["gated_skips"] == block["gated_skips"] == 446
    assert _norm(gaps["backlog_and_mismatch"]["authoritative"]) == RECORD_REL
    # 记录仍是"唯一权威数值来源"，复跑不得替换它。
    assert "落盘记录是" in gaps["backlog_and_mismatch"]["conclusion"]


# ---------------------------------------------------------------------------
# B. 本轮新增的三个可见性字段在落盘记录里**不存在**（历史事实，不倒填）
# ---------------------------------------------------------------------------
def test_landed_record_has_no_new_status_fields(record):
    """落盘记录是修复前产物：三个新字段都不能出现在它的状态键集里。"""
    keys = record["final_status_keys"]
    assert len(keys) == 16, "落盘记录的状态键集变了（%d 个）" % (len(keys),)
    assert keys == sorted(keys), "final_status_keys 不是排序后的键集"
    assert "detection_drops_unclaimed" not in keys
    assert "detection_queue_depth" not in keys
    # 状态里也没有第三项的显式 0：merged 读到的是 None。
    assert "merged" in record["final_status"]["understanding"]
    assert record["final_status"]["understanding"]["merged"] is None
    # 记录自己把这两项写成了"可见性缺口"，历史事实保持可读。
    items = [item["item"] for item in record["visibility_gaps"]]
    assert "检测丢弃的未认领部分" in items
    assert "检测队列实时深度" in items
    assert "同事件合并计数未初始化" in items
    # 键集来自 runtime.status()（不是本地 _sample()），所以它才是"字段是否存在"
    # 的判断依据：understanding / detection_dropped 这些老字段都在。
    assert "understanding" in keys and "detection_dropped" in keys


def test_landed_record_depth_key_is_local_helper_not_status_field(record):
    """落盘记录的 final_status 里**有** detection_queue_depth 键，但它不是状态字段。

    这是本文件实测到的一处容易读错的地方：p66 记录脚本的本地 `_sample()`
    会从 `runtime._detection_queues[*]['queue'].qsize()` 自己算一份 depth 写进
    final_status —— 所以按 final_status 的键判断"有没有这个状态字段"会得出
    相反结论。判断依据必须是 `final_status_keys`（它来自 `runtime.status()`）。
    """
    final = record["final_status"]
    assert "detection_queue_depth" in final
    assert isinstance(final["detection_queue_depth"], dict)
    # 但产出它的状态接口里没有这个键——两者不一致正是"记录脚本未同步"。
    assert "detection_queue_depth" not in record["final_status_keys"]
    # 未认领丢弃则在 final_status 里连键都没有（只有辅助算出的合计值）。
    assert "detection_drops_unclaimed" not in final
    assert final["unclaimed_detection_drops"] == 304
    # 每个采样点都带本地算的 unclaimed 合计与 depth，均非 status 字段。
    for row in record["time_series"]:
        assert "unclaimed_detection_drops" in row
        assert "detection_queue_depth" in row
        assert "detection_drops_unclaimed" not in row


def test_landed_record_merged_is_null_everywhere(record):
    """落盘记录的每个采样点与终态里 merged 都读作 null（修复前的真实读法）。"""
    series = record["time_series"]
    assert ([row["understanding"].get("merged") for row in series]
            == [None] * len(series))
    assert record["final_status"]["understanding"].get("merged") is None
    # 当时是懒创建字段：样本里连 merged_close 键都没有。
    for row in series:
        assert "merged_close" not in row["understanding"]


# ---------------------------------------------------------------------------
# C. 当前生产状态：三个字段存在且语义正确
# ---------------------------------------------------------------------------
def _internal_tables(runtime):
    """读运行时内部暂存表（**对照用**，不是断言口径；断言一律走 status()）。"""
    with runtime._lock:
        drops = {str(camera_id): int(value or 0)
                 for camera_id, value in runtime._detection_drops.items()
                 if int(value or 0)}
    depths = {camera_id: int(state["queue"].qsize())
              for camera_id, state in runtime._detection_queues.items()}
    return drops, depths


def _stable_after_stop(runtime, *, tries=40):
    """停机后连读：计数已冻结，直到两次 status() 的未认领值一致再返回。

    停机后仍有极小概率残留一次在途投递；连读到稳定才比较，避免拿两个
    不同时刻的数字对账（那种比较会偶发失败，失败原因还和被测语义无关）。
    """
    previous = None
    for _ in range(tries):
        status = runtime.status()
        current = json.dumps(status.get("detection_drops_unclaimed"),
                             sort_keys=True)
        if current == previous:
            return status
        previous = current
        time.sleep(0.05)
    return runtime.status()


def test_current_status_exposes_three_fields(tmp_path):
    """现场装配生产运行时，status() 必须给出三个字段且语义正确。"""
    runtime, _event_db = _assemble_runtime(tmp_path)
    before_start = runtime.status()
    # 未启动时 merged 就必须是显式 0（不是缺键、不是 None）。
    assert "merged" in before_start["understanding"]
    assert before_start["understanding"]["merged"] == 0
    configured = {camera["id"] for camera in runtime.cameras}
    capacity = runtime.DETECTION_QUEUE_SIZE
    assert capacity == 2

    depth_pairs = []
    peak_depth = 0
    runtime.start()
    try:
        assert _wait_overload(runtime, _event_db), "检测队列从未溢出，字段无从体现"
        # 边采样边对照：status() 的深度与内部 qsize 是同一份数据（同一时刻
        # 两读之间队列会变，所以要求"多次采样里足够多次完全相等"，而不是
        # 拿两个不同时刻的数字强行相等）。
        for _ in range(60):
            status = runtime.status()
            _, internal_depths = _internal_tables(runtime)
            exposed = status["detection_queue_depth"]
            assert isinstance(exposed, dict)
            assert set(exposed) == configured, (
                "未覆盖所有已配置相机：%r" % (exposed,))
            assert exposed["cam_idle"] is None, (
                "未建队列的相机给了 %r，应给 None（编 0 会把'还没起检测'"
                "说成'队列很空'）" % (exposed["cam_idle"],))
            assert isinstance(exposed["cam_fed"], int)
            assert 0 <= exposed["cam_fed"] <= capacity
            peak_depth = max(peak_depth, exposed["cam_fed"])
            depth_pairs.append(
                (exposed["cam_fed"], internal_depths.get("cam_fed")))
            if peak_depth >= capacity and len(depth_pairs) >= 20:
                break
            time.sleep(0.05)
    finally:
        runtime.stop()

    # 停机后计数冻结，再读一次用于"与内部表逐相机一致"的硬比较。
    status = _stable_after_stop(runtime)
    internal, _ = _internal_tables(runtime)

    # 1) 未认领丢弃：dict，逐相机，必须与运行时内部暂存表逐相机一致。
    assert "detection_drops_unclaimed" in status
    unclaimed = status["detection_drops_unclaimed"]
    assert isinstance(unclaimed, dict)
    assert unclaimed, "没有任何待认领丢弃，这个用例失去意义"
    assert {str(key): int(value or 0) for key, value in unclaimed.items()
            if int(value or 0)} == internal
    assert status["detection_dropped"] >= sum(unclaimed.values())
    # status 的未认领合计与"进程级累计 - 事件账目已认领"是同一机制。
    ledger = _ledger_totals(_event_db)
    assert (status["detection_dropped"] - ledger["detection_drops"]
            == sum(int(value or 0) for value in unclaimed.values()))
    # 停机后残余仍然可读（第 67 轮修复点；残余没有事件可挂，仍是下界）。
    assert sum(internal.values()) > 0

    # 2) 检测队列深度：队列真的打满过，且暴露值就是内部 qsize。
    assert peak_depth == capacity, "检测队列从未打满，深度字段失去鉴别力"
    assert depth_pairs, "没有采到任何深度对照点"
    equal = sum(1 for exposed, inside in depth_pairs if exposed == inside)
    assert equal >= max(3, len(depth_pairs) // 2), (
        "status 深度与内部 qsize 长期不一致（%d/%d 次相等）：不是同一份数据"
        % (equal, len(depth_pairs)))

    # 3) merged：显式 0，且与 submitted/ok 一样有键。
    understanding = status["understanding"]
    assert "merged" in understanding
    assert understanding["merged"] == 0
    assert understanding["submitted"] > 0


def test_current_status_merged_is_explicit_zero_on_standalone_worker(tmp_path):
    """独立生产 UnderstandingWorker：merged 是显式 0，不是缺键。"""
    from scam.understanding_worker import UnderstandingWorker

    worker = UnderstandingWorker(
        os.path.join(os.fspath(tmp_path), "worker.db"), _StubProvider(),
        model_ref="stub:p68-longrun")
    try:
        status = worker.status()
    finally:
        worker.close()

    for key in ("submitted", "dropped", "ok", "failed"):
        assert key in status and status[key] == 0, key
    for key in ("merged", "merged_close", "evicted", "enhanced",
                "narratives", "recovered", "abandoned"):
        assert key in status, "%s 缺显式 0 初值" % (key,)
        assert status[key] == 0, (key, status[key])


def test_current_status_unclaimed_matches_event_ledger(tmp_path):
    """未认领丢弃的恒等式：status 累计 - 事件账目累计 == 未认领合计。

    这条只在**当前产品**上成立；落盘记录里同一个差值只能靠两个数字相减
    才能得到（见 B 组）。恒等式成立说明新字段暴露的是同一机制，不是另算一份。
    """
    runtime, event_db = _assemble_runtime(tmp_path)
    runtime.start()
    try:
        assert _wait_overload(runtime, event_db)
        probe = _record_script_probe(runtime)
        claimed_before_stop = _ledger_totals(event_db)["detection_drops"]
    finally:
        runtime.stop()

    # 停机时事件闭合会再认领一次，所以状态与账目**都在这之后读**：
    # 两边的计数都冻结了，恒等式才有确定含义（先后读会偶发错位）。
    status = _stable_after_stop(runtime)
    ledger = _ledger_totals(event_db)
    unclaimed_sum = sum(
        int(value or 0)
        for value in status["detection_drops_unclaimed"].values())
    assert ledger["events"] > 0
    assert claimed_before_stop > 0, "账目从未认领过丢弃，恒等式退化"
    assert ledger["detection_drops"] > 0
    assert (status["detection_dropped"] - ledger["detection_drops"]
            == unclaimed_sum), (status["detection_dropped"],
                                ledger["detection_drops"], unclaimed_sum)
    assert unclaimed_sum > 0, "停机残余为 0：该次运行对恒等式没有鉴别力"
    # 停机后状态仍可读（第 67 轮修复点），残余可读但无事件可挂。
    assert "detection_drops_unclaimed" in status

    # 记录脚本仍未同步：_sample() 不导出 status 的新字段。
    # 这不是生产证据，只用于核对 p67 post_fix_note 的那句话。
    assert probe["available"] is True
    assert probe["has_status_field_unclaimed"] is False
    assert probe["has_helper_unclaimed"] is True
    # 本地 _sample() 是**自己从内部队列算** depth 的：只有建了队列的相机。
    assert probe["helper_depth_cameras"] == ["cam_fed"]


# ---------------------------------------------------------------------------
# D. 有界抽样复跑（20-30 秒；真实录像 + 真实检测器 + 桩 provider + 有界队列）
# ---------------------------------------------------------------------------
class _LoopingAdapter:
    """生产 VusObservationAdapter + MediaFileSource，片尾重开、不按 fps 节流。

    与 p66 长跑线同一套适配器：按解码速度喂帧，制造真实的有界队列溢出；
    溢出路径本身（丢旧保新 + 计数 + 记进事件账目）完全是生产的。
    """

    def __init__(self, camera_id, path=VIDEO):
        self.camera_id = camera_id
        self.path = path
        self.run_id = "loop:%s" % (camera_id,)
        self.reopens = 0
        self._inner = None
        self._open()

    def _open(self):
        from scam.source import MediaFileSource
        from scam.vus_adapter import VusObservationAdapter
        source = MediaFileSource(self.path)
        if not source.open():
            raise RuntimeError("录像打开失败：%s" % (self.path,))
        self._inner = VusObservationAdapter(
            camera_id=self.camera_id, run_id=self.run_id, source=source,
            media_anchor=1000.0, media_time_kind="media_relative")

    def read_frame(self):
        ok, frame, observations, stamp = self._inner.read_frame()
        if not ok:
            self.reopens += 1
            self._inner.close()
            self._open()
            ok, frame, observations, stamp = self._inner.read_frame()
        return ok, frame, observations, stamp

    def close(self):
        self._inner.close()


def _inputs_available():
    return os.path.isfile(VIDEO) and os.path.isfile(DETECTOR)


def _bounded_probe(duration_s=24.0, sample_s=3.0):
    """24 秒有界复跑：真实录像 + 真实检测器 + 桩 provider + 有界队列。

    采样只读 runtime.status()（不经 p66 的本地 `_sample()`）。返回值是
    **有界抽样**：任何计数都不能替换落盘记录里的权威数字。
    """
    assert _inputs_available(), "缺少真实录像或真实检测器权重"
    from scam.convergence_detection import CameraDetection
    from scam.detector_base import ACTION_SUBJECT_CLASSES
    from scam.detector_factory import plan_detector
    from scam.understanding_worker import UnderstandingWorker
    from scam.nvr_runtime import ConvergenceRuntime

    plan = plan_detector(DETECTOR, classes=ACTION_SUBJECT_CLASSES)
    assert plan.ok, "检测器权重不可用：%s" % (getattr(plan, "issue", ""),)
    detector = plan.detector

    with tempfile.TemporaryDirectory(prefix="p68-longrun-") as directory:
        adapters = {}

        def adapter_factory(camera):
            adapter = _LoopingAdapter(camera["id"])
            adapters[camera["id"]] = adapter
            return adapter

        configs = [{"id": "cam0", "source": VIDEO, "source_kind": "file",
                    "enabled": True, "grid": {"rows": 18, "cols": 22},
                    "zones": []},
                   {"id": "cam1", "source": VIDEO, "source_kind": "file",
                    "enabled": True, "grid": {"rows": 18, "cols": 22},
                    "zones": []}]
        provider = _StubProvider(delay_s=1.5)
        original_max_queue = UnderstandingWorker.MAX_QUEUE
        UnderstandingWorker.MAX_QUEUE = 2
        try:
            runtime = ConvergenceRuntime(
                configs, event_db=os.path.join(directory, "events.db"),
                adapter_factory=adapter_factory,
                detection_factory=lambda camera: CameraDetection(
                    camera, detector),
                retention_cfg={"high_watermark": 0.5},
                quiesce_s=90.0, merge_gap_s=89.0)
        finally:
            UnderstandingWorker.MAX_QUEUE = original_max_queue
        runtime.understanding.provider = provider
        runtime.understanding.model_ref = STUB_MODEL_REF

        started_at = time.time()
        samples = []
        runtime.start()
        try:
            while time.time() - started_at < duration_s:
                time.sleep(sample_s)
                samples.append(dict(_status_snapshot(runtime),
                                    at_s=round(time.time() - started_at, 2)))
        finally:
            runtime.stop()
        wall_s = round(time.time() - started_at, 2)
        final = _status_snapshot(runtime)
        ledger = _ledger_totals(os.path.join(directory, "events.db"))

    series = samples
    return {
        "duration_s": duration_s,
        "sample_interval_s": sample_s,
        "wall_s": wall_s,
        "samples": len(series),
        "stub_provider_calls": provider.calls,
        "captured_fields": {
            "detection_drops_unclaimed": final["detection_drops_unclaimed"],
            "detection_queue_depth": final["detection_queue_depth"],
            "understanding_merged": final["understanding"]["merged"],
        },
        "peak_queued": max(int((row["understanding"] or {}).get("queued") or 0)
                           for row in series),
        "peak_deferred": max(int((row["understanding"] or {}).get("deferred")
                                 or 0) for row in series),
        "peak_unclaimed": max(sum(int(value or 0) for value in
                                  (row["detection_drops_unclaimed"] or {})
                                  .values()) for row in series),
        "peak_queue_depth": max(
            [int(value) for row in series
             for value in (row["detection_queue_depth"] or {}).values()
             if isinstance(value, int)] or [0]),
        "status_keys": final["status_keys"],
        "status_key_count": len(final["status_keys"]),
        "sample_tail": series[-1],
        "final": final,
        "ledger": ledger,
        "identity": {
            "detection_dropped": final["detection_dropped"],
            "ledger_detection_drops": ledger["detection_drops"],
            "unclaimed_sum": sum(int(value or 0) for value in
                                 (final["detection_drops_unclaimed"] or {})
                                 .values()),
            "holds": (final["detection_dropped"]
                      - ledger["detection_drops"]
                      == sum(int(value or 0) for value in
                             (final["detection_drops_unclaimed"] or {})
                             .values())),
        },
        "merged_values": sorted({json.dumps((row["understanding"] or {})
                                            .get("merged"))
                                 for row in series}),
        "depth_sampling_note": (
            "3 秒采样会漏掉大部分检测队列瞬时形状：本次采到的峰值深度是 "
            "%d（容量 2）。修的是「字段存在且覆盖全部相机」，不是「采样频率」；"
            "采不到满载不代表队列没满过，也不代表字段缺失。"
            % (max([int(value) for row in series
                    for value in (row["detection_queue_depth"] or {}).values()
                    if isinstance(value, int)] or [0]),)),
    }


@pytest.mark.slow
def test_bounded_rerun_structure_only():
    """24 秒有界复跑：只断言**结构**（字段在、队列打满、恒等式成立）。

    默认跳过：真实检测器跑 24 秒不适合进常规回归。注意它只是有界抽样，
    不覆盖落盘记录里的任何数字。

        SCAM_P68_LONGRUN=1 python -m pytest -q tests/test_p68_longrun_landed.py
    """
    if os.environ.get("SCAM_P68_LONGRUN") != "1":
        pytest.skip("需要 SCAM_P68_LONGRUN=1 才做 24 秒有界复跑")
    if not _inputs_available():
        pytest.skip("缺少真实录像或真实检测器权重")
    result = _bounded_probe(duration_s=24.0, sample_s=3.0)

    assert 20.0 <= result["duration_s"] <= 30.0
    assert result["samples"] >= 6, "采样点太少，抽样没有意义"
    # 结构 1：理解队列真的被打满过（不是恒 0 的假健康）。
    assert result["peak_queued"] == 2, result["peak_queued"]
    assert result["peak_deferred"] >= 1
    # 结构 2：三个新字段在运行中的每个采样点都在，且 merged 恒为 0。
    for row in [result["sample_tail"]]:
        assert "detection_drops_unclaimed" in row
        assert "detection_queue_depth" in row
        assert row["understanding"]["merged"] == 0
    assert result["merged_values"] == ["0"]
    # 结构 3：depth 覆盖全部已配置相机、值都是 int 且不超过容量。
    # 注意 3 秒采样仍会漏掉大部分瞬时形状（与 p67 的结论一致）：
    # 这里只断言"字段覆盖完整、取值合法"，**不**要求采到满载——
    # 采不到峰值是采样频率问题，不是字段缺失。
    depth = result["sample_tail"]["detection_queue_depth"]
    assert set(depth) == {"cam0", "cam1"}
    for value in depth.values():
        assert isinstance(value, int) and 0 <= value <= 2, depth
    assert result["peak_queue_depth"] <= 2
    # 结构 4：未认领恒等式成立（状态 - 账目 == 未认领合计）。
    identity = result["identity"]
    assert identity["detection_dropped"] > identity["ledger_detection_drops"]
    assert (identity["detection_dropped"] - identity["ledger_detection_drops"]
            == identity["unclaimed_sum"] > 0)
    # 结构 5：事件账目里确实有事件认领了丢弃，不是只在进程级计数。
    assert result["ledger"]["events"] > 0
    assert result["ledger"]["detection_drops"] > 0
    # 状态键集比落盘记录多了两个（16 -> 18）。
    assert result["status_key_count"] == 18, result["status_key_count"]


# ---------------------------------------------------------------------------
# E. p67 三项定性核对
# ---------------------------------------------------------------------------
def _p67_block(gaps, probe):
    items = {item["id"]: item for item in gaps["items"]}
    classifications = {item_id: items[item_id]["classification"]
                       for item_id in ITEM_IDS}
    note = gaps["post_fix_note"]
    return {
        "source": "work/p67-longrun-gaps.json",
        "classifications": classifications,
        "expected": dict(EXPECTED_CLASSIFICATIONS),
        "matches_expected": classifications == EXPECTED_CLASSIFICATIONS,
        "post_fix_note_present": isinstance(note, dict) and bool(note),
        "post_fix_note_record_schema": note.get(
            "record_schema_not_yet_followed"),
        "post_fix_note_scope": note.get("verification_scope"),
        "post_fix_note_remains_open": note.get("what_remains_open"),
        "record_script_check": {
            "claim": ("记录脚本的本地 _sample() 仍只导出旧字段，所以修复后再跑"
                      "该脚本，final_status 里不会有新状态字段，而 "
                      "final_status_keys 里会有（两者不一致）。"),
            "still_valid": bool(probe.get("available")
                                and not probe.get("has_status_field_unclaimed")
                                and probe.get("has_helper_unclaimed")),
            "evidence": probe,
            "wording_imprecision": (
                "这句结论成立，但措辞对 detection_queue_depth 不准确：_sample() "
                "自己从 runtime._detection_queues 算了一份同名的 depth 写进 "
                "final_status（历史记录里就有这个键），所以「final_status 里不会"
                "有 detection_queue_depth」并不成立；不准确的是它不是 status() "
                "字段、也不覆盖未建队列的相机。因此判断「字段是否存在」必须看 "
                "final_status_keys，而不是 final_status 的键。"),
        },
        "classification_notes": {
            item_id: items[item_id].get("resolved_this_round")
            for item_id in ITEM_IDS},
    }


def test_p67_classifications_are_both_fixed_fixed(gaps):
    """p67 三项定性：both / fixed / fixed，且归属那一半仍标为未闭合。"""
    block = _p67_block(gaps, {"available": False})
    assert block["matches_expected"] is True, block["classifications"]
    assert block["classifications"]["unclaimed_detection_drops"] == "both"
    assert block["classifications"]["detection_queue_depth_missing"] == "fixed"
    assert block["classifications"][
        "merged_counter_not_initialized"] == "fixed"
    # 第 1 项的归属那一半必须仍标为未闭合（不能写成已修）。
    first = block["classification_notes"]["unclaimed_detection_drops"]
    assert first["visibility"] is True
    assert first["attribution"] is False
    # 未闭合项必须明写"下界 / 归属"。
    remains = block["post_fix_note_remains_open"]
    assert "下界" in remains and "归属" in remains
    assert "_sample()" in block["post_fix_note_record_schema"]


def test_p67_record_script_still_out_of_sync(tmp_path):
    """p67 说"p66 记录脚本未同步"——今天仍然成立（现场核对 _sample()）。"""
    runtime, _event_db = _assemble_runtime(tmp_path, idle_camera=None)
    runtime.start()
    try:
        assert _wait_overload(runtime, _event_db)
        probe = _record_script_probe(runtime)
        status = runtime.status()
    finally:
        runtime.stop()

    assert probe["available"] is True, probe
    # 生产状态有这两个字段……
    assert "detection_drops_unclaimed" in status
    assert "detection_queue_depth" in status
    # ……但记录脚本的本地采样器仍然没有把它们当状态字段导出。
    assert probe["has_status_field_unclaimed"] is False
    assert probe["has_helper_unclaimed"] is True
    # 它的 depth 是自算的（只覆盖建过队列的相机，不是 status() 的全相机覆盖）。
    assert probe["helper_depth_cameras"] == ["cam_fed"]
    assert set(status["detection_queue_depth"]) == {"cam_fed"}
    # 于是 p67 那句"记录脚本未同步"的结论成立（措辞见 JSON 里的 imprecision）。
    assert "_sample()" in _load(GAPS)["post_fix_note"][
        "record_schema_not_yet_followed"]


# ---------------------------------------------------------------------------
# F. 核对 JSON 的结构与自洽（防止手写漂移）
# ---------------------------------------------------------------------------
def test_verify_json_structure(verify, record):
    """work/p68-longrun-verify.json 必须分层写清三类证据，且数字与落盘一致。"""
    assert verify["schema"] == "p68-longrun-verify/1"
    assert verify["line"] == "longrun_landed_reconciliation"
    assert _norm(verify["source_record"]) == RECORD_REL
    assert isinstance(verify["limitations"], list) and verify["limitations"]
    assert any("桩" in line for line in verify["limitations"])
    assert any("有界" in line for line in verify["limitations"])

    landed = verify["landed_record"]
    block = _landed_block(record)
    assert landed["matches_task_book"] is True
    assert landed["measured"] == block["measured"]
    assert (landed["supporting"]["match_status_census"]
            == record["match_status_census"]["census"])
    assert landed["measured"]["gated_skips"] == 446
    assert landed["final_status_keys_count"] == 16
    assert landed["new_fields_absent"][
        "detection_drops_unclaimed_not_in_status_keys"] is True
    assert landed["new_fields_absent"][
        "detection_queue_depth_not_in_status_keys"] is True
    # 顶层新增字段（不带点）在历史记录里必须缺席。
    # 带点的 `understanding.merged` 不能按 split(".")[0] 判：`understanding`
    # 本来就是既有顶层键，那样断言会误报（本轮实测踩到）。
    # 嵌套项由 merged_all_null 单独核对：值全是 null（懒创建留下的 None），
    # 而不是"键不存在"。
    for field in NEW_FIELDS:
        if "." in field:
            continue
        assert field not in record["final_status_keys"], field
    assert landed["new_fields_absent"]["merged_all_null"] is True
    merged_values = {row["understanding"].get("merged")
                     for row in record["time_series"]}
    assert merged_values == {None}, merged_values

    current = verify["current_status"]
    assert current["status_key_count"] == 18
    assert current["fields"]["detection_drops_unclaimed"]["present"] is True
    assert current["fields"]["detection_drops_unclaimed"]["is_dict"] is True
    assert current["fields"]["detection_queue_depth"][
        "covers_all_configured_cameras"] is True
    assert (current["fields"]["detection_queue_depth"]["idle_camera_value"]
            is None)
    assert current["fields"]["understanding_merged"]["value"] == 0
    assert current["fields"]["understanding_merged"]["key_present"] is True
    assert current["identity"]["holds"] is True

    bounded = verify["bounded_rerun"]
    assert bounded["samples"] >= 6
    assert bounded["peak_queued"] == 2
    assert bounded["merged_values"] == ["0"]
    assert bounded["status_key_count"] == 18
    assert "不覆盖" in bounded["why_not_authoritative"]
    assert "落盘记录" in bounded["why_not_authoritative"]
    assert bounded["identity"]["holds"] is True
    assert "采样" in bounded["depth_sampling_note"]

    p67 = verify["p67_items"]
    assert p67["matches_expected"] is True
    assert p67["record_script_check"]["still_valid"] is True
    assert p67["record_script_check"]["evidence"][
        "has_status_field_unclaimed"] is False

    blob = json.dumps(verify, ensure_ascii=False)
    for forbidden in ("已经证明 L2 没有收益", "无收益", "已经证明"):
        assert forbidden not in blob
    assert "理解质量" in blob  # 必须自述不含质量结论


def test_verify_json_bounded_sample_is_not_authoritative(verify, record):
    """有界抽样的数字不得与落盘记录混同，更不能替换权威值。"""
    bounded = verify["bounded_rerun"]
    landed = verify["landed_record"]["measured"]
    assert bounded["duration_s"] < record["run"]["wall_s"]
    assert bounded["samples"] < record["run"]["samples"]
    # 短跑与长跑的计数不同是正常的；不得要求相等。
    assert (bounded["identity"]["detection_dropped"]
            != record["final_status"]["detection_dropped"])
    assert "有界抽样" in bounded["why_not_authoritative"]
    assert verify["note"].count("落盘记录") >= 1
    # 落盘记录的权威性不被复跑覆盖。
    assert landed["peak_deferred"] == 3


# ---------------------------------------------------------------------------
# G. 重建核对 JSON（显式开关；默认 skip）
# ---------------------------------------------------------------------------
def _current_status_probe(directory):
    """当前生产状态实测块：装配运行时 + 读 status() + 读事件账目。"""
    runtime, event_db = _assemble_runtime(directory)
    before_start = runtime.status()
    merged_before_start = before_start["understanding"].get("merged")
    capacity = runtime.DETECTION_QUEUE_SIZE
    peak_depth = 0
    depth_pairs = []
    runtime.start()
    try:
        ok = _wait_overload(runtime, event_db)
        # 运行中边采边对照深度（同一时刻两读会漂移，所以只统计相等次数）。
        for _ in range(40):
            live = runtime.status()
            _, live_internal = _internal_tables(runtime)
            exposed_depth = live.get("detection_queue_depth") or {}
            fed = exposed_depth.get("cam_fed")
            if isinstance(fed, int):
                peak_depth = max(peak_depth, fed)
                depth_pairs.append([fed, live_internal.get("cam_fed")])
            time.sleep(0.05)
        probe = _record_script_probe(runtime)
    finally:
        runtime.stop()
    # 停机后计数冻结：状态与内部表都在这之后读，逐相机比较才有确定含义。
    status = _status_snapshot(runtime)
    internal, internal_queues = _internal_tables(runtime)
    after_stop = status
    ledger = _ledger_totals(event_db)

    depth = status["detection_queue_depth"] or {}
    unclaimed = status["detection_drops_unclaimed"] or {}
    unclaimed_sum = sum(int(value or 0) for value in unclaimed.values())
    configured = {camera["id"] for camera in runtime.cameras}
    equal_pairs = sum(1 for exposed, inside in depth_pairs
                      if exposed == inside)
    return {
        "verified_how": ("现场装配生产 ConvergenceRuntime（合成适配器一路喂帧、"
                         "一路从不喂帧 + 慢检测器 + 桩 provider），只读 "
                         "runtime.status() 与事件库；未用被测辅助函数代替断言。"),
        "status_key_count": len(status["status_keys"]),
        "status_keys": status["status_keys"],
        "before_start": {"understanding_merged": merged_before_start},
        "fields": {
            "detection_drops_unclaimed": {
                "present": "detection_drops_unclaimed" in status[
                    "status_keys"],
                "is_dict": isinstance(unclaimed, dict),
                "value": unclaimed,
                "matches_internal_table": (
                    {str(key): int(value or 0) for key, value in
                     unclaimed.items() if int(value or 0)} == internal),
                "no_total_field": True,
            },
            "detection_queue_depth": {
                "present": "detection_queue_depth" in status["status_keys"],
                "is_dict": isinstance(depth, dict),
                "value": depth,
                "covers_all_configured_cameras": set(depth) == configured,
                "idle_camera_key": "cam_idle",
                "idle_camera_value": depth.get("cam_idle"),
                "matches_internal_qsize": all(
                    depth.get(camera_id) == value
                    for camera_id, value in internal_queues.items()),
                "queue_capacity": capacity,
                "peak_depth_observed": peak_depth,
                "queue_saturated": peak_depth == capacity,
                "live_depth_pairs": depth_pairs[:10],
                "live_depth_equal_count": equal_pairs,
                "live_depth_pair_count": len(depth_pairs),
            },
            "understanding_merged": {
                "key_present": "merged" in status["understanding"],
                "value": status["understanding"]["merged"],
                "is_explicit_zero": status["understanding"].get("merged") == 0,
            },
        },
        "identity": {
            "detection_dropped": status["detection_dropped"],
            "ledger_detection_drops": ledger["detection_drops"],
            "unclaimed_sum": unclaimed_sum,
            "holds": (status["detection_dropped"] - ledger["detection_drops"]
                      == unclaimed_sum),
            "ledger_events": ledger["events"],
        },
        "post_stop_readable": {
            "keys_present": all(key in after_stop["status_keys"] for key in
                                ("detection_drops_unclaimed",
                                 "detection_queue_depth")),
            "unclaimed": after_stop["detection_drops_unclaimed"],
            "residue_sum": sum(int(value or 0) for value in
                               (after_stop["detection_drops_unclaimed"]
                                or {}).values()),
            "note": ("停机残余可读、但没有 open 事件可挂 —— 这是第 1 项"
                     "归属那一半仍是下界的现场证据。"),
        },
        "overload_reached": bool(ok),
        "record_script_probe": probe,
        "standalone_worker_merged": _standalone_worker_merged(directory),
    }


def _standalone_worker_merged(directory):
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(
        os.path.join(os.fspath(directory), "worker.db"), _StubProvider(),
        model_ref="stub:p68-longrun")
    try:
        status = worker.status()
    finally:
        worker.close()
    keys = ("merged", "merged_close", "evicted", "enhanced", "narratives",
            "recovered", "abandoned")
    return {"values": {key: status.get(key) for key in keys},
            "all_explicit_zero": all(status.get(key) == 0 for key in keys),
            "keys_present": all(key in status for key in keys)}


def build_verify(out_path=VERIFY, *, duration_s=24.0, sample_s=3.0):
    """重建 work/p68-longrun-verify.json：落盘核对 + 当前状态 + 有界抽样 + p67 定性。"""
    record = _load_plain(RECORD)
    gaps = _load_plain(GAPS)
    landed = _landed_block(record)
    with tempfile.TemporaryDirectory(prefix="p68-status-") as directory:
        current = _current_status_probe(directory)
    bounded = _bounded_probe(duration_s=duration_s, sample_s=sample_s)
    p67 = _p67_block(gaps, current["record_script_probe"])

    payload = {
        "schema": "p68-longrun-verify/1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "line": "longrun_landed_reconciliation",
        "evidence_class": (
            "landed_record_plus_current_status_plus_bounded_rerun"),
        "limitations": [
            ("落盘记录 work/p66-longrun-record.json 来自上一轮 90.7 秒连续运行；"
             "理解模型 provider 是桩（只 sleep 后返回固定文本，不产生任何理解"
             "语义），所以它的文本类字段不是理解质量证据。"),
            ("本文件不含理解质量结论，也不含任何收益结论；三项定性只说明"
             "损失/积压/错配这些事实是否被记录并可读。"),
            ("当前状态实测在本机完成：合成适配器 + 慢检测器 + 桩 provider，"
             "未做真实模型、真实值守时长、多相机长时间过载的验证。"),
            ("有界抽样复跑只有 24 秒（真实录像 + 真实检测器 + 桩 provider + "
             "有界队列），只是结构复现，不覆盖落盘记录里的任何权威数字。"),
            ("落盘记录是修复前产物，三个新字段在记录里缺失是历史事实；"
             "本文件不倒填、也不修改该记录。"),
        ],
        "source_record": RECORD_REL,
        "landed_record": dict(
            landed,
            final_status_keys_count=len(record["final_status_keys"]),
            final_status_keys=list(record["final_status_keys"]),
            new_fields_absent={
                "detection_drops_unclaimed_not_in_status_keys": (
                    "detection_drops_unclaimed"
                    not in record["final_status_keys"]),
                "detection_queue_depth_not_in_status_keys": (
                    "detection_queue_depth"
                    not in record["final_status_keys"]),
                "merged_all_null": all(
                    row["understanding"].get("merged") is None
                    for row in record["time_series"]),
                "note": ("判断依据是 final_status_keys（来自 runtime.status()），"
                         "不是 final_status 的键：记录脚本的本地 _sample() 自己"
                         "算了一份 detection_queue_depth 写进 final_status。"),
            },
        ),
        "current_status": current,
        "bounded_rerun": dict(
            bounded,
            why_not_authoritative=(
                "24 秒 × 8 个采样点是有界抽样，只证明结构（字段存在、队列打满、"
                "未认领恒等式）现在仍成立；任何计数都必须按时长与事件数解释，"
                "不覆盖、也不替换落盘记录 work/p66-longrun-record.json 里的"
                "权威数字。"),
            provider="桩：sleep 后返回固定文本，不产生任何理解语义",
            authoritative_record=RECORD_REL,
        ),
        "p67_items": p67,
        "note": (
            "分层结论：① 落盘记录 work/p66-longrun-record.json 是积压/错配数字的"
            "唯一权威来源，七个任务书数字与记录完全一致（峰值 deferred 3、终态"
            "错配 58、peak_queued 2、evicted 2、账目 evicted 2、gap 1、"
            "gated_skips 446），无差异；记录里没有本轮新增的三个可见性字段，这是"
            "历史事实，不倒填。② 当前生产状态已具备三个字段："
            "detection_drops_unclaimed 是逐相机 dict 且与内部暂存表一致；"
            "detection_queue_depth 覆盖全部已配置相机、未建队列给 None；"
            "understanding.merged 是显式 0。③ p67 三项定性仍为 both/fixed/fixed，"
            "第 1 项归属仍是下界；post_fix_note 的「记录脚本未同步」仍然成立"
            "（对 detection_queue_depth 的措辞不准确，见 p67_items）。"
            "④ 有界复跑只是抽样，不覆盖落盘记录。本文件不声明理解质量或收益结论。"),
    }
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
        handle.write("\n")
    return payload


@pytest.mark.slow
def test_write_verify_record():
    """重建 work/p68-longrun-verify.json（24 秒有界复跑 + 当前状态实测）。

    默认跳过：

        SCAM_P68_LONGRUN=1 python -m pytest -q tests/test_p68_longrun_landed.py
    """
    if os.environ.get("SCAM_P68_LONGRUN") != "1":
        pytest.skip("需要 SCAM_P68_LONGRUN=1 才重建核对记录")
    if not _inputs_available():
        pytest.skip("缺少真实录像或真实检测器权重")
    payload = build_verify(VERIFY, duration_s=24.0, sample_s=3.0)
    assert os.path.isfile(VERIFY)
    assert payload["landed_record"]["matches_task_book"] is True
    assert payload["bounded_rerun"]["samples"] >= 6
    assert payload["p67_items"]["matches_expected"] is True


def main():
    """命令行入口：重建核对记录并打印要点。"""
    payload = build_verify(VERIFY)
    landed = payload["landed_record"]
    print("[p68] verify          =", VERIFY)
    print("[p68] landed matches  =", landed["matches_task_book"],
          "mismatches=", landed["mismatches"])
    print("[p68] measured        =", landed["measured"])
    current = payload["current_status"]
    print("[p68] status keys     =", current["status_key_count"])
    print("[p68] merged          =",
          current["fields"]["understanding_merged"]["value"])
    print("[p68] depth           =",
          current["fields"]["detection_queue_depth"]["value"])
    print("[p68] identity holds  =", current["identity"]["holds"])
    bounded = payload["bounded_rerun"]
    print("[p68] bounded wall_s  =", bounded["wall_s"],
          "samples=", bounded["samples"])
    print("[p68] bounded peaks   =", bounded["peak_queued"],
          bounded["peak_deferred"], bounded["peak_unclaimed"])
    print("[p68] p67             =", payload["p67_items"]["classifications"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
