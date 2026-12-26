"""虚拟机实测缺陷回归测试：
1. color_delta 框结构与 fast_size=(H, W) 对齐，_detect 支持两种框格式不抛 TypeError；
2. WorkbenchState 基线读写隔离到 baseline_db 并确保建表，未开理解时自动建基线直接跳过；
3. 关闭画面理解时 provider_unavailable 不再被标成首页「分析失败」或「分析未完成」。
"""

from __future__ import annotations

import types

import numpy as np
import pytest

from scam import ui_api
from scam.convergence_factory import _auto_establish_baselines
from scam.event_store import EventStore
from scam.server_state import WorkbenchState
from scam.vus_adapter import VusContractError, VusObservationAdapter, verify_vus_contract
from scam.win11_convergence import ConvergenceRuntime


def _require_vus():
    try:
        verify_vus_contract()
    except VusContractError as exc:
        pytest.skip("VUS 不可用: %s" % (exc,))


class _SeqSource:
    def __init__(self, frames, fps=10.0):
        self._frames = list(frames)
        self._fps = float(fps)
        self._i = 0
        self.generation = 1
        self.exhausted = False

    def read(self):
        if self._i >= len(self._frames):
            self.exhausted = True
            return False, None, 0.0
        f = self._frames[self._i]
        t = self._i / self._fps
        self._i += 1
        return True, f, t

    def close(self):
        pass


def test_color_delta_box_schema_and_detect_handles_both_formats(tmp_path):
    _require_vus()
    from vus.smart_pipeline import SmartPipeline

    bg = np.full((480, 640, 3), 76, dtype=np.uint8)
    red = bg.copy()
    red[180:300, 260:380] = (0, 0, 255)
    now = [1_700_000_000.0]

    def _clock():
        now[0] += 0.1
        return now[0]

    adapter = VusObservationAdapter(
        camera_id="cam_iso",
        run_id="run_iso",
        pipeline=SmartPipeline(),
        source=_SeqSource([bg.copy(), bg.copy(), red]),
        clock=_clock,
    )
    color_obs = []
    for _ in range(3):
        ok, _frame, obs, _ts = adapter.read_frame()
        assert ok is True
        for item in obs:
            if item.payload.get("source") == "color_delta":
                color_obs.append(item)
    assert color_obs, "等亮红块应触发 color_delta"
    hit = color_obs[0]
    fast_size = hit.payload.get("fast_size")
    assert fast_size and len(fast_size) == 2
    assert fast_size[0] < fast_size[1], "640x480 的 fast_size 必须是 (H, W)"
    box = hit.payload["boxes"][0]
    assert isinstance(box.get("bbox"), list) and len(box["bbox"]) == 4
    assert all(k in box for k in ("x", "y", "w", "h"))

    # _detect 兼容 {"bbox": [...]} 与 {"x","y","w","h"} 两种格式，不抛 TypeError
    rt = ConvergenceRuntime(
        [{"id": "cam_iso", "source": "stub://iso"}],
        event_db=str(tmp_path / "events.db"),
        clock=lambda: now[0],
    )
    try:
        captured_regions = []

        class _FakeDetection:
            def step(self, frame, ts_ms, run_id, capture_seq=None, **kwargs):
                captured_regions.append(kwargs.get("change_regions"))
                return [], []

        obs_bbox = types.SimpleNamespace(payload={
            "fast_size": [120, 160],
            "boxes": [{"bbox": [16, 12, 32, 24]}],
        })
        obs_xywh = types.SimpleNamespace(payload={
            "fast_size": [120, 160],
            "boxes": [{"x": 16, "y": 12, "w": 32, "h": 24}],
        })
        obs_color = hit

        rt._detect("cam_iso", adapter, _FakeDetection(), red, now[0], [obs_bbox])
        rt._detect("cam_iso", adapter, _FakeDetection(), red, now[0], [obs_xywh])
        rt._detect("cam_iso", adapter, _FakeDetection(), red, now[0], [obs_color])
        assert rt._errors == [], f"_detect 不应报错: {rt._errors}"
        assert len(captured_regions) == 3
        assert captured_regions[0] == [(0.1, 0.1, 0.2, 0.2)]
        assert captured_regions[1] == [(0.1, 0.1, 0.2, 0.2)]
        assert captured_regions[2] and len(captured_regions[2]) == 1
        rx, ry, rw, rh = captured_regions[2][0]
        assert 0.0 <= rx < 1.0 and 0.0 <= ry < 1.0 and 0.0 < rw <= 1.0 and 0.0 < rh <= 1.0
    finally:
        rt.stop()


def test_baseline_uses_baseline_db_and_skips_when_understanding_off(tmp_path):
    events_db = tmp_path / "events-v3.db"
    baseline_db = tmp_path / "scam.db"
    # 初始化一个完全没有 environment_baselines 表的事件库
    EventStore(str(events_db)).close()

    state = WorkbenchState(str(events_db))
    state.convergence_db = str(events_db)
    state.baseline_db = str(baseline_db)

    class _FakeMonitor:
        latest_frame_bgr = np.full((60, 80, 3), 100, dtype=np.uint8)

    state.monitors["cam1"] = _FakeMonitor()
    state.environment_provider = types.SimpleNamespace(
        name="local", model="fake", analyze=lambda *a, **k: ("unavailable", None))

    # 不应抛 sqlite3.OperationalError: no such table
    st, payload = state.establish_environment_baseline("cam1")
    assert st in ("unavailable", "invalid", "ok", "frame_unavailable")
    assert payload is None or isinstance(payload, dict)

    # 未开理解时 _auto_establish_baselines 不启动线程、不调用 establish
    called = []

    class _FakeServer:
        monitors = {"cam1": _FakeMonitor()}

        def establish_environment_baseline(self, camera_id):
            called.append(camera_id)
            return "ok", {}

    fake_rt = types.SimpleNamespace(
        understanding_provider=None, baseline_db_path=str(baseline_db))
    _auto_establish_baselines(_FakeServer(), fake_rt, [{"id": "cam1"}])
    assert called == []


def test_understanding_off_hides_provider_unavailable_from_attention(tmp_path):
    events_db = tmp_path / "events-v3.db"
    store = EventStore(str(events_db))
    now = 1_700_000_000.0
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, state, "
        "t_start, t_last, t_end, end_reason, opened_by_observation, created_at, updated_at) "
        "VALUES (?, ?, ?, 'closed', ?, ?, ?, 'quiesce_timeout', ?, ?, ?)",
        ("ev_unavail", "cam1", "run1", now, now + 5, now + 5, "obs1", now, now),
    )
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, state, "
        "t_start, t_last, t_end, end_reason, opened_by_observation, created_at, updated_at) "
        "VALUES (?, ?, ?, 'closed', ?, ?, ?, 'quiesce_timeout', ?, ?, ?)",
        ("ev_real_fail", "cam1", "run1", now + 10, now + 15, now + 15, "obs2", now, now),
    )
    store.conn.commit()
    store.record_understanding_attempt(
        "att_1", "ev_unavail", "provider_unavailable", detail="未配置理解模型")
    store.record_understanding_attempt(
        "att_2", "ev_real_fail", "failed", detail="推理异常")
    store.close()

    # 理解关闭态：provider_unavailable 不应出现在「需要关注」或「分析未完成」
    off_state = types.SimpleNamespace(
        convergence_db=str(events_db),
        db_path=str(events_db),
        config_path=None,
        runtime=types.SimpleNamespace(
            understanding=types.SimpleNamespace(provider=None)),
    )
    attn_off = ui_api.attention_events(off_state, limit=10)
    assert [e["event_id"] for e in attn_off] == ["ev_real_fail"]
    unfinished_off = ui_api.event_page(off_state, status="unfinished")
    assert [e["event_id"] for e in unfinished_off["events"]] == ["ev_real_fail"]
    attn_page_off = ui_api.event_page(off_state, status="attention")
    assert [e["event_id"] for e in attn_page_off["events"]] == ["ev_real_fail"]

    # 理解开启态：provider_unavailable 仍应被正常标记为关注失败
    on_state = types.SimpleNamespace(
        convergence_db=str(events_db),
        db_path=str(events_db),
        config_path=None,
        runtime=types.SimpleNamespace(
            understanding=types.SimpleNamespace(provider=object())),
    )
    attn_on = ui_api.attention_events(on_state, limit=10)
    assert {e["event_id"] for e in attn_on} == {"ev_unavail", "ev_real_fail"}
