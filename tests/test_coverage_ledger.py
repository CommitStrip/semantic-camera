"""CoverageLedger 单元测试（解法⑤-D「某一秒在哪一层」的覆盖账）。

层语义（镜像 scam/nvr_runtime.CoverageLedger 文档串）：
- observe_change：该时刻有 change/motion 观察（VUS 真的看到了变化）；
- detect_run：该时刻检测获得了运行机会；
- gated_skip：该时刻被门控跳过（相邻 ≤2s 并段）。
环形上限 MAX_INTERVALS=512，超限丢最旧段并计数（dropped）。
"""

import pytest

from scam.nvr_runtime import CoverageLedger


def test_points_within_merge_window_become_one_interval():
    ledger = CoverageLedger()
    ledger.add("cam-1", "observe_change", 100.0)
    ledger.add("cam-1", "observe_change", 101.5)   # ≤2s → 并段
    ledger.add("cam-1", "observe_change", 103.0)   # ≤2s → 仍一段
    assert ledger.intervals("cam-1", "observe_change") == [[100.0, 103.0]]


def test_gap_over_merge_window_starts_new_interval():
    ledger = CoverageLedger()
    ledger.add("cam-1", "observe_change", 100.0)
    ledger.add("cam-1", "observe_change", 110.0)   # >2s → 新段
    assert ledger.intervals("cam-1", "observe_change") == [
        [100.0, 100.0], [110.0, 110.0]]


def test_kinds_and_cameras_are_separated():
    ledger = CoverageLedger()
    ledger.add("cam-1", "observe_change", 100.0)
    ledger.add("cam-1", "detect_run", 100.5)
    ledger.add("cam-2", "gated_skip", 100.0)
    # 同一相机不同层各归各层：100.0 命中 observe_change，100.5 命中
    # detect_run；不同相机的层互不串。
    assert ledger.coverage_at("cam-1", 100.0) == [
        {"kind": "observe_change", "start": 100.0, "end": 100.0}]
    assert ledger.coverage_at("cam-1", 100.5) == [
        {"kind": "detect_run", "start": 100.5, "end": 100.5}]
    assert ledger.coverage_at("cam-2", 100.0) == [
        {"kind": "gated_skip", "start": 100.0, "end": 100.0}]


def test_coverage_at_inside_and_outside_intervals():
    ledger = CoverageLedger()
    ledger.add("cam-1", "observe_change", 10.0)
    ledger.add("cam-1", "observe_change", 11.0)   # ≤2s 并段 → [10, 11]
    assert ledger.coverage_at("cam-1", 10.8) != []      # 10.8 秒在段内
    assert ledger.coverage_at("cam-1", 10.8)[0]["kind"] == "observe_change"
    assert ledger.coverage_at("cam-1", 20.0) == []      # 段外如实为空


def test_none_and_invalid_timestamps_are_ignored():
    ledger = CoverageLedger()
    ledger.add("cam-1", "observe_change", None)
    ledger.add("cam-1", "observe_change", "not-a-number")
    assert ledger.intervals("cam-1", "observe_change") == []


def test_ring_cap_drops_oldest_and_counts():
    ledger = CoverageLedger()
    # 每段间隔 10s（不并段），512 段上限 → 第 513 段起丢最旧。
    base = 1000.0
    for index in range(513):
        ledger.add("cam-1", "detect_run", base + index * 10.0)
    seq = ledger.intervals("cam-1", "detect_run")
    assert len(seq) == CoverageLedger.MAX_INTERVALS
    assert ledger.dropped() == 1
    # 最旧段已被挤出：最早留存的是第 2 段起点。
    assert seq[0][0] == pytest.approx(base + 10.0)


def test_camera_key_isolation():
    ledger = CoverageLedger()
    ledger.add("cam-1", "detect_run", 100.0)
    ledger.add("cam-2", "detect_run", 200.0)
    assert ledger.intervals("cam-1", "detect_run") == [[100.0, 100.0]]
    assert ledger.intervals("cam-2", "detect_run") == [[200.0, 200.0]]
