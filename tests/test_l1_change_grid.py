"""L1 防致盲块级变化感知引擎的红线测试套件（Phase 1）。"""

from __future__ import annotations

import time

import numpy as np

from scam.l1_change_grid import (
    ChangeGridConfig,
    ChangeGridDetector,
    compare_frames,
    crop_change_region,
    fast_color_delta,
)


def _box_covers(region_box, target_box):
    rx1, ry1, rx2, ry2 = region_box
    tx1, ty1, tx2, ty2 = target_box
    return rx1 <= tx1 and ry1 <= ty1 and rx2 >= tx2 and ry2 >= ty2


def test_grid_aligned_vs_1px_shifted_low_contrast_box():
    """Astra 致命坑 1：64×64 低对比灰块(96->132, D=0.04864)精确对齐 32×32 网格与偏移 1px 均不得失明。"""
    bg = np.full((480, 640, 3), 96, dtype=np.uint8)

    aligned = bg.copy()
    aligned[32:96, 32:96] = 132
    m_aligned = compare_frames(bg, aligned)
    assert m_aligned.has_change is True
    assert any(_box_covers(r.box_px, (32, 32, 96, 96)) for r in m_aligned.regions)

    shifted = bg.copy()
    shifted[33:97, 33:97] = 132
    m_shifted = compare_frames(bg, shifted)
    assert m_shifted.has_change is True
    assert any(_box_covers(r.box_px, (33, 33, 97, 97)) for r in m_shifted.regions)


def test_nine_red_dots_on_black_and_white_stripes():
    """Astra 致命坑 2：高对比黑白条纹背景上的 9 个 8×8 红点必须全部检出，不得归零。"""
    stripes = np.zeros((480, 640, 3), dtype=np.uint8)
    stripes[:, ::4] = 255
    stripes[:, 1::4] = 255

    dots = stripes.copy()
    centers = []
    for row in range(3):
        for col in range(3):
            y = 64 + row * 140
            x = 80 + col * 200
            dots[y:y + 8, x:x + 8] = (0, 0, 255)
            centers.append((x, y, x + 8, y + 8))

    cmap = compare_frames(stripes, dots)
    assert cmap.has_change is True
    assert len(cmap.regions) == 9, f"预期检出 9 个红点区域，实际 {len(cmap.regions)}: {cmap.regions}"
    for box in centers:
        assert any(_box_covers(r.box_px, box) for r in cmap.regions)


def test_isoluminant_color_object_detected():
    """VUS 灰度短板：等亮异色红块(灰度≈100)必须被块级引擎与极轻色彩兜底同时抓到。"""
    bg = np.full((480, 640, 3), 100, dtype=np.uint8)
    iso = bg.copy()
    iso[100:220, 100:220] = (0, 43, 250)  # 0.114*0 + 0.587*43 + 0.299*250 ≈ 100

    det = ChangeGridDetector()
    det.update(bg)
    cmap = det.update(iso)
    assert cmap.has_change is True
    assert any(_box_covers(r.box_px, (100, 100, 220, 220)) for r in cmap.regions)

    small_bg = bg[::4, ::4]
    small_iso = iso[::4, ::4]
    hit, ratio = fast_color_delta(small_bg, small_iso)
    assert hit is True
    assert ratio > 0.04


def test_appearance_and_disappearance_no_ghosting():
    """Astra 致命坑 3：淡黄方块出现后消失，必须报 appeared 与 disappeared 且背景残留归零（零残影）。"""
    empty = np.full((480, 640, 3), 240, dtype=np.uint8)
    with_box = empty.copy()
    with_box[128:192, 192:256] = (195, 240, 240)  # 低对比淡黄块

    det = ChangeGridDetector()
    det.update(empty)
    det.update(empty)

    m_appear = det.update(with_box)
    assert m_appear.has_change is True
    assert m_appear.bg_active_cells > 0
    assert any(r.change_kind == "appeared" for r in m_appear.regions)

    m_disappear = det.update(empty)
    assert m_disappear.has_change is True
    assert m_disappear.bg_active_cells == 0, "物体消失后背景活跃格必须归零（严禁残影）"
    assert any(r.change_kind == "disappeared" for r in m_disappear.regions)


def test_single_frame_transient_not_dropped():
    """3 帧序列 [静, 瞬变, 静]：出现帧与恢复帧都必须留证，防双边沿用抹掉。"""
    bg = np.full((480, 640, 3), 96, dtype=np.uint8)
    flash = bg.copy()
    flash[160:224, 240:304] = 240

    det = ChangeGridDetector()
    m0 = det.update(bg)
    assert m0.has_change is False
    m1 = det.update(flash)
    assert m1.has_change is True
    m2 = det.update(bg)
    assert m2.has_change is True
    assert m2.bg_active_cells == 0


def test_static_and_realistic_sensor_noise_zero_false_positives():
    """σ=3 传感器底噪下 20 帧静止 0 误报，随后真实 48×48 目标进入仍可检出。"""
    rng = np.random.default_rng(42)
    base = np.full((480, 640, 3), 120, dtype=np.float32)

    det = ChangeGridDetector()
    for idx in range(20):
        noisy = np.clip(base + rng.normal(0.0, 3.0, base.shape), 0, 255).astype(np.uint8)
        cmap = det.update(noisy)
        assert cmap.has_change is False, f"第 {idx} 帧噪声误报: {cmap.regions}"

    obj = np.clip(base + rng.normal(0.0, 3.0, base.shape), 0, 255).astype(np.uint8)
    obj[200:248, 300:348] = 210
    m_obj = det.update(obj)
    assert m_obj.has_change is True
    assert any(_box_covers(r.box_px, (300, 200, 348, 248)) for r in m_obj.regions)


def test_global_light_switch_suppressed_while_local_object_passes():
    """带纹理场景整体 +40 亮度跳变判为光照变化并重置背景；随后局部新物体正常检出。"""
    rng = np.random.default_rng(7)
    room = np.full((480, 640, 3), 90, dtype=np.float32)
    # 构造固定室内纹理块
    room[50:420, 40:260] += 18.0
    room[100:350, 340:590] -= 15.0
    room += rng.integers(-6, 7, room.shape).astype(np.float32)
    room_u8 = np.clip(room, 0, 255).astype(np.uint8)
    lit_u8 = np.clip(room + 40.0, 0, 255).astype(np.uint8)

    det = ChangeGridDetector()
    det.update(room_u8)
    m_light = det.update(lit_u8)
    assert m_light.is_global_illumination is True
    assert m_light.has_change is False

    with_person = lit_u8.copy()
    with_person[180:260, 260:340] = (20, 25, 220)
    m_person = det.update(with_person)
    assert m_person.is_global_illumination is False
    assert m_person.has_change is True
    assert any(_box_covers(r.box_px, (260, 180, 340, 260)) for r in m_person.regions)


def test_periodic_isolated_jitter_suppressed_but_intrusion_passes():
    """左上角 16×16 持续原地闪烁被降权抑制，期间右侧真实入侵仍立即放行。"""
    bg = np.full((480, 640, 3), 100, dtype=np.uint8)
    flicker = bg.copy()
    flicker[10:26, 10:26] = 200

    det = ChangeGridDetector()
    det.update(bg)
    last_map = None
    for i in range(15):
        last_map = det.update(flicker if i % 2 == 0 else bg)
    assert last_map is not None
    assert last_map.jitter_suppressed_cells > 0
    assert last_map.has_change is False

    intrusion = flicker.copy()
    intrusion[200:264, 300:364] = (10, 220, 10)
    m_intrude = det.update(intrusion)
    assert m_intrude.has_change is True
    assert any(_box_covers(r.box_px, (300, 200, 364, 264)) for r in m_intrude.regions)


def test_event_anchor_detects_second_distinct_event_in_same_window():
    """事件 A 开场后锚定，同窗口右侧发生事件 B 时 novel_regions 必须标出右侧新事件。"""
    bg = np.full((480, 640, 3), 100, dtype=np.uint8)
    event_a = bg.copy()
    event_a[160:240, 64:144] = (230, 80, 80)  # 左侧事件 A
    event_b = event_a.copy()
    event_b[160:240, 448:528] = (80, 230, 80)  # 右侧事件 B

    det = ChangeGridDetector()
    det.update(bg)
    m_a = det.update(event_a)
    assert m_a.has_change is True
    det.set_event_anchor(event_a)

    m_b = det.update(event_b)
    assert m_b.has_change is True
    assert m_b.novel_regions, "相对事件开场锚点必须检出右侧新区域"
    assert any(_box_covers(r.box_px, (448, 160, 528, 240)) for r in m_b.novel_regions)


def test_original_resolution_crop_and_performance_budget():
    """裁图必须 100% 源自原始帧像素且带方位坐标；640×480 单帧平均耗时 < 20ms。"""
    rng = np.random.default_rng(123)
    bg = np.clip(110 + rng.normal(0.0, 2.0, (480, 640, 3)), 0, 255).astype(np.uint8)
    curr = bg.copy()
    curr[60:140, 40:120] = (10, 20, 240)

    cmap = compare_frames(bg, curr, config=ChangeGridConfig())
    assert cmap.regions
    region = cmap.regions[0]
    crop, meta = crop_change_region(curr, region, max_side=512)
    x1, y1, x2, y2 = meta["region_px"]
    assert np.array_equal(crop, curr[y1:y2, x1:x2])
    assert meta["position_label"] == "左上"
    assert meta["original_frame_size"] == [640, 480]

    det = ChangeGridDetector()
    det.update(bg)
    det.update(curr)
    det.update(bg)
    samples = []
    for i in range(20):
        t0 = time.perf_counter()
        det.update(curr if i % 4 == 0 else bg)
        samples.append((time.perf_counter() - t0) * 1000.0)
    avg_ms = sum(samples) / len(samples)
    median_ms = float(np.median(samples))
    print(f"\n[bench] ChangeGridDetector 640x480 avg = {avg_ms:.2f} ms/frame, median = {median_ms:.2f} ms/frame")
    assert median_ms < 20.0, f"CPU 中位耗时超预算: {median_ms:.2f} ms/frame (avg={avg_ms:.2f})"
