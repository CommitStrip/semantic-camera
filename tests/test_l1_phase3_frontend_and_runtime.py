"""L1 改造第三阶段测试：前台 VUS 静止守护、色彩兜底、新区域增量重触发与热开关。"""

from __future__ import annotations

import json
from pathlib import Path
import types

import numpy as np
import pytest

from scam import ui_api
from scam.config import load_venue, validate_venue
from scam.vus_adapter import VusContractError, VusObservationAdapter, verify_vus_contract
from scam.win11_convergence import ConvergenceRuntime


def _require_vus():
    try:
        verify_vus_contract()
    except VusContractError as exc:
        pytest.skip("VUS 不可用: %s" % (exc,))


class _SequenceSource:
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
        frame = self._frames[self._i]
        ts = self._i / self._fps
        self._i += 1
        return True, frame, ts

    def close(self):
        pass


def test_live_stream_suppresses_frame0_keyframe_and_stays_silent_on_static():
    _require_vus()
    from vus.smart_pipeline import SmartPipeline

    static = np.full((480, 640, 3), 120, dtype=np.uint8)
    frames = [static.copy() for _ in range(30)]
    now = [1_700_000_000.0]

    def _clock():
        now[0] += 0.1
        return now[0]

    adapter = VusObservationAdapter(
        camera_id="cam_static",
        run_id="run_static",
        pipeline=SmartPipeline(),
        source=_SequenceSource(frames, fps=10.0),
        clock=_clock,
    )
    all_obs = []
    for _ in range(30):
        ok, _frame, obs, _ts = adapter.read_frame()
        assert ok is True
        all_obs.extend(obs)
    assert all_obs == [], "实时流 30 帧纯静止画面（含首帧）不应产生任何观察"


def test_isoluminant_red_block_caught_by_color_delta_fallback():
    _require_vus()
    from vus.smart_pipeline import SmartPipeline

    # 灰底 BGR=(76,76,76) 与纯红 BGR=(0,0,255) 的 BT.601 灰度几乎完全相等 (~76.2 vs 76)
    bg = np.full((480, 640, 3), 76, dtype=np.uint8)
    red_frame = bg.copy()
    red_frame[180:300, 260:380] = (0, 0, 255)

    frames = [bg.copy(), bg.copy(), red_frame, red_frame.copy()]
    now = [1_700_000_000.0]

    def _clock():
        now[0] += 0.1
        return now[0]

    adapter = VusObservationAdapter(
        camera_id="cam_iso",
        run_id="run_iso",
        pipeline=SmartPipeline(),
        source=_SequenceSource(frames, fps=10.0),
        clock=_clock,
    )
    color_obs = []
    for _ in range(len(frames)):
        ok, _frame, obs, _ts = adapter.read_frame()
        assert ok is True
        for item in obs:
            if item.payload.get("source") == "color_delta":
                color_obs.append(item)
    assert color_obs, "等亮异色红块应由 fast_color_delta 兜底捕获"
    hit = color_obs[0]
    assert hit.kind == "motion"
    assert hit.payload.get("boxes"), "兜底观察应包含运动框"
    box = hit.payload["boxes"][0]
    assert box["w"] > 0 and box["h"] > 0


def test_incremental_novel_region_retriggers_without_sync_verdict_client(tmp_path):
    db_path = tmp_path / "events.db"
    now = [1_700_000_100.0]
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "stub://cam1"}],
        event_db=str(db_path),
        clock=lambda: now[0],
        incremental_cfg={
            "enabled": True,
            "min_interval_s": 0.0,
            "max_wait_s": 9999.0,
            "turn_motion": 0.99,
        },
    )
    try:
        # 断言同步 verdict_client 永远不会被调用
        verdict_calls = []

        def _forbid(*args, **kwargs):
            verdict_calls.append((args, kwargs))
            raise AssertionError("不得在热路径同步调用 verdict_client")

        runtime.verdict_client = types.SimpleNamespace(chat=_forbid)
        runtime._save_evidence = lambda *args, **kwargs: "ev_stub"
        submitted = []
        runtime._submit_understanding = lambda *args, **kwargs: submitted.append(
            (args, kwargs))

        # 构造事件（先在 store 里落一条打开事件）
        obs_bg = np.full((240, 320, 3), 80, dtype=np.uint8)
        frame_a = obs_bg.copy()
        frame_a[40:100, 30:90] = 220  # 左侧活动
        frame_b = frame_a.copy()
        frame_b[120:180, 200:260] = 220  # 右侧新增变化区域

        ev_id = "ev_novel_1"
        runtime.store.conn.execute(
            "INSERT INTO events (event_id, camera_id, run_id, state, "
            "t_start, t_last, opened_by_observation, created_at, updated_at) "
            "VALUES (?, ?, ?, 'open', ?, ?, ?, ?, ?)",
            (ev_id, "cam1", "run1", now[0], now[0], "obs_open_1", now[0], now[0]),
        )
        runtime.store.conn.commit()
        runtime.frames.ring("cam1").push(obs_bg, now[0] - 1.0, frame_seq=0)
        runtime.frames.ring("cam1").push(frame_a, now[0], frame_seq=1)

        runtime._after_open(
            "cam1", ev_id, frame_a, now[0], learning={}, previous_frame=obs_bg)
        assert runtime._anchor_event_ids.get("cam1") == ev_id
        assert len(submitted) == 1

        # 种子状态：上次 motion=0.10，本轮 motion=0.10（turn_motion=0.99 不会触发 turned）
        runtime._incremental_state[ev_id] = {
            "last_at": now[0], "last_motion": 0.10, "count": 1}
        same_obs = [types.SimpleNamespace(payload={"motion": 0.10})]

        now[0] += 5.0
        assert runtime._submit_incremental_understanding(
            "cam1", ev_id, frame_a, now[0], same_obs) is False
        assert verdict_calls == []
        assert len(submitted) == 1

        # 右侧出现新变化区域 -> 不调用 verdict_client，直接触发补充分析并刷新锚点
        now[0] += 5.0
        runtime.frames.ring("cam1").push(frame_b, now[0], frame_seq=2)
        assert runtime._submit_incremental_understanding(
            "cam1", ev_id, frame_b, now[0], same_obs) is True
        assert verdict_calls == []
        assert len(submitted) == 2

        # 锚点已刷新为 frame_b，再次喂 frame_b 不会重复触发
        now[0] += 5.0
        assert runtime._submit_incremental_understanding(
            "cam1", ev_id, frame_b, now[0], same_obs) is False
        assert verdict_calls == []

        # 关闭事件后清理锚点
        runtime._submit_understanding_on_close("cam1", ev_id, now[0])
        assert "cam1" not in runtime._anchor_event_ids
    finally:
        runtime.stop()


def test_ui_api_hot_toggles_persist_and_validate_venue(tmp_path):
    venue_path = tmp_path / "venue.json"
    venue = {
        "schema": "semantic-camera.venue/v1",
        "venue_id": "v_test",
        "cameras": [{"id": "cam1", "source": "stub://cam1",
                     "detector": {"engine": "none"}}],
        "l3": {"enabled": False},
    }
    venue_path.write_text(json.dumps(venue, ensure_ascii=False, indent=2),
                          encoding="utf-8")

    applied_calls = []

    class _FakeRuntime:
        def apply_runtime_settings(self, **kwargs):
            applied_calls.append(kwargs)
            return list(kwargs.keys())

    state = types.SimpleNamespace(
        config_path=str(venue_path),
        runtime=_FakeRuntime(),
        event_db=str(tmp_path / "events.db"),
    )

    body, code = ui_api.save_settings(state, {
        "understanding": {
            "compaction_enabled": True,
            "incremental_enabled": True,
            "narrative_enabled": True,
        }
    })
    assert code == 200
    assert body["ok"] is True
    assert body["restart_required"] is False
    assert body["applied_live"] is True
    assert len(applied_calls) == 1
    assert applied_calls[0]["compaction_enabled"] is True
    assert applied_calls[0]["incremental_enabled"] is True
    assert applied_calls[0]["narrative_enabled"] is True

    loaded = load_venue(str(venue_path))
    assert validate_venue(loaded) == []
    assert loaded["l3"]["compaction"]["enabled"] is True
    assert loaded["l3"]["incremental"]["enabled"] is True
    assert loaded["l3"]["incremental"]["min_interval_s"] == 10
    assert loaded["l3"]["incremental"]["max_wait_s"] == 60
    assert loaded["l3"]["narrative"] is True

    view = ui_api.settings_view(state)
    und = view["understanding"]
    assert und["compaction_enabled"] is True
    assert und["incremental_enabled"] is True
    assert und["narrative_enabled"] is True

    # 非布尔值必须返回 400
    bad, bad_code = ui_api.save_settings(state, {
        "understanding": {"compaction_enabled": "yes"}
    })
    assert bad_code == 400
    assert bad["ok"] is False


def test_settings_ui_contains_phase3_toggles_and_copy():
    root = Path(__file__).resolve().parent.parent
    copy_js = (root / "scam" / "ui" / "js" / "copy.js").read_text(encoding="utf-8")
    settings_js = (root / "scam" / "ui" / "js" / "pages" / "settings.js").read_text(
        encoding="utf-8")
    for key in ("compactionTitle", "compactionHint",
                "incrementalTitle", "incrementalHint"):
        assert key in copy_js, f"copy.js 缺少文案键: {key}"
    for testid in ("settings-compaction-toggle", "settings-incremental-toggle"):
        assert testid in settings_js, f"settings.js 缺少 testid: {testid}"
    assert "icon('crop'" not in settings_js, "settings.js 使用了不存在的 crop 图标"
