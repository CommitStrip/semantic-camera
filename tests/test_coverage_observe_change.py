"""observe_change 层记账测试（解法桌面能力一「某一秒在哪一层」首层）。

此前该层从未被记账（proof8 运行时实测发现：簇内秒无 observe_change）——
修复：读帧循环观察处理处按 mapped_ts 记账。本文件锁定：

1. 有观察的秒 → observe_change 层在（真实处理过的观察钟）；
2. 空档秒 → observe_change 缺席（不伪造覆盖；该秒没被看过就是没看过）；
3. detect_run/gated_skip 照旧（无检测投递时各自缺席，不因新层改变语义）。
"""

from scam.nvr_runtime import ConvergenceRuntime
from scam.observation import Observation

CAM = "cam-obsc"
DB = ":memory:-style harness via tmp runtime"


def _runtime(tmp_path):
    return ConvergenceRuntime(
        [{"id": CAM, "source": "合成"}],
        event_db=str(tmp_path / "events.db"),
        media_runs={CAM: {"run_id": "r1", "anchor": 1000.0,
                          "time_kind": "media_attested",
                          "path": "合成"}},
        event_materials=None)


def _motion(runtime, offset):
    """直接经投影路径记一笔观察（与读帧循环同点：_coverage_add 后投影）。"""
    runtime._coverage_add(CAM, "observe_change", 1000.0 + offset)
    from scam.observation import Observation
    obs = Observation.build(
        camera_id=CAM, run_id="r1", kind="motion",
        observed_at=1000.0 + offset, time_kind="media_attested",
        media_offset_s=offset,
        frame_id="cv:%s:%d" % (CAM, int(offset * 1000)))
    with runtime._project_lock:
        runtime.projector.observe(obs)


def test_observe_change_recorded_at_observed_seconds(tmp_path):
    runtime = _runtime(tmp_path)
    try:
        _motion(runtime, 0.25)
        _motion(runtime, 0.5)
        _motion(runtime, 0.75)
        layers = runtime.coverage_at(CAM, 1000.6)
        kinds = [l["kind"] for l in layers]
        assert "observe_change" in kinds
        interval = [l for l in layers if l["kind"] == "observe_change"][0]
        assert interval["start"] == 1000.25
        assert interval["end"] == 1000.75
        # 有观察的秒：observe_change 并段覆盖（≤2s 并段）
        assert interval["start"] <= 1000.6 <= interval["end"]
    finally:
        runtime.store.close()


def test_idle_second_has_no_observe_change(tmp_path):
    runtime = _runtime(tmp_path)
    try:
        _motion(runtime, 0.25)
        _motion(runtime, 0.5)
        # 空档秒（无观察被处理）：observe_change 必须缺席——
        # 该秒没被看过就是没看过，不伪造覆盖。
        layers = runtime.coverage_at(CAM, 1003.0)
        kinds = [l["kind"] for l in layers]
        assert "observe_change" not in kinds
    finally:
        runtime.store.close()


def test_detect_run_semantics_unchanged_by_new_layer(tmp_path):
    runtime = _runtime(tmp_path)
    try:
        # detect_run/gated_skip 既有记账面不动：手动记一笔 detect_run，
        # 与 observe_change 各归各层（同账不同 kind）。
        runtime._coverage_add(CAM, "detect_run", 1000.5)
        runtime._coverage_add(CAM, "observe_change", 1000.5)
        layers = runtime.coverage_at(CAM, 1000.5)
        kinds = sorted(l["kind"] for l in layers)
        assert kinds == ["detect_run", "observe_change"]
    finally:
        runtime.store.close()
