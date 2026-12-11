"""Linux NVR 第一刀：文件/合成源走上当前 EventStore 理解链。

证据等级：隔离配置、隔离库、运动观察桩、理解桩。本箱无已校验 VUS 检出，
不得把本测试写成真实 VUS / 真机 RTSP / 模型质量已验收。默认增量与
默认增强保持关闭。
"""

from __future__ import annotations

import json
import time

import cv2
import numpy as np
import pytest

from scam.event_store import EventStore
from scam.linux_nvr import main as linux_nvr_main
from scam.source import MediaFileSource
from scam.nvr_runtime import ConvergenceRuntime
from scam.vus_adapter import VusObservationAdapter


def _video(path, frames=40, fps=10.0, active=(10, 20), size=(640, 360)):
    # 理解链会拒绝低于 640x360 的帧（MIN_FRAME_PIXELS），小图开得了事件
    # 却写不出描述，不能拿来验收进行中理解。
    width, height = size
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"),
                             fps, (width, height))
    assert writer.isOpened()
    for index in range(frames):
        value = 200 if active[0] <= index < active[1] else 10
        writer.write(np.full((height, width, 3), value, np.uint8))
    writer.release()
    return str(path)


class _MotionPipeline:
    """亮帧给一条运动观察（替代 VUS 变化检测，只用于隔离验收）。"""

    def process_frame(self, frame, ts):
        if float(frame.mean()) > 100:
            return [{"type": "motion", "t": ts, "motion_ratio": 0.5}]
        return []


class _Provider:
    """理解桩。不是质量证据，只证明进行中提交能落库。"""

    model_ref = "stub:linux-nvr-first-cut-not-quality"

    def __init__(self):
        self.calls = []

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.calls.append({
            "n_frames": len(frames or []),
            "prompt_prefix": str(prompt or "")[:80],
            "t": time.time(),
        })
        return {"text": "描述：画面出现明显变化。\n不确定：无"}


def _factory(monkeypatch, provider):
    import scam.vus_runtime as vus_runtime
    monkeypatch.setattr(vus_runtime, "ensure_vus_importable",
                        lambda *a, **k: (None, {"commit": "test"}))

    def factory(venue, cameras, *, event_db, media_runs, **kwargs):
        def adapter_factory(camera):
            media = media_runs[camera["id"]]
            source = MediaFileSource(media["path"])
            assert source.open()
            return VusObservationAdapter(
                camera_id=camera["id"], run_id=media["run_id"],
                source=source, pipeline=_MotionPipeline(),
                media_anchor=media["anchor"],
                media_time_kind=media["time_kind"])
        return ConvergenceRuntime(
            cameras, event_db=event_db, adapter_factory=adapter_factory,
            media_runs=media_runs, quiesce_s=kwargs.get("quiesce_s", 30.0),
            merge_gap_s=kwargs.get("merge_gap_s", 10.0),
            stop_event=kwargs.get("stop_event"),
            understanding_provider=provider,
            understanding_model_ref=provider.model_ref)
    return factory


def _venue():
    # 无管理员规则、无人物检测器：运动必须仍能开事件。
    return {
        "version": "0.3",
        "cameras": [{
            "id": "gate",
            "enabled": True,
            "source": "unused.avi",
            "source_kind": "file",
            "detector": {"engine": "none"},
            "zones": [],
            "schedule": [{"from": "00:00", "to": "23:59"}],
        }],
        # 显式维持产品默认：不打开增量，不打开增强。
        "l3": {"enabled": False, "incremental": {"enabled": False}},
        "enhancement": {"enabled": False},
    }


def _description_stages(db_path):
    with EventStore(db_path) as store:
        rows = store.conn.execute(
            "SELECT event_id, version, payload FROM description_versions"
            " ORDER BY event_id, version").fetchall()
    stages = []
    for row in rows:
        payload = json.loads(row["payload"] or "{}")
        stages.append({
            "event_id": row["event_id"],
            "version": row["version"],
            "stage": payload.get("stage"),
        })
    return stages


def test_linux_nvr_analyze_motion_opens_event_and_mid_event_understanding(
        tmp_path, monkeypatch):
    video = _video(tmp_path / "clip.avi")
    cfg = tmp_path / "cameras.json"
    cfg.write_text(json.dumps(_venue(), ensure_ascii=False), encoding="utf-8")
    db = tmp_path / "events-v3.db"
    provider = _Provider()
    rc = linux_nvr_main(
        ["--analyze", video, "--config", str(cfg), "--db", str(db),
         "--no-workbench", "--quiesce", "0.5", "--camera", "gate"],
        runtime_factory=_factory(monkeypatch, provider))
    assert rc == 0, "linux_nvr.main --analyze 未成功完成"

    with EventStore(db) as store:
        events = store.conn.execute(
            "SELECT event_id, state, camera_id FROM events").fetchall()
        runs = store.conn.execute(
            "SELECT run_id, state, mode FROM runs").fetchall()
        observations = store.conn.execute(
            "SELECT kind FROM observations").fetchall()
    assert len(runs) == 1, runs
    assert runs[0]["state"] == "completed"
    assert runs[0]["mode"] == "analyze"
    kinds = {row["kind"] for row in observations}
    assert "motion" in kinds, kinds
    assert len(events) >= 1, events
    assert all(row["state"] == "closed" for row in events)
    # 无规则、无人检：事件仍存在。
    stages = _description_stages(db)
    assert stages, "理解桩被调用后应有 description_versions 落库"
    stage_names = {item["stage"] for item in stages}
    assert "onset" in stage_names, (
        "没有 onset 描述，不能声称理解可在事件进行中提交：%r" % (stages,))
    assert provider.calls, "理解桩未被调用"
    # 默认增强/增量不得被本测试打开；只核场所档案原样写进运行，
    # 不把桩调用次数写成净收益证据。
    venue = json.loads(cfg.read_text(encoding="utf-8"))
    assert venue["enhancement"]["enabled"] is False
    assert venue["l3"]["incremental"]["enabled"] is False


def test_linux_nvr_cli_analyze_without_vus_refuses(tmp_path):
    """本箱无已校验 VUS 时，生产适配器必须拒绝，不得悄悄改走旧 SlowCore。"""
    import os
    import subprocess
    import sys

    video = _video(tmp_path / "clip.avi")
    cfg = tmp_path / "cameras.json"
    cfg.write_text(json.dumps(_venue(), ensure_ascii=False), encoding="utf-8")
    db = tmp_path / "events-v3.db"
    log = tmp_path / "cli.log"
    proc = subprocess.run(
        [sys.executable, "-u", "-m", "scam.linux_nvr",
         "--analyze", video, "--config", str(cfg), "--db", str(db),
         "--no-workbench", "--quiesce", "0.5"],
        cwd=str(tmp_path),
        stdout=log.open("w"), stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"},
        timeout=60)
    text = log.read_text(encoding="utf-8", errors="replace")
    assert proc.returncode != 0, text
    assert "SlowWorker" not in text
    # 拒绝原因应可见（VUS 缺失或合同不符）；不要求特定中文全句稳定不变。
    lowered = text.lower()
    assert ("vus" in lowered) or ("拒绝" in text) or ("未启动" in text), text
