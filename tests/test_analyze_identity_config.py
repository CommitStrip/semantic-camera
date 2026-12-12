"""文件分析运行身份扩展测试（配置指纹、显式重跑、原片状态与旧调用兼容）。

离线运行、无需网络、不写用户 HOME：
使用临时目录 + 空假视频文件（identity 只看 stat）+ 真实 EventStore 与
ConvergenceRuntime（内存帧源桩），验证：
1. 同文件同配置两次 analyze_file → 第二次 already_completed 且 run_id/config_fingerprint 一致；
2. 同文件换 config_fingerprint（显式或经场所配置自动提取）→ 开 :r2 新运行、保留旧运行；
3. force_new_run=True 同配置 → 也开新运行（:r2 / :r3）；
4. 未完成运行同身份重入 → 沿用原 run_id 与原时间锚点、不新增序号、观察去重不复制事件；
5. path 不存在/不可读/被替换 → 返回明确状态而非裸异常、已有证据完好；
6. 旧调用 analyze_run_identity(path) 不传新参时返回结构完全兼容。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading

import numpy as np
import pytest

from scam.event_store import EventStore
from scam.nvr_runtime import (
    ConvergenceRuntime,
    analyze_config_fingerprint,
    analyze_file,
    analyze_run_identity,
    describe_analyze_run,
)


class _MemoryMediaSource:
    """无磁盘解码的内存帧源：支持在空假视频文件上走真实运行时与事件库。"""

    def __init__(self, *, frames=20, fps=10.0, active=(4, 10),
                 interrupt_after=None, stop_event=None):
        self._frames = frames
        self._fps = float(fps)
        self._active = active
        self._interrupt_after = interrupt_after
        self._stop_event = stop_event
        self._index = 0
        self.exhausted = False
        self.generation = 0

    def open(self):
        return True

    def read(self):
        if (self._interrupt_after is not None
                and self._index >= self._interrupt_after):
            if self._stop_event is not None:
                self._stop_event.set()
            return False, None, 0.0
        if self._index >= self._frames:
            self.exhausted = True
            return False, None, 0.0
        value = 200 if self._active[0] <= self._index < self._active[1] else 10
        frame = np.full((32, 32, 3), value, np.uint8)
        ts = self._index / self._fps
        self._index += 1
        return True, frame, ts

    def close(self):
        pass


class _BrightMotionPipeline:
    """亮帧产出一条运动观察（复用 test_analyze_mode 的极简测试装配口径）。"""

    def process_frame(self, frame, ts):
        if float(frame.mean()) > 100:
            return [{"type": "motion", "t": ts, "motion_ratio": 0.5}]
        return []


def _make_factory(monkeypatch, *, calls=None, frames=20, active=(4, 10),
                  interrupt_after=None):
    import scam.vus_runtime as vus_runtime
    monkeypatch.setattr(vus_runtime, "ensure_vus_importable",
                        lambda *a, **k: (None, {"commit": "test"}))
    from scam.vus_adapter import VusObservationAdapter

    def factory(venue, cameras, *, event_db, media_runs, **kwargs):
        if calls is not None:
            calls.append({
                "cameras": [dict(c) for c in cameras],
                "media_runs": {k: dict(v) for k, v in media_runs.items()},
            })
        stop_event = kwargs.get("stop_event") or threading.Event()

        def adapter_factory(camera):
            media = media_runs[camera["id"]]
            source = _MemoryMediaSource(
                frames=frames, active=active,
                interrupt_after=interrupt_after,
                stop_event=stop_event)
            assert source.open()
            return VusObservationAdapter(
                camera_id=camera["id"], run_id=media["run_id"],
                source=source, pipeline=_BrightMotionPipeline(),
                media_anchor=media["anchor"],
                media_time_kind=media["time_kind"])

        return ConvergenceRuntime(
            cameras, event_db=event_db, adapter_factory=adapter_factory,
            media_runs=media_runs,
            quiesce_s=kwargs.get("quiesce_s", 0.5),
            merge_gap_s=kwargs.get("merge_gap_s", 10.0),
            stop_event=stop_event)

    return factory


def _fake_video(tmp_path, name="clip.mp4", content=b""):
    path = tmp_path / name
    path.write_bytes(content)
    return path


def _read_run_payload(db_path, run_id):
    with EventStore(db_path) as store:
        row = store.get_run(run_id)
        assert row is not None, "缺少运行记录：%s" % (run_id,)
        payload = json.loads(row["payload"]) if row["payload"] else {}
        return dict(row), payload


# ---- 0. 配置指纹基础契约 ----------------------------------------------------

def test_config_fingerprint_none_and_empty_return_default():
    assert analyze_config_fingerprint(None) == "default"
    assert analyze_config_fingerprint({}) == "default"
    assert analyze_config_fingerprint(
        {"model": None, "classes": [], "rules": []}) == "default"
    assert analyze_config_fingerprint(
        {"detector": {}, "zones": []}) == "default"


def test_config_fingerprint_stable_and_sensitive():
    cfg_a = {
        "model": "yolov8n.onnx",
        "classes": ["person", "car"],
        "rules": [{"id": "r1", "type": "stay", "seconds": 10}],
    }
    cfg_a_reordered = {
        "rules": [{"seconds": 10, "type": "stay", "id": "r1"}],
        "classes": ["car", "person"],
        "model": "yolov8n.onnx",
    }
    fp_a = analyze_config_fingerprint(cfg_a)
    assert len(fp_a) == 16
    assert all(ch in "0123456789abcdef" for ch in fp_a)
    assert fp_a == analyze_config_fingerprint(cfg_a_reordered)

    # 改模型、改类别、改规则都必须改变指纹
    fp_model = analyze_config_fingerprint({**cfg_a, "model": "rtmdet-s.onnx"})
    fp_classes = analyze_config_fingerprint({**cfg_a, "classes": ["person"]})
    fp_rules = analyze_config_fingerprint({
        **cfg_a,
        "rules": [{"id": "r1", "type": "stay", "seconds": 20}],
    })
    assert len({fp_a, fp_model, fp_classes, fp_rules}) == 4


# ---- 1. 同文件同配置两次 analyze_file ---------------------------------------

def test_same_file_same_config_returns_already_completed(tmp_path, monkeypatch):
    video = _fake_video(tmp_path)
    db = tmp_path / "events-v3.db"
    calls = []
    factory = _make_factory(monkeypatch, calls=calls)
    fp = analyze_config_fingerprint(
        {"model": "yolo-v1", "classes": ["person"], "rules": [{"id": "r1"}]})

    first = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=factory, config_fingerprint=fp)
    second = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=factory, config_fingerprint=fp)

    assert len(calls) == 1, "第二次同配置已完成不应重复启动运行时"
    assert first["state"] == "completed"
    assert first["run_index"] == 1
    assert first["reused"] is False
    assert first["source_state"] == "available"
    assert first["run_id"] == "analyze:" + first["video_key"]
    assert first["config_fingerprint"] == fp

    assert second["state"] == "already_completed"
    assert second["run_id"] == first["run_id"]
    assert second["video_key"] == first["video_key"]
    assert second["config_fingerprint"] == fp
    assert second["run_index"] == 1
    assert second["reused"] is True
    assert second["source_state"] == "available"

    # summary 必须具备工作台可判定字段且可 JSON 序列化
    for res, expected_reused in ((first, False), (second, True)):
        summary = res["summary"]
        encoded = json.dumps(summary, ensure_ascii=False)
        decoded = json.loads(encoded)
        assert decoded["video_key"] == first["video_key"]
        assert decoded["config_fingerprint"] == fp
        assert decoded["run_index"] == 1
        assert decoded["reused"] is expected_reused
        assert decoded["source_state"] == "available"

    # 运行记录持久化校验
    row, payload = _read_run_payload(db, first["run_id"])
    assert row["state"] == "completed"
    assert payload["video_key"] == first["video_key"]
    assert payload["config_fingerprint"] == fp
    assert payload["run_index"] == 1


# ---- 2. 同文件换 config_fingerprint 开新运行（:r2 / :r3），旧运行保留 -------

def test_changed_config_fingerprint_opens_new_run_and_preserves_old(
        tmp_path, monkeypatch):
    video = _fake_video(tmp_path)
    db = tmp_path / "events-v3.db"
    calls = []
    factory = _make_factory(monkeypatch, calls=calls)

    fp1 = analyze_config_fingerprint(
        {"model": "yolo-v1", "classes": ["person"]})
    fp2 = analyze_config_fingerprint(
        {"model": "yolo-v2", "classes": ["person", "car"]})
    fp3 = analyze_config_fingerprint(
        {"model": "yolo-v2", "classes": ["person", "car"],
         "rules": [{"id": "stay-5s", "seconds": 5}]})

    r1 = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=factory, config_fingerprint=fp1)
    r2 = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=factory, config_fingerprint=fp2)
    r3 = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=factory, config_fingerprint=fp3)

    assert len(calls) == 3
    assert r1["video_key"] == r2["video_key"] == r3["video_key"]
    assert r1["run_id"] == "analyze:" + r1["video_key"]
    assert r2["run_id"] == "analyze:%s:r2" % r1["video_key"]
    assert r3["run_id"] == "analyze:%s:r3" % r1["video_key"]
    assert (r1["run_index"], r2["run_index"], r3["run_index"]) == (1, 2, 3)
    assert r2["config_fingerprint"] == fp2
    assert r2["summary"]["run_index"] == 2
    assert r2["summary"]["reused"] is False

    # 旧运行与旧事件全部保留，两次结果可并排查
    with EventStore(db) as store:
        runs = store.conn.execute(
            "SELECT * FROM runs WHERE camera_id=? ORDER BY started_at ASC",
            (r1["camera_id"],)).fetchall()
        assert [row["run_id"] for row in runs] == [
            r1["run_id"], r2["run_id"], r3["run_id"]]
        for expected_idx, expected_fp, row in zip(
                (1, 2, 3), (fp1, fp2, fp3), runs):
            payload = json.loads(row["payload"])
            assert payload["video_key"] == r1["video_key"]
            assert payload["config_fingerprint"] == expected_fp
            assert payload["run_index"] == expected_idx
            assert row["state"] == "completed"
        events = store.conn.execute(
            "SELECT run_id, state FROM events WHERE camera_id=?",
            (r1["camera_id"],)).fetchall()
        assert {e["run_id"] for e in events} == {
            r1["run_id"], r2["run_id"], r3["run_id"]}

    # 再用 fp1 跑一次：命中 r1 返回 already_completed，不新增 :r4
    r1_again = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=factory, config_fingerprint=fp1)
    assert r1_again["state"] == "already_completed"
    assert r1_again["run_id"] == r1["run_id"]
    assert r1_again["run_index"] == 1
    assert r1_again["reused"] is True
    assert len(calls) == 3


def test_venue_config_change_auto_derives_distinct_fingerprint(
        tmp_path, monkeypatch):
    """未显式传 config_fingerprint 时，自动从场所/模板相机配置派生指纹。"""
    video = _fake_video(tmp_path)
    db = tmp_path / "events-v3.db"
    factory = _make_factory(monkeypatch)

    venue_v1 = {"cameras": [{
        "id": "cam1", "source": str(video), "enabled": True,
        "detector": {"model": "m1.onnx", "classes": ["person"]},
    }]}
    venue_v2 = {"cameras": [{
        "id": "cam1", "source": str(video), "enabled": True,
        "detector": {"model": "m1.onnx", "classes": ["person", "car"]},
        "zones": [{"id": "z1", "rules": [{"type": "stay", "seconds": 5}]}],
    }]}

    first = analyze_file(venue_v1, str(video), event_db=str(db),
                         camera_id="cam1", runtime_factory=factory)
    same = analyze_file(venue_v1, str(video), event_db=str(db),
                        camera_id="cam1", runtime_factory=factory)
    second = analyze_file(venue_v2, str(video), event_db=str(db),
                          camera_id="cam1", runtime_factory=factory)

    assert first["state"] == "completed"
    assert first["config_fingerprint"] != "default"
    assert same["state"] == "already_completed"
    assert same["run_id"] == first["run_id"]
    assert second["state"] == "completed"
    assert second["run_id"] == first["run_id"] + ":r2"
    assert second["run_index"] == 2
    assert second["config_fingerprint"] != first["config_fingerprint"]


# ---- 3. force_new_run=True 同配置也开新运行（:r2 / :r3） --------------------

def test_force_new_run_same_config_opens_next_run_index(tmp_path, monkeypatch):
    video = _fake_video(tmp_path)
    db = tmp_path / "events-v3.db"
    calls = []
    factory = _make_factory(monkeypatch, calls=calls)
    fp = analyze_config_fingerprint({"model": "m1", "classes": ["person"]})

    first = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=factory, config_fingerprint=fp)
    forced = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=factory, config_fingerprint=fp, force_new_run=True)
    forced_again = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=factory, config_fingerprint=fp, force_new_run=True)

    assert len(calls) == 3
    assert first["run_id"] == "analyze:" + first["video_key"]
    assert forced["run_id"] == "analyze:%s:r2" % first["video_key"]
    assert forced_again["run_id"] == "analyze:%s:r3" % first["video_key"]
    assert forced["run_index"] == 2
    assert forced["config_fingerprint"] == fp
    assert forced["reused"] is False
    assert forced["summary"]["run_index"] == 2
    assert forced["summary"]["reused"] is False
    assert forced_again["run_index"] == 3

    # 旧运行记录保留，新运行持久化 force_new_run 与 run_index
    _, p1 = _read_run_payload(db, first["run_id"])
    _, p2 = _read_run_payload(db, forced["run_id"])
    assert p1["run_index"] == 1
    assert p2["run_index"] == 2
    assert p2["config_fingerprint"] == fp
    assert p2["force_new_run"] is True


# ---- 4. 未完成运行同身份重入：沿用原 run_id 与时间锚点，不新增序号 ----------

def test_interrupted_run_reentry_reuses_run_id_anchor_and_deduplicates(
        tmp_path, monkeypatch):
    video = _fake_video(tmp_path)
    db = tmp_path / "events-v3.db"
    fp = analyze_config_fingerprint({"model": "m1", "classes": ["person"]})

    # 第 1 次：活动帧（4..9）已落库成 1 条事件，在第 14 帧（片尾前）中断，固定显式 start_time
    interrupted_factory = _make_factory(monkeypatch, frames=20, active=(4, 10),
                                        interrupt_after=14)
    first = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        start_time=1700000100.0,
        runtime_factory=interrupted_factory, config_fingerprint=fp)
    assert first["state"] == "interrupted"
    assert first["run_index"] == 1
    assert first["run_id"] == "analyze:" + first["video_key"]

    with EventStore(db) as store:
        run_before = store.get_run(first["run_id"])
        assert run_before["state"] == "interrupted"
        assert run_before["media_anchor"] == pytest.approx(1700000100.0)
        obs_before = store.conn.execute(
            "SELECT COUNT(*) FROM observations WHERE run_id=?",
            (first["run_id"],)).fetchone()[0]
        events_before = store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=?",
            (first["run_id"],)).fetchone()[0]
        assert obs_before == 6
        assert events_before == 1

    # 第 2 次：同配置重入，故意给不同 start_time → 必须沿用原 run_id 与原时间锚点
    full_factory = _make_factory(monkeypatch, frames=20, active=(4, 10))
    resumed = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        start_time=1700999999.0,
        runtime_factory=full_factory, config_fingerprint=fp)

    assert resumed["state"] == "completed"
    assert resumed["run_id"] == first["run_id"], "未完成重入不得新增 :r2 序号"
    assert resumed["run_index"] == 1
    assert resumed["reused"] is True
    assert resumed["summary"]["reused"] is True
    assert resumed["summary"]["run_index"] == 1

    with EventStore(db) as store:
        all_runs = store.conn.execute("SELECT run_id FROM runs").fetchall()
        assert [r["run_id"] for r in all_runs] == [first["run_id"]]
        run_after = store.get_run(first["run_id"])
        assert run_after["media_anchor"] == pytest.approx(1700000100.0)
        assert run_after["start_source"] == "explicit"
        # 6 条观察全部按身份去重，不多不少，且不复制事件（仍为 1 条）
        obs_after = store.conn.execute(
            "SELECT COUNT(*) FROM observations WHERE run_id=?",
            (first["run_id"],)).fetchone()[0]
        assert obs_after == 6
        events = store.conn.execute(
            "SELECT * FROM events WHERE run_id=?",
            (first["run_id"],)).fetchall()
        assert len(events) == 1


def test_interrupted_r2_reentry_reuses_r2_without_creating_r3(
        tmp_path, monkeypatch):
    """第 2 次运行（:r2）中断后同配置重入，沿用 :r2 而不跳到 :r3。"""
    video = _fake_video(tmp_path)
    db = tmp_path / "events-v3.db"
    fp1 = analyze_config_fingerprint({"model": "m1"})
    fp2 = analyze_config_fingerprint({"model": "m2"})

    analyze_file({"cameras": []}, str(video), event_db=str(db),
                 runtime_factory=_make_factory(monkeypatch),
                 config_fingerprint=fp1)
    r2_interrupted = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        start_time=1700000200.0,
        runtime_factory=_make_factory(monkeypatch, interrupt_after=7),
        config_fingerprint=fp2)
    assert r2_interrupted["state"] == "interrupted"
    assert r2_interrupted["run_id"].endswith(":r2")
    assert r2_interrupted["run_index"] == 2

    r2_resumed = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        start_time=1700888888.0,
        runtime_factory=_make_factory(monkeypatch),
        config_fingerprint=fp2)
    assert r2_resumed["state"] == "completed"
    assert r2_resumed["run_id"] == r2_interrupted["run_id"]
    assert r2_resumed["run_index"] == 2
    assert r2_resumed["reused"] is True
    row, _ = _read_run_payload(db, r2_resumed["run_id"])
    assert row["media_anchor"] == pytest.approx(1700000200.0)


def test_legacy_interrupted_run_reentry_backfills_identity_payload(
        tmp_path, monkeypatch):
    """旧库遗留的未完成运行（payload 缺 video_key/config_fingerprint/run_index）
    重入时沿用原 run_id 与锚点，并补齐持久化字段。"""
    video = _fake_video(tmp_path)
    db = tmp_path / "events-v3.db"
    legacy_id = analyze_run_identity(video)
    with EventStore(db) as store:
        store.begin_run(
            legacy_id["run_id"], legacy_id["camera_id"], mode="analyze",
            time_kind="media_attested", media_anchor=1700000500.0,
            start_trusted=True, start_source="explicit",
            source_ref=legacy_id["path"],
            payload={"template_camera": None,
                     "size": legacy_id["size"],
                     "mtime_ns": legacy_id["mtime_ns"]})
        store.finish_run(legacy_id["run_id"], "interrupted")

    resumed = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=_make_factory(monkeypatch))
    assert resumed["state"] == "completed"
    assert resumed["run_id"] == legacy_id["run_id"]
    assert resumed["run_index"] == 1
    assert resumed["reused"] is True
    row, payload = _read_run_payload(db, legacy_id["run_id"])
    assert row["media_anchor"] == pytest.approx(1700000500.0)
    assert payload["video_key"] == legacy_id["video_key"]
    assert payload["config_fingerprint"] == "default"
    assert payload["run_index"] == 1


# ---- 5. 原片不存在 / 不可读 / 删除 / 替换 -----------------------------------

def test_missing_path_returns_source_unavailable_without_exception(tmp_path):
    db = tmp_path / "events-v3.db"
    missing = tmp_path / "does_not_exist.mp4"

    result = analyze_file({"cameras": []}, str(missing), event_db=str(db))

    assert result["state"] == "source_unavailable"
    assert result["source_state"] == "missing"
    assert result["run_id"] is None
    assert result["reused"] is False
    assert result["summary"]["source_state"] == "missing"
    assert result["summary"]["reused"] is False
    assert result["summary"]["playback_available"] is False
    assert json.loads(json.dumps(result["summary"], ensure_ascii=False))
    assert not db.exists(), "原片不可用时不应建空库或改写库文件"


def test_directory_and_unreadable_path_return_source_unavailable(tmp_path):
    db = tmp_path / "events-v3.db"
    folder = tmp_path / "dir_as_video"
    folder.mkdir()

    dir_res = analyze_file({"cameras": []}, str(folder), event_db=str(db))
    assert dir_res["state"] == "source_unavailable"
    assert dir_res["source_state"] == "not_a_file"
    assert dir_res["summary"]["source_state"] == "not_a_file"

    if os.geteuid() != 0:
        locked = _fake_video(tmp_path, name="locked.mp4", content=b"abc")
        locked.chmod(0)
        try:
            unreadable_res = analyze_file(
                {"cameras": []}, str(locked), event_db=str(db))
            assert unreadable_res["state"] == "source_unavailable"
            assert unreadable_res["source_state"] == "unreadable"
            assert unreadable_res["summary"]["source_state"] == "unreadable"
        finally:
            locked.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_deleted_or_replaced_source_keeps_existing_evidence_and_flags_state(
        tmp_path, monkeypatch):
    video = _fake_video(tmp_path, name="source.mp4", content=b"old-video")
    db = tmp_path / "events-v3.db"
    first = analyze_file(
        {"cameras": []}, str(video), event_db=str(db),
        runtime_factory=_make_factory(monkeypatch))
    assert first["state"] == "completed"

    with EventStore(db) as store:
        events_before = store.conn.execute(
            "SELECT event_id FROM events WHERE run_id=?",
            (first["run_id"],)).fetchall()
        obs_before = store.conn.execute(
            "SELECT observation_id FROM observations WHERE run_id=?",
            (first["run_id"],)).fetchall()
        assert events_before and obs_before

    # 原片被删除：再次 analyze_file 返回 source_unavailable，已有运行与证据完好
    video.unlink()
    after_delete = analyze_file({"cameras": []}, str(video), event_db=str(db))
    assert after_delete["state"] == "source_unavailable"
    assert after_delete["source_state"] == "missing"

    with EventStore(db) as store:
        run_row = store.get_run(first["run_id"])
        assert run_row["state"] == "completed"
        events_after = store.conn.execute(
            "SELECT event_id FROM events WHERE run_id=?",
            (first["run_id"],)).fetchall()
        obs_after = store.conn.execute(
            "SELECT observation_id FROM observations WHERE run_id=?",
            (first["run_id"],)).fetchall()
        assert [r["event_id"] for r in events_after] == [
            r["event_id"] for r in events_before]
        assert [r["observation_id"] for r in obs_after] == [
            r["observation_id"] for r in obs_before]
        desc_missing = describe_analyze_run(run_row)
        assert desc_missing["source_state"] == "missing"
        assert desc_missing["playback_available"] is False
        assert desc_missing["coverage_state"] == "not_collected"
        assert desc_missing["coverage_label"] == "历史记录未采集此项"

    # 同路径换成另一段视频：旧运行识别为 replaced（绝不引用错片）
    video.write_bytes(b"completely-different-replacement-video")
    with EventStore(db) as store:
        desc_replaced = describe_analyze_run(store.get_run(first["run_id"]))
        assert desc_replaced["source_state"] == "replaced"
        assert desc_replaced["playback_available"] is False


# ---- 6. 旧调用兼容：analyze_run_identity(path) ------------------------------

def test_analyze_run_identity_backward_compatible(tmp_path):
    video = _fake_video(tmp_path, name="compat.mp4", content=b"hello")
    ident = analyze_run_identity(video)

    full = os.path.abspath(str(video))
    info = os.stat(full)
    key = "%s|%d|%d" % (os.path.normcase(full), info.st_size, info.st_mtime_ns)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()

    # 现盘既有 5 个字段值与格式必须完全不变
    assert ident["path"] == full
    assert ident["run_id"] == "analyze:" + digest[:16]
    assert ident["camera_id"] == "file-" + digest[:8]
    assert ident["size"] == info.st_size
    assert ident["mtime_ns"] == info.st_mtime_ns

    # 新增字段齐备且语义清晰
    assert ident["video_key"] == digest[:16]
    assert ident["config_fingerprint"] == "default"
    assert ident["run_index"] == 1

    # force_new_run=True 与显式 run_index 扩展行为
    forced = analyze_run_identity(video, force_new_run=True)
    assert forced["video_key"] == ident["video_key"]
    assert forced["camera_id"] == ident["camera_id"]
    assert forced["run_index"] == 2
    assert forced["run_id"] == ident["run_id"] + ":r2"

    r3 = analyze_run_identity(video, config_fingerprint="abc12345",
                              run_index=3)
    assert r3["run_id"] == ident["run_id"] + ":r3"
    assert r3["config_fingerprint"] == "abc12345"
    assert r3["run_index"] == 3

    with pytest.raises(ValueError):
        analyze_run_identity(video, run_index=0)
    with pytest.raises(ValueError):
        analyze_run_identity(video, run_index=True)
