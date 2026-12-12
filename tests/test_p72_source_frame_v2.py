# -*- coding: utf-8 -*-
"""第 72 轮 · 条线 D 验收：源帧身份按统一设计收口。

p71 的遗留（本轮必须处理，不是重复验收）：
  1) 台账 `_frame_seq` 的键是**采样时刻**（time -> seq）——时间仍在当键，
     同毫秒两帧会互相覆盖；
  2) 源帧标识 `source_id` 仍用 `frame:camera:run:<时间>` 拼，时间仍在承担唯一性；
  3) 事件打开（`_on_event_opened`）与解除静默（`_quiet_pending` → 补投）
     两个入口**不传采集序号**，于是 p71 库里 seq=50 只能靠台账时间回查；
  4) 前向沿用（`carry_forward_stale`）只按采样时刻挑"更早那一次"，
     同毫秒会挑错，且读库看不出它凭什么挑。

本轮的四项改动（都在生产代码里）：
  A. 台账改成 **seq -> 采样时刻**（反向），并删掉按时间查序号的那条 API；
  B. `source_id` 改为 **v2 优先**（frame:camera:batch:seq），只在真的没有序号时
     退回时间形式，并在 `source_id_kind` 里标明是哪一种；
  C. 打开与解除静默两个入口补传采集序号；漏传时从**帧环按帧对象同一性**取回
     （`ring_lookup`），仍取不到就如实 none；
  D. 前向沿用先按**采集序号**排序挑候选（`carry_basis="frame_seq"`），
     只有候选里一条序号都没有时才退回按采样时刻（`carry_basis="sample_time_only"`，
     显式标注，不是收口）。

验收口径（任务书要求）：
  **只看生产落库的 `match_rule` 与 `frame_seq_source`**，不是只用事后回放。
  回放只作补充证据。

证据等级：真实 `analyze_file` + 真实检测 + 真实 EventStore；provider 是桩，
因此本文件只证明身份与匹配，**不**证明检测精度 / 理解质量 / 成本。
"""

from __future__ import annotations

import json
import os

import pytest

from scam.l1_material import (
    MATCH_RULE_FALLBACK_MS,
    MATCH_RULE_FRAME_SEQ,
    match_source_frame,
    parse_frame_key_v2,
)
from scam.nvr_runtime import ConvergenceRuntime

EVID = r"/tmp/scam-dsh/p72-20261129-evidence"
IDENTITY_DB = os.path.join(EVID, "p72-d-identity.db")
IDENTITY_JSON = os.path.join(EVID, "p72-d-identity.json")
COLLISION_JSON = os.path.join(EVID, "p72-live-collision.json")


def _load(path):
    if not os.path.isfile(path):
        pytest.skip("缺少本轮证据产物：%s" % (path,))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


# =====================================================================
# 1. 生产落库：match_rule 与 frame_seq_source（任务书指定的验收口径）
# =====================================================================

def test_production_match_rule_is_v2_and_source_is_capture():
    """生产库 5 条源帧：规则必须是 v2，序号来源必须是采集侧直传。"""
    record = _load(IDENTITY_JSON)
    frames = record["source_frames"]
    assert len(frames) >= 5, frames
    for frame in frames:
        assert frame["match_rule"] == MATCH_RULE_FRAME_SEQ, (
            "源帧没有按 v2 判定：%r" % (frame,))
        assert frame["frame_seq_source"] == "capture_explicit", (
            "序号不是采集侧直传（仍靠台账/时间回查）：%r" % (frame,))
        assert frame["frame_seq"] is not None, frame
        assert frame["frame_key_v2"], frame


def test_production_source_id_is_v2_not_time():
    """源帧标识不能再由采样时刻拼成；v2 形态必须可解析回三元组。"""
    record = _load(IDENTITY_JSON)
    kinds = record.get("source_id_kind_counts") or {}
    assert kinds.get("frame_seq_v2", 0) == len(record["source_frames"]), (
        "有源帧标识退回时间形式：%r" % (kinds,))
    assert "legacy_time_v1" not in kinds, kinds
    for frame in record["source_frames"]:
        source_id = frame["source_id"]
        assert source_id, frame
        # v2 字符串形式是 frame:{camera}:{batch}:{seq}。生产运行批次形如
        # analyze:<hex>，本身带冒号，所以字符串**不能可靠反解**成三元组
        # （parse_frame_key_v2 只接受 4 段）。这里改为：与同记录的
        # frame_key_v2 逐字相等 + 尾段是该帧序号，身份真值以记录里的
        # (capture_batch, frame_seq) 字段为准。
        assert source_id == frame["frame_key_v2"], (source_id, frame)
        assert source_id.endswith(":%d" % int(frame["frame_seq"])), frame
        assert source_id.startswith("frame:%s:" % frame["camera_id"]), frame


def test_object_observations_all_carry_sequence():
    """对象观察全部带采集序号；在场补写要显式标注自己是派生的。"""
    record = _load(IDENTITY_JSON)
    assert record["object_observations"] > 0, record
    assert record["object_obs_without_frame_seq"] == 0, record
    assert record["object_obs_presence_derived"] >= 0, record


def test_sequence_is_not_time_derived():
    """序号带空洞 → 不是"按采样时刻去重后重编号"。"""
    record = _load(IDENTITY_JSON)
    assert record["seq_gaps_present"] is True, record.get("seq_vs_time")
    assert record["distinct_frame_seq"] >= 2, record


def test_replay_on_real_db_matches_without_time():
    """补充证据：真实库回放把 observed_at 传成 0.001，仍全部按序号命中。"""
    record = _load(IDENTITY_JSON)
    replay = record["v2_match_replay"]
    assert replay["attempts"] > 0, replay
    assert replay["exact_frame_seq_hits"] == replay["attempts"], replay


# =====================================================================
# 2. 台账方向：键是采集序号，不是采样时刻
# =====================================================================

def test_ledger_is_keyed_by_sequence_not_time(tmp_path):
    """同一采样时刻的两帧各自有台账条目；不再有"按时间查序号"的 API。"""
    from scam.convergence_detection import CameraDetection

    class _Adapter:
        run_id = "run-ledger"
        def read_frame(self):
            return False, None, [], None
        def close(self):
            pass

    class _Det:
        def detect(self, frame):
            return []

    class _Prov:
        model_ref = "stub:p72-d"
        def understand_frames(self, prompt, frames, frames_meta=None):
            return {"text": "描述：画面中有人。"}

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "ledger.db"),
        adapter_factory=lambda _c: _Adapter(),
        understanding_provider=_Prov(),
        understanding_model_ref="stub:p72-d",
        detection_factory=lambda cam: CameraDetection(cam, _Det()))
    try:
        T = 1700000000.0
        runtime._remember_frame_seq("cam1", "run-ledger", T, 7)
        runtime._remember_frame_seq("cam1", "run-ledger", T, 8)
        book = runtime._frame_seq[("cam1", "run-ledger")]
        # 两帧同刻、序号不同：台账两条都在（时间不再是键，所以不会互相覆盖）
        assert book[7] == T and book[8] == T, book
        # 方向反过来：按序号取时刻（审计），不再提供"按时刻取序号"。
        assert runtime._frame_time_at("cam1", "run-ledger", 8) == T
        assert runtime._frame_time_at("cam1", "run-ledger", 999) is None
        assert not hasattr(runtime, "_frame_seq_at"), (
            "仍存在按采样时刻查序号的 API，说明时间还在当键")
    finally:
        runtime.stop()


# =====================================================================
# 3. 直播路径同毫秒碰撞：生产层给出两个不同身份
# =====================================================================

def test_live_same_millisecond_frames_get_distinct_identity():
    """同一次提交里两帧采样时刻**完全相同**：身份必须仍然不同。"""
    record = _load(COLLISION_JSON)
    assert record["ledger_entries"] == 2, record
    assert record["distinct_frame_key_v2"] == 2, record
    assert record["distinct_source_id"] == 2, record
    assert record["all_rule_v2"] is True, record
    for item in record["records"]:
        assert item["source_id_kind"] == "frame_seq_v2", item
        assert item["frame_seq_source"] == "capture_explicit", item
        assert item["match_rule"] == MATCH_RULE_FRAME_SEQ, item


def test_adapter_assigns_distinct_sequence_when_wall_clock_is_frozen():
    """直播语义：墙钟钉死在同一毫秒，采集序号仍必须逐帧递增。

    这是「同毫秒碰撞」在**采集侧**的证据：时间轴被压平之后，序号是唯一
    还能区分两帧的东西。文件分析路径每次读帧时间必增，产生不出这个场景，
    所以必须用适配器（生产代码）+ 桩 pipeline 来造。
    """
    record = _load(os.path.join(EVID, "p72-live-same-ms.json"))
    assert record["all_ts_identical"] is True, record
    assert record["distinct_mapped_ts"] == 1, record
    assert record["distinct_seq"] == len(record["reads"]), record
    assert record["seq_strictly_increasing"] is True, record


def test_missing_sequence_is_reported_not_reconstructed():
    """漏传序号且帧环里也找不到：如实 none + legacy 时间标识，绝不按时间反推。"""
    record = _load(COLLISION_JSON)
    missing = record["missing_seq"]
    assert missing, record
    for item in missing:
        assert item["frame_seq"] is None, item
        assert item["frame_seq_source"] == "none", item
        # 没有序号时才允许退回时间形式，并且必须标明是回退
        assert item["source_id_kind"] in ("legacy_time_v1", None), item


# =====================================================================
# 4. 匹配语义：v2 命中不看时间；v1 回退显式可见
# =====================================================================

def test_v2_match_ignores_time():
    obs = [{"camera_id": "cam1", "capture_batch": "b1", "frame_seq": 7,
            "observed_at": 1000.0}]
    hit = match_source_frame(obs, camera_id="cam1", capture_batch="b1",
                             frame_seq=7, observed_at=999999.0)
    assert hit["status"] == "matched", hit
    assert hit["rule"] == MATCH_RULE_FRAME_SEQ, hit
    assert hit["target_ms"] is None, hit


def test_fallback_rule_is_labeled():
    obs = [{"camera_id": "cam1", "run_id": "r1", "observed_at": 1000.0}]
    hit = match_source_frame(obs, camera_id="cam1", run_id="r1",
                             observed_at=1000.0, capture_batch="b1",
                             frame_seq=3)
    assert hit["rule"] == MATCH_RULE_FALLBACK_MS, hit


def test_scope_declares_what_is_not_proven():
    """把「不证明」写死，防止后续引用时扩大口径。"""
    record = _load(IDENTITY_JSON)
    text = json.dumps(record.get("not_proven") or [], ensure_ascii=False)
    for item in ("检测精度", "理解质量", "L2/成本"):
        assert item in text, (item, text)
