"""连接代次必须**阻止**旧帧进入下游，而不只是给帧打标记。

上一轮把 generation 写进 frame_id 只是标识变化。本文件验证真正的语义：
1. 重连换代后，旧连接的迟到帧不得被当作新连接素材；
2. 重建失败时不得回退使用旧连接缓存帧；
3. 相机/运行之间不串帧，不产生重复事件发布；
4. 正常接收的历史证据不因换代被误删。
"""

from __future__ import annotations

import pytest


# ---- 一、旧连接迟到帧被拒绝 ----

def test_stale_generation_frame_is_rejected():
    from scam.frame_generation import FrameGenerationGuard
    guard = FrameGenerationGuard()
    guard.note_generation("cam1", 0)
    assert guard.accept("cam1", 0) is True
    guard.note_generation("cam1", 1)      # 重连
    # 旧代的迟到帧：必须拒绝
    assert guard.accept("cam1", 0) is False
    # 新代正常接受
    assert guard.accept("cam1", 1) is True


def test_rejection_is_counted_not_silent():
    from scam.frame_generation import FrameGenerationGuard
    guard = FrameGenerationGuard()
    guard.note_generation("cam1", 2)
    guard.accept("cam1", 1)
    stats = guard.stats()
    assert stats["rejected_stale"] >= 1


# ---- 二、重建失败不回退旧帧 ----

def test_failed_rebuild_does_not_fall_back_to_old_frames():
    from scam.frame_generation import FrameGenerationGuard
    guard = FrameGenerationGuard()
    guard.note_generation("cam1", 0)
    guard.accept("cam1", 0)
    guard.mark_failed("cam1")          # 重连失败
    # 失败期间旧代帧不得再被接受
    assert guard.accept("cam1", 0) is False
    # 恢复后换代，新代可用
    guard.note_generation("cam1", 1)
    assert guard.accept("cam1", 1) is True


# ---- 三、相机之间不串 ----

def test_cameras_are_isolated():
    from scam.frame_generation import FrameGenerationGuard
    guard = FrameGenerationGuard()
    guard.note_generation("camA", 3)
    guard.note_generation("camB", 0)
    assert guard.accept("camA", 3) is True
    assert guard.accept("camB", 0) is True
    # camA 的代次不能用于 camB
    assert guard.accept("camB", 3) is False


# ---- 四、历史证据不因换代被删 ----

def test_generation_advance_does_not_invalidate_history():
    """换代只影响**新帧接收**，不影响已落库事件的证据引用。"""
    from scam.frame_generation import FrameGenerationGuard
    guard = FrameGenerationGuard()
    guard.note_generation("cam1", 0)
    guard.remember_evidence("cam1", "ev-1")
    guard.note_generation("cam1", 1)
    assert guard.evidence_retained("cam1", "ev-1") is True


# ---- 五、事件发布去重 ----

def test_same_frame_not_published_twice():
    from scam.frame_generation import FrameGenerationGuard
    guard = FrameGenerationGuard()
    guard.note_generation("cam1", 1)
    assert guard.accept("cam1", 1) is True
    # 同一 (代次, 帧号) 重复投递必须只接受一次
    assert guard.accept("cam1", 1, frame_seq=7) is True
    assert guard.accept("cam1", 1, frame_seq=7) is False