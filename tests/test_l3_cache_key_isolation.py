"""缓存键缺口回归：端点与时间／阶段必须参与 L3 材料指纹。

背景（第 6 轮反例实测）：
- model_ref / 图片顺序 / L2 状态 / prompt 变化 → 指纹会变（有隔离）
- **同帧在不同时间或阶段 → 指纹不变**（缺口：可能错误复用旧条目）
- **跨端点（base_url）不在任何键里**（缺口：换供应商可能误命中）

本文件锁定修复后的行为：两条缺口都进入指纹；旧条目自然失效。
"""

from __future__ import annotations

import numpy as np

from scam.slow_path import L1Budget, build_l1_handoff, summarize_l2
from scam.understanding_worker import UnderstandingWorker


def _frame(seed=1):
    a = np.zeros((480, 640, 3), dtype=np.uint8)
    a[:, :, seed % 3] = (seed * 37) % 256
    return a


def _fp(*, frames=None, prompt="P", model_ref="local:/m", endpoint=None,
        stage="onset", observed_at=1000.0, l2_status="ok"):
    w = UnderstandingWorker(":memory:", provider=object(),
                            model_ref=model_ref)
    w.l1_budget = L1Budget(max_frames=3, max_crops=1, crop_max_side=512)
    w._current_prompt = lambda h=None: prompt
    if endpoint is not None:
        w.endpoint_ref = endpoint
    handoff = build_l1_handoff(
        event_id="e", camera_id="c", run_id="r", config_version="v",
        frames=frames or [_frame(1), _frame(2)],
        object_facts=("person",), observed_at=observed_at,
        stage=stage, budget=w.l1_budget)
    summary = summarize_l2((), labels=("person",), status=l2_status)
    return w._l3_material_fingerprint(
        handoff, summary, list(handoff.frames), prompt)


# ---- 一、时间与阶段进入指纹 ----

def test_stage_changes_fingerprint():
    """onset 与 close 是不同阶段的同帧材料，不能共用键。"""
    a = _fp(stage="onset")
    b = _fp(stage="close")
    assert a != b, "阶段变化必须改变指纹，否则旧条目会被错误复用"


def test_observed_at_alone_does_not_change_fingerprint():
    """原始时间戳**刻意不进指纹**。

    绝对时间每次调用都不同；放进去会让"同帧同样情形"永远无法复用——
    实测会打挂两条既有 L3 复用契约（不同时间、相同材料本应命中）。
    语义时间差异由 stage / L2 状态 / 对象事实共同承载。
    """
    a = _fp(observed_at=1000.0)
    b = _fp(observed_at=9999.0)
    assert a == b, "原始时间戳不应进入指纹（否则复用永远失效）"


# ---- 二、端点进入指纹 ----

def test_endpoint_changes_fingerprint():
    a = _fp(endpoint="https://api.deepseek.com")
    b = _fp(endpoint="https://open.bigmodel.cn/api/paas/v4")
    assert a != b, "换端点必须改变指纹，否则跨供应商会误命中"


def test_endpoint_absent_is_stable():
    """没有端点（本地模型）时保持稳定，不引入随机成分。"""
    assert _fp(endpoint=None) == _fp(endpoint=None)


# ---- 三、既有隔离不能被破坏 ----

def test_existing_isolation_still_holds():
    base = _fp()
    assert _fp(prompt="P2") != base, "prompt 变化必须改变指纹"
    assert _fp(model_ref="local:/m2") != base, "model_ref 变化必须改变指纹"
    assert _fp(l2_status="skipped_no_boxes") != base, "L2 状态变化必须改变指纹"
    assert _fp(frames=[_frame(2), _frame(1)]) != base, "图片顺序必须影响指纹"


# ---- 四、相同材料仍必须同指纹（不能过度敏感）----

def test_identical_material_is_stable():
    assert _fp() == _fp()