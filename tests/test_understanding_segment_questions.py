"""解法②「按段拆问」测试：主 L3 成功后的有界按段补问（offscreen、无网络）。

对应 scam/understanding_worker.py 的按段拆问实现（设计契约见
work 记录「②按段拆问设计」节；实现逐条对齐）：

1. ≥2 段触发：handoff.frame_records 带标签帧按段分组后补问；每段的
   prompt/帧/请求清单只含该段（段外帧不进请求）；每帧来源标签经既有
   manifest 通道透出；结果并入事件 payload（reread 块同一写通道）。
2. 有界：MAX_SEGMENT_FOLLOWUPS=4；5 段只问 4 段，段选择=段内帧数
   降序（并列按时序）；未问段如实计数（skipped_segments）。
3. 单段不拆：0 次额外模型调用。
4. provider 缺失/主调用失败 → 零补问。
5. 队列忙（qsize>0）→ 整批 skipped_queue_busy，一张图都不发。
6. payload 追加块形状（segment_questions 键、条目字段、≤4 条）；
   初报描述与版本零改写；事件 payload 其余键不被并写覆盖。
7. answered 条目的 answer/model_ref 如实透传（含超限截断如实标记）。
8. 异常段 error:<ExcKind> 后继续下一段（失败不重试）。

诚实边界：补问答案是模型返回文本的截断副本，只进事件 payload 供回读；
本文件不锁定真实模型质量、真实 RTSP 或桌面呈现。
"""

from __future__ import annotations

import json
import time

import numpy as np
import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.l1_material import FrameFact
from scam.observation import Observation
from scam.p3_pipeline import EnhancementPipeline
from scam.slow_path import L1Budget, build_l1_handoff
from scam.understanding_worker import (_SegmentedFrameFact,
                                       UnderstandingWorker)

FILL_MAIN = 10
FILL_SEG_A = 30
FILL_SEG_B = 60


class _ScriptedProvider:
    """按调用序次或段号给出应答/抛错；记录每次请求全文供断言。

    script：None = 一律回 _default；callable(meta) = 单帧补问按段号决定
    返回文本或抛异常（meta 为该次请求清单，主调用 meta 多于一条）。
    """

    def __init__(self, default="画面中出现一名人员", script=None,
                 followup_model_ref="cloud-seg-model"):
        self.calls = []
        self._default = default
        self._script = script
        self._followup_model_ref = followup_model_ref

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        meta = list(frames_meta) if frames_meta else []
        self.calls.append({"prompt": prompt, "frames": list(frames_bgr),
                           "meta": meta})
        if self._script is not None and len(meta) == 1:
            outcome = self._script(meta[0].get("segment_index"))
            if isinstance(outcome, Exception):
                raise outcome
            if outcome is not None:
                return {"text": outcome,
                        "model_ref": self._followup_model_ref}
        return {"text": self._default, "model_ref": "main-model"}


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _object_obs(camera_id, run_id, observed_at, object_ref="trk7"):
    """带归一化 bbox 的对象观察（与 test_understanding_links_merge 同款）。"""
    return Observation.build(
        camera_id=camera_id, run_id=run_id, kind="object",
        observed_at=observed_at,
        frame_id="%s:obj:7:%d" % (camera_id,
                                  int(round(observed_at * 1000.0))),
        object_ref=object_ref,
        payload={"bbox": [0.1, 0.1, 0.2, 0.2], "cls": "person",
                 "conf": 0.9})


def _seed_single_event(db_path):
    """种单个开放事件（无关联）：与 links_merge 用例同一投影路径。"""
    with EventStore(db_path) as store:
        projector = EventProjector(store)
        decisions = projector.observe(_object_obs("cam1", "run1", 1000.0))
        event_id = decisions[0].event_id
        assert event_id
    return event_id


def _observation_ids_of(db_path, event_id):
    with EventStore(db_path) as store:
        return [row["observation_id"] for row in store.conn.execute(
            "SELECT o.observation_id AS observation_id FROM"
            " event_observations eo JOIN observations o"
            " ON o.observation_id=eo.observation_id WHERE eo.event_id=?",
            (event_id,))]


def _source_frame_entry(observation_ids, observed_at):
    """最小 source_frames 行（生产形态必需身份：真实采样时刻）。"""
    return {"source_id": "cam1:src:%d" % int(round(observed_at * 1000.0)),
            "observed_at": observed_at, "camera_id": "cam1",
            "run_id": "run1", "boxes": (), "labels": (),
            "confidences": (), "facts": ("person×1",),
            "observation_ids": tuple(observation_ids)}


def _frame(fill):
    """可区分的合成帧（像素值即帧身份，断言"段外帧不进请求"用）。"""
    return np.full((360, 640, 3), fill, dtype=np.uint8)


def _run_worker(db_path, event_id, provider, *, frames, source_frames,
                wait_calls=None):
    """带增强链跑一次完整理解；返回 worker（已停止）。

    增强链 = 默认 EnhancementPipeline（enabled=True，l3_runner 由 worker
    注入，l2/l4 缺席走既有降级）；材料预算放大以容纳多段帧。
    """
    worker = UnderstandingWorker(str(db_path), provider, model_ref="m")
    worker.l1_budget = L1Budget(max_frames=3, material_frames=12)
    worker.enhancement = EnhancementPipeline()
    worker.start()
    try:
        assert worker.submit(
            event_id, frames[-1],
            observed_at=source_frames[-1]["observed_at"],
            frames=frames, object_facts=("person×1",),
            source_frames=source_frames)
        assert _wait_for(lambda: worker.status()["ok"] == 1
                         or worker.status()["failed"] >= 1), worker.status()
        if wait_calls is not None:
            # 补问与主理解内联同线程（ok 计数先于补问完成），以调用数
            # 收敛作为补问完成的确定性等待。
            assert _wait_for(
                lambda: len(provider.calls) >= wait_calls), provider.calls
    finally:
        worker.close()
    return worker


def _event_payload(db_path, event_id):
    with EventStore(db_path) as store:
        row = store.get_event(event_id)
        return json.loads(row["payload"] or "{}")


def _segment_questions(db_path, event_id):
    return _event_payload(db_path, event_id)["segment_questions"]


def test_two_segments_split_and_scope_is_per_segment(tmp_path):
    """① ≥2 段触发：每段 prompt/帧/清单只含该段，段外帧不进请求。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    obs_ids = _observation_ids_of(str(db), event_id)
    with EventStore(str(db)) as store:
        # 事件 payload 预置一个既有键：并写不得覆盖别人的键
        store.merge_event_payload(event_id, {"seed_marker": {"a": 1}})
    # 两帧间隔 6s（> gap_s 5.0）→ 两段；帧以像素值区分身份
    frames = [_frame(FILL_SEG_A), _frame(FILL_SEG_B)]
    provider = _ScriptedProvider(default="主调用描述")
    _run_worker(str(db), event_id, provider, frames=frames,
                source_frames=[_source_frame_entry(obs_ids[:1], 1000.0),
                               _source_frame_entry([], 1006.0)],
                wait_calls=3)

    # 主调用 1 次 + 补问 2 次（每段 1 次）
    assert len(provider.calls) == 3
    main, seg_a, seg_b = provider.calls
    # 每段补问的请求只含该段帧：清单单条、段号与帧像素一一对应
    assert [entry["segment_index"] for entry in seg_a["meta"]] == [0]
    assert [entry["segment_index"] for entry in seg_b["meta"]] == [1]
    assert seg_a["frames"][0][0, 0, 0] == FILL_SEG_A
    assert seg_b["frames"][0][0, 0, 0] == FILL_SEG_B
    assert len(seg_a["frames"]) == 1 and len(seg_b["frames"]) == 1
    # 每帧来源标签经既有 manifest 通道透出（事件/段不模糊）
    assert seg_a["meta"][0]["event_id"] == event_id
    assert seg_b["meta"][0]["event_id"] == event_id
    # prompt 指明段序号/总段数/时间窗/「段外内容不纳入判断」
    for call, index in ((seg_a, 0), (seg_b, 1)):
        assert "按段补问" in call["prompt"]
        assert "共有 2 个过程段" in call["prompt"]
        assert "段 %d" % index in call["prompt"]
        assert "段外内容不纳入判断" in call["prompt"]
    assert "时间窗 1000000–1000000 毫秒" in seg_a["prompt"]
    assert "时间窗 1006000–1006000 毫秒" in seg_b["prompt"]
    # 补问不改写主调用的 prompt 形态（模板共享零改动）
    assert "按段补问" not in main["prompt"]

    block = _segment_questions(str(db), event_id)
    assert [entry["segment_index"] for entry in block] == [0, 1]
    assert all(entry["status"] == "answered" for entry in block)
    assert all(entry["frame_count"] == 1 for entry in block)
    assert block[0]["t_range"] == {"min_ms": 1000000, "max_ms": 1000000}
    assert block[1]["t_range"] == {"min_ms": 1006000, "max_ms": 1006000}
    payload = _event_payload(str(db), event_id)
    assert payload["segment_questions_skipped_segments"] == 0
    assert payload["segment_questions_total_segments"] == 2
    assert payload["segment_questions_unlabeled_frames"] == 0
    # 并写只追加本块，不覆盖事件 payload 其余键
    assert payload["seed_marker"] == {"a": 1}


def test_five_segments_budget_picks_by_frame_count_desc(tmp_path):
    """② 5 段只问 4 段：按帧数降序选段（并列按时序），未问段如实计数。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    obs_ids = _observation_ids_of(str(db), event_id)
    # 段帧数 3/2/1/1/1（段内间隔 ≤5s，段间严格 >5s——恰等 5s 不拆）
    times = [1000.0, 1000.5, 1001.0, 1006.2, 1006.7,
             1012.5, 1018.5, 1024.5]
    frames = [_frame(10 + i) for i in range(len(times))]
    provider = _ScriptedProvider()
    _run_worker(str(db), event_id, provider, frames=frames,
                source_frames=[_source_frame_entry(
                    obs_ids[:1] if i == 0 else [], at)
                    for i, at in enumerate(times)],
                wait_calls=5)

    # 主调用 1 次 + 补问 4 次（MAX_SEGMENT_FOLLOWUPS=4）
    assert len(provider.calls) == 5
    followups = provider.calls[1:]
    # 段选择=段内帧数降序：seg0(3帧)→seg1(2帧)→并列 1 帧按时间 seg2→seg3
    assert [call["meta"][0]["segment_index"] for call in followups] == \
        [0, 1, 2, 3]
    # 每次补问的清单/帧都只含该段（段内帧数如实：3/2/1/1，清单逐帧对应）
    assert [len(call["meta"]) for call in followups] == [3, 2, 1, 1]
    assert [len(call["frames"]) for call in followups] == [3, 2, 1, 1]
    for call in followups:
        indexes = {entry["segment_index"] for entry in call["meta"]}
        assert len(indexes) == 1
    # 未被问的第 5 段（段 4）从未进任何补问请求
    assert all(4 not in {entry["segment_index"] for entry in call["meta"]}
               for call in provider.calls[1:])

    block = _segment_questions(str(db), event_id)
    assert len(block) == 4  # ≤ MAX_SEGMENT_FOLLOWUPS
    payload = _event_payload(str(db), event_id)
    assert payload["segment_questions_skipped_segments"] == 1
    assert payload["segment_questions_total_segments"] == 5
    assert payload["segment_questions_unlabeled_frames"] == 0


def test_single_segment_no_followup(tmp_path):
    """③ 单段不拆：0 次额外调用，payload 无 segment_questions 块。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    obs_ids = _observation_ids_of(str(db), event_id)
    frames = [_frame(FILL_SEG_A), _frame(FILL_SEG_B)]
    provider = _ScriptedProvider()
    _run_worker(str(db), event_id, provider, frames=frames,
                source_frames=[_source_frame_entry(obs_ids[:1], 1000.0),
                               _source_frame_entry([], 1003.0)],
                wait_calls=1)
    time.sleep(0.2)  # 留出可能（但不该有的）补问时间窗
    assert len(provider.calls) == 1  # 只有主调用
    assert "segment_questions" not in _event_payload(str(db), event_id)


def test_provider_missing_or_main_failure_zero_followups(tmp_path):
    """④ provider 缺失/主调用失败 → 零补问，主链原有行为不变。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    obs_ids = _observation_ids_of(str(db), event_id)
    frames = [_frame(FILL_SEG_A), _frame(FILL_SEG_B)]
    sources = [_source_frame_entry(obs_ids[:1], 1000.0),
               _source_frame_entry([], 1006.0)]

    # (a) provider=None：submit 直接丢弃，什么都不跑
    worker = UnderstandingWorker(str(db), None, model_ref="m")
    worker.l1_budget = L1Budget(max_frames=3, material_frames=12)
    worker.enhancement = EnhancementPipeline()
    assert worker.submit(event_id, frames[-1], observed_at=1006.0,
                         frames=frames, object_facts=("person×1",),
                         source_frames=sources) is False
    worker.close()
    assert "segment_questions" not in _event_payload(str(db), event_id)

    # (b) 主调用失败：描述与补问都不产生
    class _BoomProvider:
        def __init__(self):
            self.calls = 0

        def understand_frames(self, prompt, frames_bgr, frames_meta):
            self.calls += 1
            raise RuntimeError("model_down")

    boom = _BoomProvider()
    worker = UnderstandingWorker(str(db), boom, model_ref="m")
    worker.l1_budget = L1Budget(max_frames=3, material_frames=12)
    worker.enhancement = EnhancementPipeline()
    worker.start()
    try:
        assert worker.submit(event_id, frames[-1], observed_at=1006.0,
                             frames=frames, object_facts=("person×1",),
                             source_frames=sources)
        assert _wait_for(lambda: worker.status()["failed"] >= 1), \
            worker.status()
        # 留出可能（但不该有的）补问时间窗
        assert _wait_for(lambda: False, timeout=0.3) is False
    finally:
        worker.close()
    assert "segment_questions" not in _event_payload(str(db), event_id)
    with EventStore(str(db)) as store:
        assert store.description_versions(event_id) == []


def test_queue_busy_skips_whole_batch(tmp_path):
    """⑤ 队列忙（qsize>0）：整批 skipped_queue_busy，一张图都不发。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    provider = _ScriptedProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    # 预置一个待处理队列项：空闲门判定为忙
    accepted, _evicted = worker._queue.put(1, {"event_id": "busy-stub"})
    assert accepted and worker._queue.qsize() > 0
    records = [
        _SegmentedFrameFact(_frame(FILL_SEG_A), frame_id="s0",
                            observed_at=1000.0, event_id=event_id,
                            observation_ids=("o0",), segment_index=0),
        _SegmentedFrameFact(_frame(FILL_SEG_B), frame_id="s1",
                            observed_at=1006.0, event_id=event_id,
                            observation_ids=("o1",), segment_index=1),
    ]
    handoff = build_l1_handoff(
        event_id=event_id, camera_id="cam1", run_id="run1",
        config_version="cfg", frames=[_frame(FILL_SEG_A),
                                      _frame(FILL_SEG_B)],
        frame_records=records)
    assert handoff is not None and handoff.ready()
    with EventStore(str(db)) as store:
        count = worker._run_segment_followups(store, event_id, handoff)
    assert count == 2
    assert provider.calls == []  # 忙时整批跳过：一张图都不发
    block = _segment_questions(str(db), event_id)
    assert [entry["status"] for entry in block] == \
        ["skipped_queue_busy", "skipped_queue_busy"]
    # 跳过条目如实记该段材料范围（未发送任何帧）
    assert [entry["frame_count"] for entry in block] == [1, 1]
    assert block[0]["t_range"] == {"min_ms": 1000000, "max_ms": 1000000}
    assert block[1]["t_range"] == {"min_ms": 1006000, "max_ms": 1006000}
    assert all(entry["answer"] is None and entry["model_ref"] is None
               for entry in block)


def test_payload_block_shape_and_initial_report_untouched(tmp_path):
    """⑥ 追加块形状：条目字段齐全、≤4 条；初报描述与版本零改写。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    obs_ids = _observation_ids_of(str(db), event_id)
    frames = [_frame(FILL_SEG_A), _frame(FILL_SEG_B)]
    provider = _ScriptedProvider(default="初报描述文本")
    _run_worker(str(db), event_id, provider, frames=frames,
                source_frames=[_source_frame_entry(obs_ids[:1], 1000.0),
                               _source_frame_entry([], 1006.0)],
                wait_calls=3)
    block = _segment_questions(str(db), event_id)
    assert 1 <= len(block) <= 4  # ≤ MAX_SEGMENT_FOLLOWUPS
    for entry in block:
        # 设计契约条目字段齐全（answer_truncated 为截断如实标记）
        assert set(entry) >= {"segment_index", "frame_count", "t_range",
                              "status", "answer", "answer_truncated",
                              "model_ref"}
        assert isinstance(entry["segment_index"], int)
        assert isinstance(entry["frame_count"], int)
        assert entry["status"] in ("answered", "skipped_budget",
                                   "skipped_queue_busy") \
            or entry["status"].startswith("error:")
    with EventStore(str(db)) as store:
        versions = store.description_versions(event_id)
        # 初报零改写：仍只有 1 版、文本/来源不变、描述 payload 无补问块
        assert len(versions) == 1
        assert versions[0]["version"] == 1
        assert versions[0]["text"] == "初报描述文本"
        assert versions[0]["source"] == "vlm"
        desc_payload = json.loads(versions[0]["payload"])
        assert "segment_questions" not in desc_payload
        assert store.get_event(event_id)["state"] == "open"


def test_answer_and_model_ref_passthrough_with_truncation(tmp_path):
    """⑦ answered 条目的 answer/model_ref 如实透传；超限截断如实标记。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    obs_ids = _observation_ids_of(str(db), event_id)
    frames = [_frame(FILL_SEG_A), _frame(FILL_SEG_B)]
    long_text = "甲" * 600  # > SEGMENT_ANSWER_MAX_CHARS(512)
    provider = _ScriptedProvider(
        script=lambda index: long_text if index == 0 else "乙段答案")
    _run_worker(str(db), event_id, provider, frames=frames,
                source_frames=[_source_frame_entry(obs_ids[:1], 1000.0),
                               _source_frame_entry([], 1006.0)],
                wait_calls=3)
    block = _segment_questions(str(db), event_id)
    by_index = {entry["segment_index"]: entry for entry in block}
    # 段 0：超限截断 + 如实标记
    assert by_index[0]["answer"] == "甲" * 512
    assert by_index[0]["answer_truncated"] is True
    assert by_index[0]["model_ref"] == "cloud-seg-model"
    # 段 1：限内全文透传
    assert by_index[1]["answer"] == "乙段答案"
    assert by_index[1]["answer_truncated"] is False
    assert by_index[1]["model_ref"] == "cloud-seg-model"
    # 主描述的 model_ref 不受补问影响（初报来源零改写）
    with EventStore(str(db)) as store:
        version = store.description_versions(event_id)[0]
    assert version["model_ref"] == "main-model"


def test_error_segment_records_kind_and_continues(tmp_path):
    """⑧ 异常段 error:<ExcKind>（失败不重试），后续段继续出 answered。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    obs_ids = _observation_ids_of(str(db), event_id)
    # 三段（1 帧各）：段 0 抛 RuntimeError，段 1 空文本（ValueError），
    # 段 2 正常应答
    times = [1000.0, 1006.0, 1012.0]
    frames = [_frame(10), _frame(40), _frame(70)]

    def _script(index):
        if index == 0:
            return RuntimeError("model_down")
        if index == 1:
            return ""  # 空文本 → 主链同款 empty_description（ValueError）
        return "段 2 答案"

    provider = _ScriptedProvider(script=_script)
    _run_worker(str(db), event_id, provider, frames=frames,
                source_frames=[_source_frame_entry(
                    obs_ids[:1] if i == 0 else [], at)
                    for i, at in enumerate(times)],
                wait_calls=4)
    # 主调用 1 次 + 三段各 1 次：失败不重试（每段恰一次调用）
    assert len(provider.calls) == 4
    block = _segment_questions(str(db), event_id)
    assert [entry["segment_index"] for entry in block] == [0, 1, 2]
    assert [entry["status"] for entry in block] == \
        ["error:RuntimeError", "error:ValueError", "answered"]
    # 失败条目不冒充答案
    assert block[0]["answer"] is None and block[0]["model_ref"] is None
    assert block[1]["answer"] is None and block[1]["model_ref"] is None
    assert block[2]["answer"] == "段 2 答案"
    with EventStore(str(db)) as store:
        assert store.description_versions(event_id) != []


def test_segment_labels_clone_kept_for_followups():
    """支撑面：带标签记录经克隆（with_reason/_with_segment）不丢段号。"""
    record = _SegmentedFrameFact(_frame(FILL_SEG_A), frame_id="s0",
                                 observed_at=1000.0, event_id="E",
                                 observation_ids=("o0",), segment_index=3)
    assert record.segment_index == 3
    clone = record.with_reason("latest")
    assert isinstance(clone, FrameFact)
    assert clone.segment_index == 3
    assert clone.event_id == "E"
