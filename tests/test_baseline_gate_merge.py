"""门控与环境基线解耦（2026-11-14）：基线不再决定是否检测。

检测门控只看画面变化（首帧 + 变化帧）。环境基线仍按自身节奏建立
（供注意力排序等消费方使用），但"基线未就绪"不再导致逐帧检测——
旧语义 `_baseline_needs_observation` 已随门控解耦删除。
"""

from __future__ import annotations

import time


def _runtime(tmp_path, baseline_db=None):
    from scam.win11_convergence import build_runtime
    venue = {
        "version": "0.3",
        "cameras": [{"id": "cam1", "enabled": True, "source": "missing.mp4",
                     "source_kind": "file",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": False},
    }
    return build_runtime(venue, [venue["cameras"][0]],
                         event_db=str(tmp_path / "e.db"), quiesce_s=0.1,
                         baseline_db=baseline_db)


def _make_baseline_db(tmp_path):
    """建一个含基线表且已建立基线的旧库。"""
    from scam.db import connect, establish_environment_baseline, init_schema
    path = str(tmp_path / "legacy.db")
    conn = connect(path)
    try:
        init_schema(conn)
        establish_environment_baseline(
            conn, camera="cam1", baseline_id="b1",
            established_at=time.time(), established_via="first-use",
            scene_summary="test", machine_state="ok", profile={},
            model_id="m", config_fingerprint="f")
    finally:
        conn.close()
    return path


def test_gate_skips_without_any_baseline_db(tmp_path):
    """没传基线库时无变化帧照样跳过检测（旧语义会因此逐帧检测）。"""
    runtime = _runtime(tmp_path)
    try:
        assert runtime._should_detect([], 1000.0, "cam1") is True   # 首帧
        assert runtime._should_detect([], 1000.5, "cam1") is False
        assert runtime._gated_detections >= 1
        assert not hasattr(runtime, "_baseline_needs_observation")
    finally:
        runtime.store.close()


def test_gate_skips_with_ready_baseline(tmp_path):
    """基线已建立 → 无变化帧同样跳过（门控与基线状态无关）。"""
    legacy = _make_baseline_db(tmp_path)
    runtime = _runtime(tmp_path, baseline_db=legacy)
    try:
        assert runtime._should_detect([], 1000.0, "cam1") is True   # 首帧
        assert runtime._should_detect([], 1000.5, "cam1") is False
    finally:
        runtime.store.close()


def test_baseline_db_path_still_wired_for_bootstrap(tmp_path):
    """基线库路径仍传给运行时（自动建立基线用它，检测门控不用它）。"""
    legacy = _make_baseline_db(tmp_path)
    runtime = _runtime(tmp_path, baseline_db=legacy)
    try:
        assert runtime.baseline_db_path == legacy
    finally:
        runtime.store.close()
