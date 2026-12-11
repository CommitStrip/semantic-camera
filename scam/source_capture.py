"""源帧捕获分发（运行时包内实现；从 scripts 模块原样搬迁）。

搬迁范围：`encode_png_bgr`、`_clean_binding`、`_binding_key`、
`build_source_frame_bindings`、`dispatch_source_frame_capture` 及它们依赖的
常量（`SLOT_BY_POSITION` / `_BRANCH_LOCAL` / `_BINDING_KEYS`）。

**语义与 scripts 版本逐字一致**（同一规则、同一序位映射、同一异常吞并口径）。
`scripts/win11_source_frame_capture.py` 现从这里反向导入，验收驱动/受控模型/
CLI 仍留在 scripts，行为不变。

设计约束：不依赖仓库 `scripts/`、不读配置、不写磁盘、不起线程、不访问网络。
"""

from __future__ import annotations

import json
from collections import OrderedDict

__all__ = [
    "encode_png_bgr",
    "build_source_frame_bindings",
    "dispatch_source_frame_capture",
    "SLOT_BY_POSITION",
]

# 冻结 §1 slot/branch 值域（与 l2_runtime._SLOT_NAMES / provenance 同源）
SLOT_BY_POSITION = {0: "previous", 1: "current", 2: "next"}
_BRANCH_LOCAL = "local"
_BINDING_KEYS = ("window_id", "branch", "crop_id", "slot", "material_id")


def encode_png_bgr(frame_bgr):
    """BGR ndarray → PNG 字节（无缩放无标注原样 imencode）。

    cv2 缺失/编码失败 → None（调用方如实记 encode_failed，不用估算冒充）。
    """
    try:
        import cv2
    except Exception:
        return None
    try:
        ok, buf = cv2.imencode(".png", frame_bgr)
    except Exception:
        return None
    if not ok:
        return None
    return buf.tobytes()


def _clean_binding(raw):
    """裁图身份绑定 → 冻结键白名单形状（多余键丢弃，缺必需键 → None）。"""
    if not isinstance(raw, dict):
        return None
    out = {}
    for key in _BINDING_KEYS:
        value = raw.get(key)
        if value is None:
            continue
        if key in ("branch", "crop_id", "slot"):
            value = str(value)
        out[key] = value
    for required in ("branch", "crop_id", "slot"):
        if required not in out:
            return None
    return out


def _binding_key(binding):
    return json.dumps(binding, sort_keys=True, ensure_ascii=True, default=str)


def build_source_frame_bindings(pkg, output, window_key):
    """真实 L2 输出 → 逐帧捕获记录（帧在手引用 + 冻结裁图绑定集）。

    输入：材料包 pkg（.prev/.cur/.nxt = 原始全帧在手对象，各带 frame_id；
    缺失显式 None）、L2Output（.l3_branches 局部分支带 frame_sequence）、
    window_key=(camera, run, config, window_id)。

    规则（与 ``_submit_crop_evidence`` 同口径，不猜测）：
    - 只处理**局部分支**（branch_kind 非 panorama/None）；
    - 序位→帧持有者固定映射 0=pkg.prev / 1=pkg.cur / 2=pkg.nxt；
      序位 present=False 或持有者缺失 → 该序位不捕获（缺帧如实缺失，
      绝不用他帧补位）；
    - 序位 frame_id 与持有者 frame_id 不一致 → 跳过（不按位置猜帧）；
    - 绑定= {window_id, branch:"local", crop_id, slot, material_id}
      （冻结 §1 绑定键；crop_id 取分支真实值）。

    返回 list[dict]：每项 {frame_bgr, frame_id, crops}（frame_bgr 为在手
    全帧引用——捕获器内部深拷贝，不在此复制以省内存）。
    """
    holders = {
        0: getattr(pkg, "prev", None),
        1: getattr(pkg, "cur", None),
        2: getattr(pkg, "nxt", None),
    }
    material_id = getattr(pkg, "material_id", None)
    window_id = window_key[3] if isinstance(window_key, (list, tuple)) \
        and len(window_key) > 3 else None
    by_frame = OrderedDict()
    for branch in tuple(getattr(output, "l3_branches", None) or ()):
        kind = getattr(branch, "branch_kind", None)
        if kind is None or kind == "panorama":
            continue                       # 全景分支不捕获（与裁图提交同口径）
        crop_id = getattr(branch, "crop_id", None)
        for sl in tuple(getattr(branch, "frame_sequence", None) or ()):
            if not getattr(sl, "present", False):
                continue                   # 缺帧序位：显式缺失，不补位
            position = getattr(sl, "position", None)
            if position not in SLOT_BY_POSITION:
                continue                   # 未知序位：不猜测
            holder = holders.get(position)
            if holder is None:
                continue
            holder_fid = getattr(holder, "frame_id", None)
            if holder_fid is None or getattr(sl, "frame_id", None) != holder_fid:
                continue                   # 帧身份不一致：不按位置猜
            frame = getattr(holder, "frame_bgr", None)
            if frame is None:
                continue
            binding = {"window_id": window_id, "branch": _BRANCH_LOCAL,
                       "crop_id": (str(crop_id) if crop_id is not None
                                   else ""),
                       "slot": SLOT_BY_POSITION[position],
                       "material_id": material_id}
            fid = int(holder_fid)
            record = by_frame.get(fid)
            if record is None:
                record = {"frame_bgr": frame, "frame_id": fid, "crops": []}
                by_frame[fid] = record
            record["crops"].append(binding)
    return [record for record in by_frame.values() if record["crops"]]


def dispatch_source_frame_capture(capture, pkg, output, window_key):
    """钩子主干：从真实 L2 输出推导绑定并逐帧调用 ``capture.capture``。

    返回派发帧数；任何异常吞并不抛（绝不阻塞快系统/L1/L2/L3 路径）。
    """
    if capture is None:
        return 0
    dispatched = 0
    try:
        records = build_source_frame_bindings(pkg, output, window_key)
    except Exception:
        return 0
    camera_id = str(getattr(pkg, "camera_id", ""))
    run_id = str(getattr(pkg, "run_id", ""))
    config_version = getattr(pkg, "config_version", None)
    window_id = (window_key[3]
                 if isinstance(window_key, (list, tuple))
                 and len(window_key) > 3 else None)
    for record in records:
        identity = {
            "camera_id": camera_id,
            "run_id": run_id,
            "config_version": config_version,
            "material_key": str(getattr(pkg, "material_id", "")),
            "window_id": window_id,
            "crops": record["crops"],
        }
        try:
            capture.capture(record["frame_bgr"], record["frame_id"], identity)
            dispatched += 1
        except Exception:
            continue                        # 捕获器合同本不抛；双保险
    return dispatched
