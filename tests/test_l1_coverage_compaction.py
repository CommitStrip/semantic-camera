"""L1 覆盖保证打包、原分辨率真实裁图与显式缺口账本测试（Phase 2）。"""

from __future__ import annotations

import numpy as np

from scam.config import validate_venue
from scam.convergence_factory import build_runtime
from scam.event_store import EventStore
from scam.l1_material import (
    FrameFact,
    SelectionLedger,
    build_coverage_package,
    build_request_manifest,
    render_coverage_prompt_note,
)
from scam.slow_path import L1Budget, build_l1_handoff, summarize_l2
from scam.understanding_worker import UnderstandingWorker


def _rec(frame, frame_id, t_s):
    return FrameFact(
        frame,
        frame_id=frame_id,
        observed_at=t_s,
        camera_id="c1",
        run_id="r1",
    )


def test_static_sequence_sends_single_anchor_and_skips_redundant_frames():
    base = np.full((480, 640, 3), 120, dtype=np.uint8)
    records = [_rec(base.copy(), f"f{i}", 100.0 + i) for i in range(5)]
    budget = L1Budget(max_frames=3, coverage_compaction=True)

    pkg = build_coverage_package(records, budget=budget)
    assert len(pkg["panorama_records"]) == 1
    assert pkg["crop_entries"] == []
    assert pkg["skipped_static_frames"] == 4
    assert pkg["dropped_regions"] == []
    assert pkg["degraded"] is False

    note = render_coverage_prompt_note(pkg)
    assert "4 帧" in note and "跳过" in note


def test_change_regions_produce_real_original_res_crops_with_manifest_provenance():
    """低对比对齐灰块(96->132) + 黑白条纹上 8×8 红点均产生 100% 源帧真实裁图与完整溯源清单。"""
    bg = np.full((480, 640, 3), 96, dtype=np.uint8)
    f1 = bg.copy()
    f1[32:96, 32:96] = 132  # 精确对齐 32×32 网格的低对比灰块

    f2 = f1.copy()
    f2[320:328, 480:488] = (0, 0, 255)  # 8×8 小红点

    records = [
        _rec(bg, "f0", 10.0),
        _rec(f1, "f1", 11.0),
        _rec(f2, "f2", 12.0),
    ]
    budget = L1Budget(max_frames=3, crop_max_side=512, coverage_compaction=True, max_change_crops=4)
    pkg = build_coverage_package(records, budget=budget)

    assert len(pkg["panorama_records"]) == 1
    assert pkg["regions_total"] == 2
    assert pkg["regions_covered"] == 2
    assert pkg["dropped_regions"] == []
    assert pkg["degraded"] is False

    for entry in pkg["crop_entries"]:
        parent_frame = entry["parent"].frame
        x1, y1, x2, y2 = entry["region"]
        assert np.array_equal(entry["image"], parent_frame[y1:y2, x1:x2])

    manifest = build_request_manifest(
        pkg["panorama_records"], pkg["crop_entries"], upstream_records=records,
    )
    assert manifest["n_panorama"] == 1
    assert manifest["n_crop"] == 2
    crop_metas = [img for img in manifest["images"] if img["kind"] == "crop"]
    assert {m["parent_frame_id"] for m in crop_metas} == {"f1", "f2"}
    assert all(m.get("position_label") for m in crop_metas)
    assert all(m.get("change_kind") for m in crop_metas)

    note = render_coverage_prompt_note(pkg)
    assert "图 1 为事件全景底图" in note
    assert "原分辨率变化特写" in note


def test_budget_degradation_shrinks_crops_and_records_explicit_gap_in_ledger(tmp_path):
    """黑白条纹 9 个 8×8 红点在 max_change_crops=3 下：保留 3 处并降级边长，其余 6 处写显式缺口账本。"""
    stripes = np.zeros((480, 640, 3), dtype=np.uint8)
    stripes[:, ::4] = 255
    stripes[:, 1::4] = 255
    dots = stripes.copy()
    for row in range(3):
        for col in range(3):
            y = 64 + row * 140
            x = 80 + col * 200
            dots[y:y + 8, x:x + 8] = (0, 0, 255)

    records = [_rec(stripes, "f0", 10.0), _rec(dots, "f1", 11.0)]
    budget = L1Budget(
        max_frames=3,
        crop_max_side=512,
        coverage_compaction=True,
        max_change_crops=3,
        degrade_crop_side=64,
    )
    seen = {}

    class FakeProvider:
        def understand_frames(self, prompt, frames, meta=None):
            seen["prompt"] = prompt
            seen["frames"] = list(frames)
            return {"text": "检测到条纹背景上的红点"}

    worker = UnderstandingWorker(
        str(tmp_path / "events.db"),
        provider=FakeProvider(),
        model_ref="internvl-1b",
        l1_budget=budget,
    )
    ledger = SelectionLedger()
    pkg = worker._apply_coverage_compaction(records, ledger=ledger, event_id="ev-1")
    assert pkg is not None
    assert pkg["degraded"] is True
    assert pkg["regions_total"] == 9
    assert pkg["regions_covered"] == 3
    assert len(pkg["dropped_regions"]) == 6
    for crop in pkg["crop_entries"]:
        assert max(crop["image"].shape[:2]) <= 64

    ledger_dict = ledger.as_dict()
    assert ledger_dict["complete"] is False
    assert any(g["kind"] == "change_region_budget_gap" for g in ledger_dict["gaps"])
    gap = next(g for g in ledger_dict["gaps"] if g["kind"] == "change_region_budget_gap")
    assert gap["detail"]["dropped_count"] == 6
    assert gap["detail"]["regions_total"] == 9


def test_global_light_switch_refreshes_anchor_without_false_crops():
    rng = np.random.default_rng(11)
    room = np.full((480, 640, 3), 90, dtype=np.float32)
    room[60:400, 40:260] += 18.0
    room += rng.integers(-5, 6, room.shape).astype(np.float32)
    room_u8 = np.clip(room, 0, 255).astype(np.uint8)
    lit_u8 = np.clip(room + 40.0, 0, 255).astype(np.uint8)
    with_obj = lit_u8.copy()
    with_obj[200:264, 300:364] = (20, 20, 230)

    records = [
        _rec(room_u8, "f0", 1.0),
        _rec(lit_u8, "f1", 2.0),
        _rec(with_obj, "f2", 3.0),
    ]
    budget = L1Budget(max_frames=3, coverage_compaction=True)
    pkg = build_coverage_package(records, budget=budget)

    # 光照突变刷新底图锚点（2 张全景），仅 f2 的新物体生成 1 张真实特写
    assert len(pkg["panorama_records"]) == 2
    assert len(pkg["crop_entries"]) == 1
    assert pkg["crop_entries"][0]["parent"].frame_id == "f2"


def test_config_validation_and_factory_wiring_without_evidence_gate(tmp_path):
    base_venue = {
        "version": "0.3",
        "cameras": [{"id": "c1", "name": "cam1", "enabled": True,
                     "source": "0", "source_kind": "camera",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {
            "enabled": True,
            "provider": "local",
            "channel": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "qwen2.5vl:3b",
            "compaction": {
                "enabled": True,
                "cell_size": 32,
                "ssim_threshold": 0.045,
                "pixel_diff_threshold": 20.0,
                "min_changed_pixels": 16,
                "max_change_crops": 5,
                "degrade_crop_side": 256,
                "enable_staggered": True,
            },
        },
    }
    assert validate_venue(base_venue) == []

    bad = json_copy = {
        **base_venue,
        "l3": {**base_venue["l3"], "compaction": {"enabled": True, "cell_size": 31}},
    }
    errs = validate_venue(bad)
    assert any("cell_size" in e for e in errs)

    bad_key = {
        **base_venue,
        "l3": {**base_venue["l3"], "compaction": {"enabled": True, "unknown_opt": 1}},
    }
    assert any("unknown_opt" in e for e in validate_venue(bad_key))

    runtime = build_runtime(
        base_venue,
        base_venue["cameras"],
        event_db=str(tmp_path / "events.db"),
        async_warmup=True,
    )
    try:
        budget = runtime.understanding.l1_budget
        assert budget.coverage_compaction is True
        assert budget.max_change_crops == 5
        assert budget.degrade_crop_side == 256
        assert budget.compaction_cfg["cell_size"] == 32
    finally:
        runtime.store.close()


def test_understanding_worker_direct_and_layered_compaction_end_to_end(tmp_path):
    bg = np.full((480, 640, 3), 96, dtype=np.uint8)
    with_box = bg.copy()
    with_box[160:224, 240:304] = (20, 200, 20)
    records = [
        _rec(bg, "f0", 1.0),
        _rec(bg.copy(), "f1", 2.0),  # 静止重复帧应被跳过
        _rec(with_box, "f2", 3.0),
    ]
    budget = L1Budget(
        max_frames=3,
        crop_max_side=512,
        coverage_compaction=True,
        max_change_crops=4,
    )
    calls = []

    class FakeProvider:
        def understand_frames(self, prompt, frames, meta=None):
            calls.append({"prompt": prompt, "n_images": len(frames), "meta": meta})
            return {"text": "中间出现绿色方块"}

    db_path = str(tmp_path / "e.db")
    with EventStore(db_path) as store:
        store.open_event("ev-1", "c1", "r1", 1.0, "motion")
        event = store.get_event("ev-1")

    # 1) 分层路径 (_l3_runner)
    worker = UnderstandingWorker(
        db_path,
        provider=FakeProvider(),
        model_ref="internvl-1b",
        l1_budget=budget,
    )
    handoff = build_l1_handoff(
        event_id="ev-1", camera_id="c1", run_id="r1",
        config_version="v1",
        frames=[r.frame for r in records],
        frame_records=records,
        budget=budget,
    )
    worker._l3_event_id = "ev-1"
    worker._l3_event_ledger = SelectionLedger()
    summary = summarize_l2([], status="disabled")
    text = worker._l3_runner(handoff, summary, ())
    assert "绿色方块" in text
    assert worker._last_l3_cost["compacted"] is True
    assert worker._last_l3_cost["saved_frames"] == 1
    assert worker._last_l3_cost["change_crops"] == 1
    assert worker._last_l3_cost["image_tokens_est"] == 256 * 2
    assert worker._last_request_manifest["n_panorama"] == 1
    assert worker._last_request_manifest["n_crop"] == 1
    assert "原分辨率变化特写" in calls[-1]["prompt"]

    # 2) 直接路径 (_process_one 内部逻辑：通过 9 红点 + 紧预算验证缺口直接进 prompt)
    stripes = np.zeros((480, 640, 3), dtype=np.uint8)
    stripes[:, ::4] = 255
    stripes[:, 1::4] = 255
    dots = stripes.copy()
    for row in range(3):
        for col in range(3):
            y = 64 + row * 140
            x = 80 + col * 200
            dots[y:y + 8, x:x + 8] = (0, 0, 255)
    tight_budget = L1Budget(
        max_frames=3,
        crop_max_side=512,
        coverage_compaction=True,
        max_change_crops=2,
        degrade_crop_side=64,
    )
    worker2 = UnderstandingWorker(
        db_path,
        provider=FakeProvider(),
        model_ref="internvl-1b",
        l1_budget=tight_budget,
    )
    ledger2 = SelectionLedger()
    item = {
        "event_id": "ev-1",
        "frames": [stripes, dots],
        "frame_facts": [_rec(stripes, "s0", 1.0), _rec(dots, "s1", 2.0)],
        "selection_ledger": ledger2,
        "evidence_refs": (),
        "observed_at": 2.0,
        "stage": "onset",
    }
    worker2._understand(item)
    assert worker2._last_l3_cost["compacted"] is True
    assert worker2._last_l3_cost["change_crops"] == 2
    assert worker2._last_request_manifest["n_crop"] == 2
    assert ledger2.as_dict()["complete"] is False
    assert "【覆盖缺口，必须遵守】" in calls[-1]["prompt"]
