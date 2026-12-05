"""P3：L2 装配必须 fail-closed，缺模型不伪造关系。"""

from __future__ import annotations

import json

import scam.win11_convergence as conv


def _venue(tmp_path, l2=None, enhancement=None):
    payload = {"version": "0.3",
               "cameras": [{"id": "cam1", "enabled": True,
                            "source": "synthetic", "source_kind": "file",
                            "detector": {"engine": "none"}}]}
    if l2 is not None:
        payload["l2"] = l2
    if enhancement is not None:
        payload["enhancement"] = enhancement
    return payload


def test_l2_disabled_returns_no_runner():
    assert conv._build_l2_runner(_venue(None)) is None
    assert conv._build_l2_runner(_venue(None, l2={"enabled": False})) is None


def test_l2_enabled_without_paths_assembles_default_backend():
    """第 23 轮契约：enabled=true 但未写路径 -> 走默认 relsgg 装配。

    此前返回 None，导致新配置被记成 disabled/no_l2_runner。
    显式写旧式 repo_path/checkpoint 时仍以它为准（见下一个用例）。
    """
    runner = conv._build_l2_runner(_venue(None, l2={"enabled": True}))
    assert runner is not None, "应装配默认 relsgg 执行器"
    assert callable(runner)

def test_l2_enabled_with_missing_files_returns_none(tmp_path):
    runner = conv._build_l2_runner(_venue(None, l2={
        "enabled": True,
        "repo_path": str(tmp_path / "no-repo"),
        "checkpoint": str(tmp_path / "no-ckpt")}))
    assert runner is None, "模型文件不存在时不得构造 L2"


def test_l2_enabled_with_existing_paths_returns_runner(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    checkpoint = tmp_path / "ckpt.pth"
    checkpoint.write_bytes(b"x")
    runner = conv._build_l2_runner(_venue(None, l2={
        "enabled": True, "repo_path": str(repo),
        "checkpoint": str(checkpoint),
        "vocabulary": ["holding"], "vocabulary_id": "v1"}))
    assert callable(runner)


def test_enhancement_without_l2_still_builds(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    report = {"schema": "scam.baseline-compare/v1", "video": str(video),
              "ok": True,
              "baseline": {"exit": 0, "produced_events": True,
                           "counts": {"events": 1, "evidence": 1,
                                      "notifications": 1}},
              "candidate": {"exit": 0, "produced_events": True,
                            "counts": {"events": 1, "evidence": 1,
                                       "notifications": 1}}}
    evidence = tmp_path / "e.json"
    evidence.write_text(json.dumps(report), encoding="utf-8")
    pipeline = conv._build_enhancement(_venue(
        tmp_path, enhancement={"enabled": True, "evidence": str(evidence),
                               "baseline_video": str(video)}))
    assert pipeline is not None
    assert pipeline.l2_runner is None        # 无 L2 配置时不伪造
