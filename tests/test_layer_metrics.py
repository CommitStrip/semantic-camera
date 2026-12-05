"""分层度量：三层各自的产出/延迟/成本必须真的被算出来，准确率没有标注就写未测。"""

from __future__ import annotations

import json

import numpy as np
import pytest

from scam.convergence_evidence import save_crop_image, save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.layer_metrics import collect, render_text
from scam.observation import Observation


def _seed(tmp_path):
    db = tmp_path / "events.db"
    frame = np.zeros((360, 640, 3), np.uint8)
    ids = []
    with EventStore(str(db)) as store:
        for index in range(2):
            decisions = EventProjector(store).observe(Observation.build(
                camera_id="cam1", run_id="r%d" % index, kind="motion",
                observed_at=1000.0 + index * 600, frame_id="f%d" % index))
            event_id = [d.event_id for d in decisions
                        if d.action == "opened"][-1]
            ids.append(event_id)
            store.add_description("desc:%s:v1" % event_id, event_id, 1, "vlm",
                                  "一名穿白色上衣的人走过门口", "low",
                                  model_ref="m", t_created=1002.0 + index * 600,
                                  payload={"object_facts": ["person×1"]})
            store.record_understanding_attempt(
                "att:%s:1" % event_id, event_id, "ok", model_ref="m")
        # 第二个事件再补一版（L2 追加）+ 一条叙事（L3）
        store.add_description("desc:%s:v2" % ids[1], ids[1], 2, "vlm",
                              "他停下来看了看门口", "low", model_ref="m",
                              t_created=1610.0, payload={"covers_close": True})
        store.add_description("desc:%s:v3" % ids[1], ids[1], 3, "vlm",
                              "依据：画面里有一个人\n推断：可能在等人\n不确定：看不清面部",
                              "low", model_ref="m", t_created=1630.0,
                              payload={"layer": "narrative", "inference": True,
                                       "honest_unknown": True})
        store.record_understanding_attempt(
            "att:%s:bad" % ids[1], ids[1], "failed", model_ref="m")
        store.close_event(ids[0], t_end=1060.0, end_reason="quiesce_timeout")
        store.close_event(ids[1], t_end=1660.0, end_reason="quiesce_timeout")
    # 帧内容必须不同：证据按内容哈希去重，相同的帧只会留下一条。
    for index, (event_id, when) in enumerate(zip(ids, (1000.0, 1600.0))):
        unique = np.full((360, 640, 3), index + 1, np.uint8)
        save_event_frame(str(db), "cam1", event_id, unique, observed_at=when)
    save_crop_image(str(db), "cam1", ids[0], frame, crop_id="crop:1",
                    observed_at=1000.0)
    return db, ids


def test_missing_db_is_reported_not_faked(tmp_path):
    report = collect(str(tmp_path / "nope.db"))
    assert report["available"] is False
    assert "db_missing" in report["problems"]
    assert "不可用" in render_text(report)


def test_l1_counts(tmp_path):
    db, ids = _seed(tmp_path)
    report = collect(str(db))
    assert report["L1"]["events"] == 2
    assert report["L1"]["observations"] >= 2
    assert report["L1"]["frame_evidence"] == 2
    assert report["L1"]["events_open"] == 0
    assert "attach_late_share" in report["L1"]


def test_l2_counts_and_second_version_latency(tmp_path):
    db, _ids = _seed(tmp_path)
    report = collect(str(db))
    assert report["L2"]["crop_evidence"] == 1
    assert report["L2"]["versions_covering_close"] == 1
    assert report["L2"]["failed_attempts"] == 1
    latency = report["L2"]["second_version_latency"]
    assert latency["n"] == 1
    assert latency["p50"] == pytest.approx(8.0)   # 1602s 的第一版 → 1610s 的第二版


def test_l3_narrative_counts(tmp_path):
    db, _ids = _seed(tmp_path)
    report = collect(str(db))
    assert report["L3"]["versions"] == 4
    assert report["L3"]["narratives"] == 1
    assert report["L3"]["narratives_honest_unknown"] == 1
    assert report["L3"]["inference_versions"] == 1
    assert report["L3"]["first_visible_latency"]["n"] == 2


def test_cost_counts_calls(tmp_path):
    db, _ids = _seed(tmp_path)
    report = collect(str(db))
    assert report["cost"]["model_calls_recorded"] == 2
    assert report["cost"]["events"] == 2
    assert report["cost"]["chars_out"] > 0


def test_accuracy_is_unmeasured_without_labels(tmp_path):
    db, _ids = _seed(tmp_path)
    report = collect(str(db))
    assert report["accuracy"]["measured"] is False
    assert report["accuracy"]["reason"] == "no_human_labels"
    assert "未测" in render_text(report)


def test_report_is_json_serialisable(tmp_path):
    db, _ids = _seed(tmp_path)
    text = json.dumps(collect(str(db)), ensure_ascii=False)
    assert "layer-metrics" in text


def test_http_endpoint(tmp_path):
    import threading
    import urllib.request
    from scam.server import WorkbenchServer, WorkbenchState
    db, _ids = _seed(tmp_path)
    state = WorkbenchState(str(tmp_path / "old.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = "http://%s:%d/api/stats/layers" % server.server_address[:2]
        with urllib.request.urlopen(url, timeout=15) as response:
            payload = json.loads(response.read())
        assert payload["schema"] == "scam.layer-metrics/v1"
        assert payload["L1"]["events"] == 2
    finally:
        server.shutdown()
        server.server_close()


def test_archive_observations_are_not_counted_as_latency(tmp_path):
    """归档观察是"事件闭合后才到"的补记，不能算进实时性延迟。

    实测曾因把两者混在一起，得出 37.6% 观察"晚挂载"的假结论。
    """
    from scam.event_projector import EventProjector
    from scam.observation import Observation

    import time as _time

    db = tmp_path / "events.db"
    base = _time.time() - 30      # 用真实时钟，否则与挂载时刻不可比
    with EventStore(str(db)) as store:
        projector = EventProjector(store, merge_gap_s=1.0, quiesce_s=300.0)
        projector.observe(Observation.build(
            camera_id="cam1", run_id="r", kind="motion",
            observed_at=base, frame_id="f1"))
        # 先让时间跨过归并窗，把第一个事件闭合
        projector.observe(Observation.build(
            camera_id="cam1", run_id="r", kind="motion",
            observed_at=base + 10, frame_id="f2"))
        # 再补一条"迟到且落在已闭合事件窗内"的观察：只能归档，不能重开事件
        projector.observe(Observation.build(
            camera_id="cam1", run_id="r", kind="motion",
            observed_at=base + 5, frame_id="f3"))
    report = collect(str(db))
    l1 = report["L1"]
    assert l1["late_archive_observations"] == 1
    # 归档那条必须被排除在成员延迟统计之外：3 条观察里只有 2 条是成员。
    assert l1["attach_latency"]["n"] == 2