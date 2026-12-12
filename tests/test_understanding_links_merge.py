"""解法②「理解链接线」测试：关联两段材料同看 + 过程段分段标签。

对应 scam/understanding_worker.py 的两处扩展（offscreen、无网络）：

1. 关联材料并入：handoff 组装读 ``EventStore.list_event_links``，对
   kind='quiesce_split' 的可逆关联把**对方事件**的观察**追加**并入
   （逐条带 ``_source_event_id``），两段材料放在一起看；逐帧来源经
   ``FrameFact.event_id``、落库 source_frames 与 request_manifest
   （event_id/segment_index）区分——v1 语义：帧只来自主事件提交，
   不伪造关联事件的帧；描述与账目仍归属主事件（共享主事件预算的
   v1 限制由模块 docstring 登记，测试锁定"归属事件不变"）。
2. 无 link：不并入，行为与现盘一致。
3. list_event_links 抛错：放弃并入，主链照常出描述。
4. 过程段标签：按 observed_at（gap_s=5.0）给逐帧记录附 segment_index，
   间隔 >5s 分段（0/1），≤5s 同段；标签随 request_manifest 透传。

不按段拆问（第三步）待预算与调用次数设计，本文件不锁定该行为。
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
from scam.understanding_worker import (_attach_segment_indexes,
                                       UnderstandingWorker)

FRAME = np.zeros((360, 640, 3), dtype=np.uint8)


class _CapturingProvider:
    """记录每次调用的 prompt/frames/frames_meta；返回固定文本。"""

    def __init__(self):
        self.calls = []

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls.append({"prompt": prompt, "frames": list(frames_bgr),
                           "meta": frames_meta})
        return {"text": "画面中出现一名人员"}


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _object_obs(camera_id, run_id, observed_at, object_ref="trk7"):
    """带归一化 bbox 的对象观察（生产形态：拆图/关系推理要用的框）。"""
    return Observation.build(
        camera_id=camera_id, run_id=run_id, kind="object",
        observed_at=observed_at,
        frame_id="%s:obj:7:%d" % (camera_id,
                                  int(round(observed_at * 1000.0))),
        object_ref=object_ref,
        payload={"bbox": [0.1, 0.1, 0.2, 0.2], "cls": "person",
                 "conf": 0.9})


def _seed_quiesce_split(db_path, *, merge_gap_s=10.0):
    """种两个被静默间隔拆开的事件：A（闭合）+ B（开放）+ 可逆关联。

    用真投影器自然产生 quiesce_split（与生产同一条写入路径），返回
    (a_id, b_id)。
    """
    with EventStore(db_path) as store:
        projector = EventProjector(store, merge_gap_s=merge_gap_s,
                                   quiesce_s=30.0)
        decisions_a = projector.observe(_object_obs("cam1", "run1", 1000.0))
        decisions_b = projector.observe(_object_obs(
            "cam1", "run1", 1000.0 + merge_gap_s + 5.0))
        a_id = decisions_a[0].event_id
        b_id = decisions_b[-1].event_id
        assert a_id and b_id and a_id != b_id
        links = store.list_event_links(b_id)
        assert any(row["kind"] == "quiesce_split" for row in links)
    return a_id, b_id


def _seed_single_event(db_path):
    """种单个开放事件（无任何关联）：行为对照基线。"""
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
    """最小 source_frames 行（生产形态的必需身份：真实采样时刻）。"""
    return {"source_id": "cam1:src:%d" % int(round(observed_at * 1000.0)),
            "observed_at": observed_at, "camera_id": "cam1",
            "run_id": "run1", "boxes": (), "labels": (),
            "confidences": (), "facts": ("person×1",),
            "observation_ids": tuple(observation_ids)}


def _run_worker(db_path, event_id, monkeypatch, *, frames, source_frames):
    """跑一次完整理解；捕获 build_l1_handoff 入参与模型请求清单。

    返回 (handoff_kwargs, provider)。handoff_kwargs 是组装 handoff 时的
    关键字参数（observations / frame_records 在这里断言）。
    """
    import scam.understanding_worker as uw

    provider = _CapturingProvider()
    capture = {}
    real_build = uw.build_l1_handoff

    def _spy(**kwargs):
        capture.update(kwargs)
        return real_build(**kwargs)

    monkeypatch.setattr(uw, "build_l1_handoff", _spy)
    worker = UnderstandingWorker(str(db_path), provider,
                                 model_ref="test-model")
    worker.start()
    try:
        assert worker.submit(
            event_id, frames[-1],
            observed_at=source_frames[-1]["observed_at"],
            frames=frames, object_facts=("person×1",),
            source_frames=source_frames)
        assert _wait_for(lambda: worker.status()["ok"] == 1), \
            worker.status()
    finally:
        worker.close()
    return capture, provider


def _latest_payload(db_path, event_id):
    """最新一版描述的 payload（dict）。"""
    with EventStore(db_path) as store:
        versions = store.description_versions(event_id)
        assert len(versions) == 1
        return json.loads(versions[0]["payload"]), versions[0]["source"]


def test_quiesce_split_materials_viewed_together(tmp_path, monkeypatch):
    """quiesce_split 关联两事件：材料同看 + 逐帧来源区分 + 归属不变。"""
    db = tmp_path / "events.db"
    a_id, b_id = _seed_quiesce_split(str(db))
    obs_ids_b = _observation_ids_of(str(db), b_id)
    capture, provider = _run_worker(
        str(db), b_id, monkeypatch, frames=[FRAME],
        source_frames=[_source_frame_entry(obs_ids_b, 1015.0)])

    # 1) handoff observations：两事件材料同看，逐条标注来源事件
    observations = capture["observations"]
    merged = [o for o in observations
              if o.get("_source_event_id") == a_id]
    own = [o for o in observations if "_source_event_id" not in o]
    assert own and merged, observations
    assert all(o["observed_at"] == pytest.approx(1000.0) for o in merged)
    assert all(o["observed_at"] == pytest.approx(1015.0) for o in own)
    # 追加、不排序覆盖：主事件观察在前，并入的挂在尾部
    assert observations[len(own):] == merged

    # 2) 逐帧 event_id：frame_records 保留各自事件归属（帧只来自主事件
    #    提交，不伪造关联事件的帧）；handoff 归属事件仍是主事件 B
    assert capture["event_id"] == b_id
    frame_records = capture["frame_records"]
    assert frame_records
    assert all(record.event_id == b_id for record in frame_records)

    # 3) 请求清单逐帧透传来源事件与段标签
    meta = provider.calls[-1]["meta"]
    assert meta
    assert all(entry["event_id"] == b_id for entry in meta)
    assert all("segment_index" in entry for entry in meta)

    # 4) 落库：source_frames 与 request 同样带 event_id；描述仍归属主事件
    payload, source = _latest_payload(str(db), b_id)
    assert source == "vlm"
    assert [f["event_id"] for f in payload["source_frames"]] == [b_id]
    assert all(entry["event_id"] == b_id
               for entry in payload["request"]["images"])

    # 5) 并入只服务 B 的理解：A 没有新增描述、事件行未被改写
    with EventStore(str(db)) as store:
        assert store.description_versions(a_id) == []
        assert store.get_event(a_id)["state"] == "closed"
        assert store.get_event(b_id)["state"] == "open"


def test_no_link_keeps_existing_behavior(tmp_path, monkeypatch):
    """无 link：不并入任何观察，行为与现盘一致。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    obs_ids = _observation_ids_of(str(db), event_id)
    capture, provider = _run_worker(
        str(db), event_id, monkeypatch, frames=[FRAME],
        source_frames=[_source_frame_entry(obs_ids, 1000.0)])
    observations = capture["observations"]
    assert observations
    assert all("_source_event_id" not in o for o in observations)
    assert len(observations) == len(obs_ids)
    meta = provider.calls[-1]["meta"]
    assert all(entry["event_id"] == event_id for entry in meta)


def test_list_event_links_failure_keeps_main_chain(tmp_path, monkeypatch):
    """list_event_links 抛错：放弃并入，只处理主事件，主链不崩。"""
    db = tmp_path / "events.db"
    a_id, b_id = _seed_quiesce_split(str(db))
    obs_ids_b = _observation_ids_of(str(db), b_id)

    def _boom(self, event_id):
        raise RuntimeError("event_links_unavailable")

    monkeypatch.setattr(EventStore, "list_event_links", _boom)
    capture, provider = _run_worker(
        str(db), b_id, monkeypatch, frames=[FRAME],
        source_frames=[_source_frame_entry(obs_ids_b, 1015.0)])
    observations = capture["observations"]
    assert observations
    assert all("_source_event_id" not in o for o in observations)
    assert all(o["observed_at"] == pytest.approx(1015.0)
               for o in observations)
    # 主链照常出描述
    payload, source = _latest_payload(str(db), b_id)
    assert source == "vlm"
    assert payload["source_frames"][0]["event_id"] == b_id


def test_segment_labels_split_and_group():
    """过程段标签：>5s 分两段（0/1），≤5s 同段，无时刻如实不标。"""
    # 间隔 6s > 5s：分属两段
    far_a = FrameFact(FRAME, frame_id="fa", observed_at=1000.0,
                      observation_ids=("o1",), event_id="E")
    far_b = FrameFact(FRAME, frame_id="fb", observed_at=1006.0,
                      observation_ids=("o2",), event_id="E")
    labeled = _attach_segment_indexes([far_a, far_b])
    assert [r.segment_index for r in labeled] == [0, 1]
    # 记录本体不被就地改写（标签走克隆，不动调用方的记录）
    assert labeled[0] is not far_a

    # 恰等于 gap_s 不拆（">" 语义，与投影器归并窗判定一致）
    edge_a = FrameFact(FRAME, frame_id="fe", observed_at=2000.0,
                       observation_ids=("o5",), event_id="E")
    edge_b = FrameFact(FRAME, frame_id="ff", observed_at=2005.0,
                       observation_ids=("o6",), event_id="E")
    assert ([r.segment_index for r in
             _attach_segment_indexes([edge_a, edge_b])] == [0, 0])

    # 间隔 4s ≤ 5s：同段
    near_a = FrameFact(FRAME, frame_id="fc", observed_at=1000.0,
                       observation_ids=("o3",), event_id="E")
    near_b = FrameFact(FRAME, frame_id="fd", observed_at=1004.0,
                       observation_ids=("o4",), event_id="E")
    assert ([r.segment_index for r in
             _attach_segment_indexes([near_a, near_b])] == [0, 0])

    # 无采样时刻的记录：如实不标，不猜时刻
    naked = FrameFact(FRAME)
    out = _attach_segment_indexes([naked])
    assert out[0].__class__ is FrameFact

    # 克隆（with_reason）不丢标签
    clone = labeled[1].with_reason("latest")
    assert clone.segment_index == 1
    assert clone.event_id == "E"


def test_segment_labels_reach_request_manifest(tmp_path, monkeypatch):
    """两帧间隔 >5s：请求清单逐帧带 segment_index 0/1 与来源事件。"""
    db = tmp_path / "events.db"
    event_id = _seed_single_event(str(db))
    obs_ids = _observation_ids_of(str(db), event_id)
    capture, provider = _run_worker(
        str(db), event_id, monkeypatch, frames=[FRAME, FRAME],
        source_frames=[_source_frame_entry(obs_ids[:1], 1000.0),
                       _source_frame_entry([], 1006.0)])
    # handoff 的 frame_records 本身带标签
    assert [getattr(r, "segment_index", None)
            for r in capture["frame_records"]] == [0, 1]
    meta = provider.calls[-1]["meta"]
    assert [entry["segment_index"] for entry in meta] == [0, 1]
    assert [entry["event_id"] for entry in meta] == [event_id, event_id]
    # 落库的最终请求清单同样可核对
    payload, _source = _latest_payload(str(db), event_id)
    assert ([entry["segment_index"]
             for entry in payload["request"]["images"]] == [0, 1])
