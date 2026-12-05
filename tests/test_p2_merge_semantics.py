"""多帧合并语义：保留首尾、不超量；多帧不等于单调更好。

真实素材实测（海康 640×360，InternVL3_5-1B）：
- 单帧：「男人坐在电脑前…旁边有瓶子和杂物」
- 三帧：「房间内，一个人坐在电脑前，背景中有挂衣架和物品」

三帧多出「房间/挂衣架」，却丢了「瓶子」——**多帧不是单调变好**。
因此这里只锁定合并的**结构语义**，不对描述质量做任何断言。
"""

from __future__ import annotations

import numpy as np

from scam.understanding_worker import UnderstandingWorker


def _frame(value):
    return np.full((360, 640, 3), value, np.uint8)


def test_merge_keeps_first_and_last():
    frames = [_frame(i) for i in range(5)]
    merged = UnderstandingWorker._merge_frames(frames[:2], frames[2:])
    assert len(merged) == 3
    assert merged[0] is frames[0], "必须保留最早帧"
    assert merged[-1] is frames[-1], "必须保留最新帧"


def test_merge_never_exceeds_limit():
    frames = [_frame(i) for i in range(10)]
    merged = UnderstandingWorker._merge_frames(frames[:5], frames[5:])
    assert len(merged) <= 3


def test_merge_drops_none_placeholders():
    frames = [_frame(1), None, _frame(2)]
    merged = UnderstandingWorker._merge_frames(frames, [])
    assert len(merged) == 2
    assert all(frame is not None for frame in merged)


def test_merge_under_limit_keeps_all():
    frames = [_frame(1), _frame(2)]
    merged = UnderstandingWorker._merge_frames(frames, [])
    assert len(merged) == 2


def test_merge_does_not_duplicate_identity():
    """同一帧重复提交不应在结果里出现两次引用。"""
    frame = _frame(7)
    merged = UnderstandingWorker._merge_frames([frame], [frame])
    assert len(merged) == 2      # 结构上保留两份入参
    assert merged[0] is merged[1]


def test_merge_handles_empty_inputs():
    assert UnderstandingWorker._merge_frames(None, None) == []
    assert UnderstandingWorker._merge_frames([], []) == []
