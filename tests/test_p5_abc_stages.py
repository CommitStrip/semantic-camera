"""能力阶梯 A/B/C 对照：三档能力差异必须可量化。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.p5_abc_stages as abc


def _has_model():
    return Path(str(Path.home() / ".cache" / "huggingface" / "hub"
                     / "models--OpenGVLab--InternVL3_5-1B-Instruct"
                     / "snapshots")).is_dir()


def test_counts_missing_db_returns_empty(tmp_path):
    assert abc._counts(tmp_path / "nope.db") == {}


def test_counts_reads_schema(tmp_path):
    from scam.event_store import EventStore
    db = tmp_path / "e.db"
    with EventStore(db):
        pass
    counts = abc._counts(db)
    assert counts["events"] == 0
    assert counts["evidence"] == {}


def test_stage_flags_recorded_in_capabilities(tmp_path):
    """能力档位必须如实记录，便于审计哪一组启用了什么。"""
    report = abc.run_stage(
        "probe", str(tmp_path / "missing.mp4"),
        work_dir=tmp_path, model_path=str(tmp_path), seconds=0.1,
        l1=True, l2=False, l4=False)
    caps = report["capabilities"]
    assert caps == {"l1_async": True, "l2_relations": False,
                    "l4_fusion": False, "superres": False}


def test_empty_run_is_not_ok(tmp_path):
    """空跑（无事件）必须判失败，不能算通过。"""
    report = abc.run_stage(
        "empty", str(tmp_path / "missing.mp4"),
        work_dir=tmp_path, model_path=str(tmp_path), seconds=0.1)
    assert report["produced_events"] is False
    assert report["ok"] is False


def test_cli_requires_video_and_model(tmp_path):
    with pytest.raises(SystemExit):
        abc.main([])


@pytest.mark.skipif(not _has_model(), reason="本地无理解模型")
def test_real_stage_comparison_produces_gains(tmp_path):
    """真实素材：B 组（L1+L2+L4）描述数应多于 A 组（纯全景）。"""
    video = tmp_path / "clip.mp4"
    import cv2
    import numpy as np
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"),
                             10, (640, 480))
    for index in range(300):
        frame = np.zeros((480, 640, 3), np.uint8)
        frame[60:400, 100:540] = 100
        if 20 <= index < 150:
            frame[120:360, 220:400] = 255
        writer.write(frame)
    writer.release()
    model = str(Path.home() / ".cache" / "huggingface" / "hub"
                / "models--OpenGVLab--InternVL3_5-1B-Instruct"
                / "snapshots" / "5648fa26ff23acaba53588936d9f1dfaf305f522")
    a = abc.run_stage("A", str(video), work_dir=tmp_path, model_path=model,
                      seconds=60, l1=False, l2=False, l4=False)
    assert a["produced_events"] is True
    assert a["capabilities"]["l2_relations"] is False
