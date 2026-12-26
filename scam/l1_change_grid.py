"""l1_change_grid.py —— L1 防致盲块级变化感知引擎（纯 CPU，OpenCV SIMD + NumPy）。

吸收 GPT-6.3 Astra 分块 RGB-SSIM 的优点，并从设计上消除它的 4 个致盲坑：
1. 双相位错位分块（主网格 32×32 + 偏移 16px 错位网格）→ 消灭 1px 网格对齐盲区；
2. 双参考系（相邻帧 + 慢更新 EMA 背景 + 可选事件开场锚点）→ 抓瞬变、慢变化、消失无残影；
3. 原分辨率 uint8 最大通道残差（绝不漏掉 8×8 红点/等亮异色目标）
   + 抗噪 4×4 INTER_AREA 降采样 RGB 块 SSIM（抑制传感器白噪，保住低对比 96→132 灰块）；
4. 全屏均匀光照跳变抑制（并同步重置背景）+ 孤立周期抖动降权（不压制真实入侵）。

本模块零 I/O、零模型依赖、零业务耦合，仅供 L1 选材与运行时调用。
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

#: 8-bit SSIM 稳定常数（C1 = (0.01 * 255)^2，C2 = (0.03 * 255)^2）
_SSIM_C1 = 6.5025
_SSIM_C2 = 58.5225

#: SSIM 抗噪降采样因子（4×4 INTER_AREA 把独立白噪方差压低 16 倍，同时完整保留块均值与低对比度差异）
_SSIM_DS = 4

#: 九宫格中文方位标签（行优先）
_GRID_LABELS = (
    ("左上", "中上", "右上"),
    ("左中", "中央", "右中"),
    ("左下", "中下", "右下"),
)


@dataclass
class ChangeGridConfig:
    """块级变化感知器参数。"""

    cell_size: int = 32
    ssim_threshold: float = 0.045
    pixel_diff_threshold: float = 20.0
    min_changed_pixels: int = 16
    noise_floor_mult: float = 2.6
    max_noise_floor_px: float = 18.0
    noise_floor_alpha: float = 0.15
    bg_alpha: float = 0.05
    global_luma_ratio: float = 0.65
    global_luma_uniformity_max: float = 0.35
    global_luma_min_delta: float = 8.0
    global_luma_residual_max: float = 0.10
    jitter_min_hits: int = 6
    jitter_decay: float = 0.85
    jitter_hit_boost: float = 0.20
    jitter_suppress_score: float = 0.65
    jitter_max_component_cells: int = 2
    roi_pad_px: int = 16
    enable_staggered: bool = True

    def __post_init__(self) -> None:
        cell = max(8, int(self.cell_size))
        if cell % 2 != 0:
            cell += 1
        self.cell_size = cell
        self.ssim_threshold = max(0.0, float(self.ssim_threshold))
        self.pixel_diff_threshold = max(1.0, float(self.pixel_diff_threshold))
        self.min_changed_pixels = max(1, int(self.min_changed_pixels))
        self.noise_floor_mult = max(0.0, float(self.noise_floor_mult))
        self.max_noise_floor_px = max(0.0, float(self.max_noise_floor_px))
        self.roi_pad_px = max(0, int(self.roi_pad_px))


@dataclass(frozen=True)
class ChangeRegion:
    """聚合成矩形的变化区域（坐标为原始帧像素，100% 证据同源）。"""

    box_px: tuple[int, int, int, int]
    box_norm: tuple[float, float, float, float]
    area_ratio: float
    cell_count: int
    peak_ssim_diff: float
    peak_pixel_diff: float
    change_kind: str = "changed"
    novel_vs_anchor: bool = False

    def as_dict(self) -> dict:
        return {
            "box_px": list(self.box_px),
            "box_norm": list(self.box_norm),
            "area_ratio": round(float(self.area_ratio), 6),
            "cell_count": int(self.cell_count),
            "peak_ssim_diff": round(float(self.peak_ssim_diff), 5),
            "peak_pixel_diff": round(float(self.peak_pixel_diff), 2),
            "change_kind": self.change_kind,
            "novel_vs_anchor": bool(self.novel_vs_anchor),
        }


@dataclass(frozen=True)
class ChangeMap:
    """单帧块级变化分析结果。"""

    frame_shape: tuple[int, int]
    has_change: bool
    is_global_illumination: bool
    jitter_suppressed_cells: int
    active_cell_count: int
    total_cells: int
    active_ratio: float
    max_ssim_diff: float
    max_pixel_diff: float
    noise_floor_px: float
    effective_pixel_threshold: float
    regions: tuple[ChangeRegion, ...] = ()
    novel_regions: tuple[ChangeRegion, ...] = ()
    bg_active_cells: int = 0

    def as_dict(self) -> dict:
        return {
            "frame_shape": list(self.frame_shape),
            "has_change": bool(self.has_change),
            "is_global_illumination": bool(self.is_global_illumination),
            "jitter_suppressed_cells": int(self.jitter_suppressed_cells),
            "active_cell_count": int(self.active_cell_count),
            "total_cells": int(self.total_cells),
            "active_ratio": round(float(self.active_ratio), 6),
            "max_ssim_diff": round(float(self.max_ssim_diff), 5),
            "max_pixel_diff": round(float(self.max_pixel_diff), 2),
            "noise_floor_px": round(float(self.noise_floor_px), 3),
            "effective_pixel_threshold": round(float(self.effective_pixel_threshold), 3),
            "bg_active_cells": int(self.bg_active_cells),
            "regions": [r.as_dict() for r in self.regions],
            "novel_regions": [r.as_dict() for r in self.novel_regions],
        }


def _to_bgr_u8(frame: np.ndarray) -> np.ndarray:
    """将输入图像规整为 (H, W, 3) uint8（不就地修改调用方数组）。"""
    arr = np.asarray(frame)
    if arr.ndim == 2:
        arr = np.repeat(arr[:, :, None], 3, axis=2)
    elif arr.ndim == 3 and arr.shape[2] == 1:
        arr = np.repeat(arr, 3, axis=2)
    elif arr.ndim != 3 or arr.shape[2] < 3:
        raise ValueError(f"不支持的帧维度: {arr.shape}")
    if arr.shape[2] > 3:
        arr = arr[:, :, :3]
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    return arr


def _make_ssim_small(frame_u8: np.ndarray) -> np.ndarray:
    """构造 SSIM 专用抗噪降采样图（float32，H/4 × W/4 × 3）。"""
    h, w = frame_u8.shape[:2]
    ds = _SSIM_DS
    if h < ds * 4 or w < ds * 4:
        return frame_u8.astype(np.float32)
    sw = max(1, w // ds)
    sh = max(1, h // ds)
    return cv2.resize(frame_u8, (sw, sh), interpolation=cv2.INTER_AREA).astype(np.float32)


def _pad_hw(arr: np.ndarray, cell: int) -> np.ndarray:
    h, w = arr.shape[:2]
    pad_h = (cell - (h % cell)) % cell
    pad_w = (cell - (w % cell)) % cell
    if pad_h == 0 and pad_w == 0:
        return arr
    if arr.ndim == 2:
        return np.pad(arr, ((0, pad_h), (0, pad_w)), mode="edge")
    return np.pad(arr, ((0, pad_h), (0, pad_w), (0, 0)), mode="edge")


def _max_channel_diff_u8(ref_u8: np.ndarray, curr_u8: np.ndarray) -> np.ndarray:
    """OpenCV SIMD 计算原分辨率逐像素三通道最大绝对差（uint8，~0.6ms）。"""
    diff = cv2.absdiff(ref_u8, curr_u8)
    b, g, r = cv2.split(diff)
    return cv2.max(cv2.max(b, g), r)


def _block_pixel_stats(
    max_ch: np.ndarray,
    cell: int,
    pixel_thresh: float,
    offset_y: int = 0,
    offset_x: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """统计每个 cell×cell 块内的超阈像素数与最大残差。"""
    sub = max_ch[offset_y:, offset_x:]
    padded = _pad_hw(sub, cell)
    gh = padded.shape[0] // cell
    gw = padded.shape[1] // cell
    blocks = padded.reshape(gh, cell, gw, cell)
    thresh_u8 = int(max(1, min(255, round(pixel_thresh))))
    changed_px = (blocks >= thresh_u8).sum(axis=(1, 3))
    peak_px = blocks.max(axis=(1, 3)).astype(np.float32)
    return changed_px, peak_px


def _block_ssim_from_small(
    ref_sm: np.ndarray,
    curr_sm: np.ndarray,
    cell_sm: int,
    offset_y_sm: int = 0,
    offset_x_sm: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """在抗噪降采样图上向量化计算分块 RGB (1 - SSIM) 与亮度差。"""
    r_sub = _pad_hw(ref_sm[offset_y_sm:, offset_x_sm:, :], cell_sm)
    c_sub = _pad_hw(curr_sm[offset_y_sm:, offset_x_sm:, :], cell_sm)
    gh = c_sub.shape[0] // cell_sm
    gw = c_sub.shape[1] // cell_sm

    x = r_sub.reshape(gh, cell_sm, gw, cell_sm, 3)
    y = c_sub.reshape(gh, cell_sm, gw, cell_sm, 3)

    mu_x = x.mean(axis=(1, 3))
    mu_y = y.mean(axis=(1, 3))
    var_x = np.maximum(0.0, (x * x).mean(axis=(1, 3)) - mu_x * mu_x)
    var_y = np.maximum(0.0, (y * y).mean(axis=(1, 3)) - mu_y * mu_y)
    cov_xy = (x * y).mean(axis=(1, 3)) - mu_x * mu_y

    num = (2.0 * mu_x * mu_y + _SSIM_C1) * (2.0 * cov_xy + _SSIM_C2)
    den = (mu_x * mu_x + mu_y * mu_y + _SSIM_C1) * (var_x + var_y + _SSIM_C2)
    d_ssim = np.clip(1.0 - (num / den).mean(axis=2), 0.0, 2.0)
    luma_delta = (mu_y - mu_x).mean(axis=2)
    return d_ssim, luma_delta


def _dual_phase_compare(
    ref_u8: np.ndarray,
    curr_u8: np.ndarray,
    ref_sm: np.ndarray,
    curr_sm: np.ndarray,
    config: ChangeGridConfig,
    pixel_thresh: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, int, int]:
    """执行 Phase A (0,0) 与可选 Phase B (cell//2, cell//2) 并精准投影回主网格。"""
    h, w = curr_u8.shape[:2]
    cell = config.cell_size
    ds = _SSIM_DS if (h >= _SSIM_DS * 4 and w >= _SSIM_DS * 4) else 1
    cell_sm = max(2, cell // ds)

    max_ch = _max_channel_diff_u8(ref_u8, curr_u8)
    chg_a, peak_a = _block_pixel_stats(max_ch, cell, pixel_thresh, 0, 0)
    d_ssim_a, luma_a = _block_ssim_from_small(ref_sm, curr_sm, cell_sm, 0, 0)

    gh, gw = chg_a.shape
    # 对齐网格尺寸（极端非整除尺寸可能差 1 格）
    if d_ssim_a.shape != (gh, gw):
        d_ssim_aligned = np.zeros((gh, gw), dtype=np.float32)
        luma_aligned = np.zeros((gh, gw), dtype=np.float32)
        mh = min(gh, d_ssim_a.shape[0])
        mw = min(gw, d_ssim_a.shape[1])
        d_ssim_aligned[:mh, :mw] = d_ssim_a[:mh, :mw]
        luma_aligned[:mh, :mw] = luma_a[:mh, :mw]
        d_ssim_a, luma_a = d_ssim_aligned, luma_aligned

    active = (d_ssim_a > config.ssim_threshold) | (chg_a >= config.min_changed_pixels)
    d_ssim = d_ssim_a.copy()
    peak_px = peak_a.copy()

    half = cell // 2
    half_sm = max(1, cell_sm // 2)
    if (not config.enable_staggered) or h <= half or w <= half:
        return active, d_ssim, peak_px, luma_a, max_ch, gh, gw

    chg_b, peak_b = _block_pixel_stats(max_ch, cell, pixel_thresh, half, half)
    d_ssim_b, _luma_b = _block_ssim_from_small(ref_sm, curr_sm, cell_sm, half_sm, half_sm)
    b_gh, b_gw = chg_b.shape
    if d_ssim_b.shape != (b_gh, b_gw):
        d_ssim_b_aligned = np.zeros((b_gh, b_gw), dtype=np.float32)
        mh = min(b_gh, d_ssim_b.shape[0])
        mw = min(b_gw, d_ssim_b.shape[1])
        d_ssim_b_aligned[:mh, :mw] = d_ssim_b[:mh, :mw]
        d_ssim_b = d_ssim_b_aligned

    active_b = (d_ssim_b > config.ssim_threshold) | (chg_b >= config.min_changed_pixels)
    hit_ys, hit_xs = np.nonzero(active_b)
    if hit_ys.size == 0:
        return active, d_ssim, peak_px, luma_a, max_ch, gh, gw

    # 按实际落有变化像素的主格投影，避免把小闪烁扩散到相邻空白格
    local_min = max(4, config.min_changed_pixels // 2)
    for by, bx in zip(hit_ys.tolist(), hit_xs.tolist()):
        y0 = half + by * cell
        x0 = half + bx * cell
        y1 = min(h, y0 + cell)
        x1 = min(w, x0 + cell)
        cy0 = y0 // cell
        cy1 = min(gh - 1, (y1 - 1) // cell)
        cx0 = x0 // cell
        cx1 = min(gw - 1, (x1 - 1) // cell)
        bs = float(d_ssim_b[by, bx])
        bp = float(peak_b[by, bx])
        overlaps = [
            (cy, cx)
            for cy in range(cy0, cy1 + 1)
            for cx in range(cx0, cx1 + 1)
        ]
        marked = False
        for cy, cx in overlaps:
            if int(chg_a[cy, cx]) >= local_min:
                active[cy, cx] = True
                if bs > d_ssim[cy, cx]:
                    d_ssim[cy, cx] = bs
                if bp > peak_px[cy, cx]:
                    peak_px[cy, cx] = bp
                marked = True
        if not marked:
            for cy, cx in overlaps:
                active[cy, cx] = True
                if bs > d_ssim[cy, cx]:
                    d_ssim[cy, cx] = bs
                if bp > peak_px[cy, cx]:
                    peak_px[cy, cx] = bp

    return active, d_ssim, peak_px, luma_a, max_ch, gh, gw


def _is_global_illumination_jump(
    ref_sm: np.ndarray,
    curr_sm: np.ndarray,
    active: np.ndarray,
    luma_delta: np.ndarray,
    config: ChangeGridConfig,
    cell_sm: int,
) -> bool:
    total = int(active.size)
    if total == 0:
        return False
    if int(active.sum()) / total < config.global_luma_ratio:
        return False
    deltas = luma_delta[active]
    mean_d = float(deltas.mean())
    if abs(mean_d) < config.global_luma_min_delta:
        return False
    std_d = float(deltas.std())
    if std_d / (abs(mean_d) + 1e-3) > config.global_luma_uniformity_max:
        return False
    shifted_sm = np.clip(ref_sm + mean_d, 0.0, 255.0)
    res_ssim, _ = _block_ssim_from_small(shifted_sm, curr_sm, cell_sm, 0, 0)
    res_ratio = float((res_ssim > config.ssim_threshold).sum()) / float(max(1, res_ssim.size))
    return res_ratio < config.global_luma_residual_max


def _merge_overlapping_boxes(
    boxes: list[tuple[int, int, int, int]],
    stats: list[dict],
) -> list[tuple[tuple[int, int, int, int], dict]]:
    """合并相互重叠的外接框，保留合并后的峰值统计与种类。"""
    items = list(zip(boxes, stats))
    merged = True
    while merged:
        merged = False
        out: list[tuple[tuple[int, int, int, int], dict]] = []
        used = [False] * len(items)
        for i in range(len(items)):
            if used[i]:
                continue
            b1, s1 = items[i]
            used[i] = True
            x1, y1, x2, y2 = b1
            cur = dict(s1)
            for j in range(i + 1, len(items)):
                if used[j]:
                    continue
                bx1, by1, bx2, by2 = items[j][0]
                if bx1 < x2 and bx2 > x1 and by1 < y2 and by2 > y1:
                    used[j] = True
                    x1 = min(x1, bx1)
                    y1 = min(y1, by1)
                    x2 = max(x2, bx2)
                    y2 = max(y2, by2)
                    sj = items[j][1]
                    cur["cell_count"] += sj["cell_count"]
                    cur["peak_ssim_diff"] = max(cur["peak_ssim_diff"], sj["peak_ssim_diff"])
                    cur["peak_pixel_diff"] = max(cur["peak_pixel_diff"], sj["peak_pixel_diff"])
                    if cur["change_kind"] != sj["change_kind"]:
                        cur["change_kind"] = "changed"
                    cur["novel_vs_anchor"] = cur["novel_vs_anchor"] or sj["novel_vs_anchor"]
                    merged = True
            out.append(((x1, y1, x2, y2), cur))
        items = out
    return items


def _cluster_regions(
    active: np.ndarray,
    d_ssim: np.ndarray,
    peak_px: np.ndarray,
    frame_h: int,
    frame_w: int,
    config: ChangeGridConfig,
    *,
    kind_mask_appeared: np.ndarray | None = None,
    kind_mask_disappeared: np.ndarray | None = None,
    novel_mask: np.ndarray | None = None,
) -> tuple[ChangeRegion, ...]:
    if not np.any(active):
        return ()
    cell = config.cell_size
    pad = config.roi_pad_px
    num_labels, labels, _cv_stats, _centroids = cv2.connectedComponentsWithStats(
        active.astype(np.uint8), connectivity=8,
    )
    raw_boxes: list[tuple[int, int, int, int]] = []
    raw_stats: list[dict] = []
    for lbl in range(1, num_labels):
        comp = labels == lbl
        ys, xs = np.nonzero(comp)
        if ys.size == 0:
            continue
        x1 = max(0, int(xs.min()) * cell - pad)
        y1 = max(0, int(ys.min()) * cell - pad)
        x2 = min(frame_w, (int(xs.max()) + 1) * cell + pad)
        y2 = min(frame_h, (int(ys.max()) + 1) * cell + pad)
        has_app = bool(kind_mask_appeared is not None and np.any(kind_mask_appeared[comp]))
        has_dis = bool(kind_mask_disappeared is not None and np.any(kind_mask_disappeared[comp]))
        if has_app and not has_dis:
            change_kind = "appeared"
        elif has_dis and not has_app:
            change_kind = "disappeared"
        else:
            change_kind = "changed"
        is_novel = bool(novel_mask is not None and np.any(novel_mask[comp]))
        raw_boxes.append((x1, y1, x2, y2))
        raw_stats.append({
            "cell_count": int(ys.size),
            "peak_ssim_diff": float(d_ssim[comp].max()),
            "peak_pixel_diff": float(peak_px[comp].max()),
            "change_kind": change_kind,
            "novel_vs_anchor": is_novel,
        })

    merged = _merge_overlapping_boxes(raw_boxes, raw_stats)
    frame_area = float(max(1, frame_h * frame_w))
    regions: list[ChangeRegion] = []
    for (x1, y1, x2, y2), info in merged:
        area = float(max(0, x2 - x1) * max(0, y2 - y1)) / frame_area
        regions.append(
            ChangeRegion(
                box_px=(x1, y1, x2, y2),
                box_norm=(
                    round(x1 / frame_w, 4),
                    round(y1 / frame_h, 4),
                    round(x2 / frame_w, 4),
                    round(y2 / frame_h, 4),
                ),
                area_ratio=area,
                cell_count=info["cell_count"],
                peak_ssim_diff=info["peak_ssim_diff"],
                peak_pixel_diff=info["peak_pixel_diff"],
                change_kind=info["change_kind"],
                novel_vs_anchor=info["novel_vs_anchor"],
            )
        )
    regions.sort(
        key=lambda r: (r.peak_ssim_diff * 100.0 + r.peak_pixel_diff, r.area_ratio),
        reverse=True,
    )
    return tuple(regions)


def _effective_pixel_thresh(config: ChangeGridConfig, noise_floor_px: float) -> float:
    return max(
        config.pixel_diff_threshold,
        float(noise_floor_px) * config.noise_floor_mult,
    )


def compare_frames(
    ref_bgr: np.ndarray,
    curr_bgr: np.ndarray,
    *,
    config: ChangeGridConfig | None = None,
    noise_floor_px: float = 0.0,
) -> ChangeMap:
    """无状态双相位分块比较，直接返回两帧间的 ChangeMap。"""
    cfg = config or ChangeGridConfig()
    ref_u8 = _to_bgr_u8(ref_bgr)
    curr_u8 = _to_bgr_u8(curr_bgr)
    if ref_u8.shape != curr_u8.shape:
        raise ValueError(f"帧尺寸不一致: {ref_u8.shape} vs {curr_u8.shape}")
    h, w = curr_u8.shape[:2]
    ds = _SSIM_DS if (h >= _SSIM_DS * 4 and w >= _SSIM_DS * 4) else 1
    cell_sm = max(2, cfg.cell_size // ds)
    eff_px = _effective_pixel_thresh(cfg, noise_floor_px)
    ref_sm = _make_ssim_small(ref_u8)
    curr_sm = _make_ssim_small(curr_u8)

    active, d_ssim, peak_px, luma_delta, _max_ch, _gh, _gw = _dual_phase_compare(
        ref_u8, curr_u8, ref_sm, curr_sm, cfg, eff_px,
    )
    total = int(active.size)
    if _is_global_illumination_jump(ref_sm, curr_sm, active, luma_delta, cfg, cell_sm):
        return ChangeMap(
            frame_shape=(h, w),
            has_change=False,
            is_global_illumination=True,
            jitter_suppressed_cells=0,
            active_cell_count=0,
            total_cells=total,
            active_ratio=0.0,
            max_ssim_diff=0.0,
            max_pixel_diff=0.0,
            noise_floor_px=float(noise_floor_px),
            effective_pixel_threshold=eff_px,
            regions=(),
            novel_regions=(),
            bg_active_cells=0,
        )

    regions = _cluster_regions(active, d_ssim, peak_px, h, w, cfg)
    active_count = int(active.sum())
    return ChangeMap(
        frame_shape=(h, w),
        has_change=bool(active_count > 0),
        is_global_illumination=False,
        jitter_suppressed_cells=0,
        active_cell_count=active_count,
        total_cells=total,
        active_ratio=(active_count / total if total else 0.0),
        max_ssim_diff=float(d_ssim.max()) if d_ssim.size else 0.0,
        max_pixel_diff=float(peak_px.max()) if peak_px.size else 0.0,
        noise_floor_px=float(noise_floor_px),
        effective_pixel_threshold=eff_px,
        regions=regions,
        novel_regions=(),
        bg_active_cells=active_count,
    )


class ChangeGridDetector:
    """有状态双参考系块级变化感知器（相邻帧 + 慢更新背景 + 事件开场锚点）。"""

    def __init__(self, config: ChangeGridConfig | None = None) -> None:
        self.config = config or ChangeGridConfig()
        self._prev_u8: np.ndarray | None = None
        self._prev_sm: np.ndarray | None = None
        self._bg_f: np.ndarray | None = None
        self._bg_u8: np.ndarray | None = None
        self._bg_sm: np.ndarray | None = None
        self._anchor_u8: np.ndarray | None = None
        self._anchor_sm: np.ndarray | None = None
        self._prev_bg_active: np.ndarray | None = None
        self._jitter_hits: np.ndarray | None = None
        self._jitter_score: np.ndarray | None = None
        self._grid_shape: tuple[int, int] | None = None
        self._frame_shape: tuple[int, int] | None = None
        self.noise_floor_px: float = 0.0

    def reset(self) -> None:
        self._prev_u8 = None
        self._prev_sm = None
        self._bg_f = None
        self._bg_u8 = None
        self._bg_sm = None
        self._anchor_u8 = None
        self._anchor_sm = None
        self._prev_bg_active = None
        self._jitter_hits = None
        self._jitter_score = None
        self._grid_shape = None
        self._frame_shape = None
        self.noise_floor_px = 0.0

    def set_event_anchor(self, frame_bgr: np.ndarray) -> None:
        """记录事件开场锚点帧，用于后续检测同窗口内新区域的第二件事。"""
        anc = _to_bgr_u8(frame_bgr).copy()
        self._anchor_u8 = anc
        self._anchor_sm = _make_ssim_small(anc)

    def clear_event_anchor(self) -> None:
        self._anchor_u8 = None
        self._anchor_sm = None

    def _init_state(self, curr_u8: np.ndarray, curr_sm: np.ndarray) -> None:
        h, w = curr_u8.shape[:2]
        cell = self.config.cell_size
        gh = (h + cell - 1) // cell
        gw = (w + cell - 1) // cell
        self._frame_shape = (h, w)
        self._grid_shape = (gh, gw)
        self._prev_u8 = curr_u8.copy()
        self._prev_sm = curr_sm.copy()
        self._bg_f = curr_u8.astype(np.float32)
        self._bg_u8 = curr_u8.copy()
        self._bg_sm = curr_sm.copy()
        self._prev_bg_active = np.zeros((gh, gw), dtype=bool)
        self._jitter_hits = np.zeros((gh, gw), dtype=np.int32)
        self._jitter_score = np.zeros((gh, gw), dtype=np.float32)
        self.noise_floor_px = 0.0

    def _update_jitter_and_suppress(self, active: np.ndarray) -> tuple[np.ndarray, int]:
        """对孤立、长期原地反复闪烁的小格降权；包含任何新格的连通域绝不压制。"""
        cfg = self.config
        hits = self._jitter_hits
        score = self._jitter_score
        if hits is None or score is None:
            return active, 0
        score *= cfg.jitter_decay
        if not np.any(active):
            return active, 0

        num_labels, labels, _stats, _centroids = cv2.connectedComponentsWithStats(
            active.astype(np.uint8), connectivity=8,
        )
        out = active.copy()
        suppressed = 0
        for lbl in range(1, num_labels):
            comp = labels == lbl
            count = int(comp.sum())
            if count <= cfg.jitter_max_component_cells:
                hits[comp] += 1
                score[comp] = np.minimum(1.0, score[comp] + cfg.jitter_hit_boost)
                if bool(np.all((hits[comp] >= cfg.jitter_min_hits)
                               & (score[comp] >= cfg.jitter_suppress_score))):
                    out[comp] = False
                    suppressed += count
        return out, suppressed

    def _update_background(self, curr_u8: np.ndarray, curr_sm: np.ndarray,
                           bg_active: np.ndarray) -> None:
        bg_f = self._bg_f
        bg_sm = self._bg_sm
        if bg_f is None or bg_sm is None:
            return
        alpha = self.config.bg_alpha
        cell = self.config.cell_size
        h, w = curr_u8.shape[:2]
        if not np.any(bg_active):
            cv2.accumulateWeighted(curr_u8, bg_f, alpha)
            cv2.accumulateWeighted(curr_sm, bg_sm, alpha)
            self._bg_u8 = bg_f.astype(np.uint8)
            return
        # 仅在背景未变化格更新 EMA，避免静止前景物体立刻融进背景
        mask_small = (~bg_active).astype(np.uint8) * 255
        mask_full = cv2.resize(
            mask_small, (w, h), interpolation=cv2.INTER_NEAREST,
        )
        cv2.accumulateWeighted(curr_u8, bg_f, alpha, mask=mask_full)
        sh, sw = curr_sm.shape[:2]
        mask_sm = cv2.resize(
            mask_small, (sw, sh), interpolation=cv2.INTER_NEAREST,
        )
        cv2.accumulateWeighted(curr_sm, bg_sm, alpha, mask=mask_sm)
        self._bg_u8 = bg_f.astype(np.uint8)

    def update(self, frame_bgr: np.ndarray) -> ChangeMap:
        """输入新帧，返回双参考系防致盲 ChangeMap。"""
        cfg = self.config
        curr_u8 = _to_bgr_u8(frame_bgr)
        curr_sm = _make_ssim_small(curr_u8)
        h, w = curr_u8.shape[:2]
        if (self._prev_u8 is None or self._bg_u8 is None
                or self._prev_sm is None or self._bg_sm is None
                or self._frame_shape != (h, w)):
            self._init_state(curr_u8, curr_sm)
            gh, gw = self._grid_shape
            return ChangeMap(
                frame_shape=(h, w),
                has_change=False,
                is_global_illumination=False,
                jitter_suppressed_cells=0,
                active_cell_count=0,
                total_cells=gh * gw,
                active_ratio=0.0,
                max_ssim_diff=0.0,
                max_pixel_diff=0.0,
                noise_floor_px=self.noise_floor_px,
                effective_pixel_threshold=_effective_pixel_thresh(cfg, self.noise_floor_px),
                regions=(),
                novel_regions=(),
                bg_active_cells=0,
            )

        ds = _SSIM_DS if (h >= _SSIM_DS * 4 and w >= _SSIM_DS * 4) else 1
        cell_sm = max(2, cfg.cell_size // ds)
        eff_px = _effective_pixel_thresh(cfg, self.noise_floor_px)

        adj_active, adj_ssim, adj_peak, adj_luma, adj_max_ch, gh, gw = _dual_phase_compare(
            self._prev_u8, curr_u8, self._prev_sm, curr_sm, cfg, eff_px,
        )
        total = gh * gw

        if _is_global_illumination_jump(
            self._prev_sm, curr_sm, adj_active, adj_luma, cfg, cell_sm,
        ):
            self._bg_f = curr_u8.astype(np.float32)
            self._bg_u8 = curr_u8.copy()
            self._bg_sm = curr_sm.copy()
            self._prev_u8 = curr_u8.copy()
            self._prev_sm = curr_sm.copy()
            self._prev_bg_active = np.zeros((gh, gw), dtype=bool)
            return ChangeMap(
                frame_shape=(h, w),
                has_change=False,
                is_global_illumination=True,
                jitter_suppressed_cells=0,
                active_cell_count=0,
                total_cells=total,
                active_ratio=0.0,
                max_ssim_diff=0.0,
                max_pixel_diff=0.0,
                noise_floor_px=self.noise_floor_px,
                effective_pixel_threshold=eff_px,
                regions=(),
                novel_regions=(),
                bg_active_cells=0,
            )

        bg_active, bg_ssim, bg_peak, _bg_luma, _bg_max_ch, _bgh, _bgw = _dual_phase_compare(
            self._bg_u8, curr_u8, self._bg_sm, curr_sm, cfg, eff_px,
        )
        prev_bg_active = self._prev_bg_active
        if prev_bg_active is None or prev_bg_active.shape != bg_active.shape:
            prev_bg_active = np.zeros_like(bg_active, dtype=bool)

        newly_appeared = bg_active & (~prev_bg_active)
        raw_trigger = adj_active | newly_appeared | (prev_bg_active & (~bg_active))

        kind_appeared = raw_trigger & bg_active & (~prev_bg_active)
        kind_disappeared = raw_trigger & (~bg_active) & (adj_active | prev_bg_active)

        d_ssim = np.maximum(adj_ssim, bg_ssim)
        peak_px = np.maximum(adj_peak, bg_peak)

        bg_active_cells = int(bg_active.sum())
        filtered_active, suppressed_cells = self._update_jitter_and_suppress(raw_trigger)

        novel_mask: np.ndarray | None = None
        if (self._anchor_u8 is not None and self._anchor_sm is not None
                and self._anchor_u8.shape == curr_u8.shape
                and np.any(filtered_active)):
            anc_active, _as, _ap, _al, _am, _agh, _agw = _dual_phase_compare(
                self._anchor_u8, curr_u8, self._anchor_sm, curr_sm, cfg, eff_px,
            )
            novel_mask = filtered_active & anc_active

        regions = _cluster_regions(
            filtered_active,
            d_ssim,
            peak_px,
            h,
            w,
            cfg,
            kind_mask_appeared=kind_appeared,
            kind_mask_disappeared=kind_disappeared,
            novel_mask=novel_mask,
        )
        novel_regions = tuple(r for r in regions if r.novel_vs_anchor)

        has_change = bool(np.any(filtered_active))
        if not has_change and suppressed_cells == 0:
            # 抽样估算噪声底，避免全图排序拖慢单帧耗时
            p95 = float(np.percentile(adj_max_ch[::4, ::4], 95))
            p95 = min(cfg.max_noise_floor_px, max(0.0, p95))
            if self.noise_floor_px == 0.0:
                self.noise_floor_px = p95
            else:
                a = cfg.noise_floor_alpha
                self.noise_floor_px = (1.0 - a) * self.noise_floor_px + a * p95

        self._update_background(curr_u8, curr_sm, bg_active)
        self._prev_bg_active = bg_active.copy()
        self._prev_u8 = curr_u8.copy()
        self._prev_sm = curr_sm.copy()

        active_count = int(filtered_active.sum())
        return ChangeMap(
            frame_shape=(h, w),
            has_change=has_change,
            is_global_illumination=False,
            jitter_suppressed_cells=suppressed_cells,
            active_cell_count=active_count,
            total_cells=total,
            active_ratio=(active_count / total if total else 0.0),
            max_ssim_diff=float(d_ssim[filtered_active].max()) if active_count else 0.0,
            max_pixel_diff=float(peak_px[filtered_active].max()) if active_count else 0.0,
            noise_floor_px=self.noise_floor_px,
            effective_pixel_threshold=eff_px,
            regions=regions,
            novel_regions=novel_regions,
            bg_active_cells=bg_active_cells,
        )


def _position_label(box_norm: tuple[float, float, float, float]) -> str:
    x1, y1, x2, y2 = box_norm
    cx = min(0.999, max(0.0, (x1 + x2) * 0.5))
    cy = min(0.999, max(0.0, (y1 + y2) * 0.5))
    col = min(2, int(cx * 3.0))
    row = min(2, int(cy * 3.0))
    return _GRID_LABELS[row][col]


def crop_change_region(
    frame_bgr: np.ndarray,
    region: ChangeRegion,
    *,
    max_side: int = 512,
) -> tuple[np.ndarray, dict]:
    """直接从原分辨率源帧裁剪真实变化区域（绝不拼白底假图，绝不放大）。"""
    arr = np.asarray(frame_bgr)
    h, w = arr.shape[:2]
    x1, y1, x2, y2 = region.box_px
    x1 = max(0, min(w - 1, int(x1)))
    y1 = max(0, min(h - 1, int(y1)))
    x2 = max(x1 + 1, min(w, int(x2)))
    y2 = max(y1 + 1, min(h, int(y2)))

    crop = arr[y1:y2, x1:x2].copy()
    ch, cw = crop.shape[:2]
    if max_side and max_side > 0 and max(ch, cw) > max_side:
        scale = float(max_side) / float(max(ch, cw))
        new_w = max(1, int(round(cw * scale)))
        new_h = max(1, int(round(ch * scale)))
        crop = cv2.resize(crop, (new_w, new_h), interpolation=cv2.INTER_AREA)

    norm = (round(x1 / w, 4), round(y1 / h, 4), round(x2 / w, 4), round(y2 / h, 4))
    meta = {
        "region_px": [x1, y1, x2, y2],
        "region_norm": list(norm),
        "crop_size": [int(crop.shape[1]), int(crop.shape[0])],
        "original_frame_size": [int(w), int(h)],
        "change_kind": region.change_kind,
        "novel_vs_anchor": bool(region.novel_vs_anchor),
        "position_label": _position_label(norm),
    }
    return crop, meta


def fast_color_delta(
    prev_small_bgr: np.ndarray,
    curr_small_bgr: np.ndarray,
    *,
    thresh: int = 25,
    min_area_ratio: float = 0.003,
) -> tuple[bool, float]:
    """极轻色彩通道兜底（用于降采样小图，捕获等亮异色物体，耗时 < 0.5ms）。"""
    prev = np.asarray(prev_small_bgr)
    curr = np.asarray(curr_small_bgr)
    if prev.shape != curr.shape or prev.ndim != 3 or prev.shape[2] < 3:
        return False, 0.0
    diff = cv2.absdiff(prev[:, :, :3], curr[:, :, :3])
    max_ch = np.maximum(np.maximum(diff[:, :, 0], diff[:, :, 1]), diff[:, :, 2])
    ratio = float(np.count_nonzero(max_ch > int(thresh))) / float(max_ch.size)
    return (ratio >= float(min_area_ratio)), ratio
