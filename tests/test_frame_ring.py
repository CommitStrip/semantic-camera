"""环形帧缓存：有界、不造假、拿不到前帧返回 None。"""

from __future__ import annotations

import numpy as np

from scam.frame_ring import FrameRing, RingBook


def _frame(value=0):
    return np.full((4, 4, 3), value, dtype=np.uint8)


def test_capacity_is_bounded():
    ring = FrameRing(capacity=3)
    for i in range(10):
        ring.push(_frame(i), 1000.0 + i)
    assert ring.size() == 3
    assert ring.latest()[0] == 1009.0


def test_previous_returns_none_when_not_enough_frames():
    ring = FrameRing(capacity=4)
    assert ring.previous() is None          # 空
    ring.push(_frame(1), 1000.0)
    assert ring.previous() is None          # 只有一帧，绝不用当前帧冒充
    ring.push(_frame(2), 1001.0)
    prev = ring.previous()
    assert prev is not None and prev[0] == 1000.0


def test_none_frame_is_ignored():
    ring = FrameRing(capacity=4)
    assert ring.push(None, 1000.0) is False
    assert ring.size() == 0


def test_at_or_before_selects_earlier_frame():
    ring = FrameRing(capacity=4)
    for i in range(4):
        ring.push(_frame(i), 1000.0 + i)
    hit = ring.at_or_before(1001.5)
    assert hit is not None and hit[0] == 1001.0
    assert ring.at_or_before(999.0) is None


def test_book_creates_per_camera_rings():
    book = RingBook(capacity=2)
    book.ring("cam1").push(_frame(1), 1000.0)
    book.ring("cam2").push(_frame(2), 2000.0)
    book.ring("cam1").push(_frame(3), 1001.0)
    book.ring("cam1").push(_frame(4), 1002.0)
    assert book.ring("cam1").size() == 2      # 容量限制生效
    assert book.ring("cam2").size() == 1
    assert set(book.camera_ids()) == {"cam1", "cam2"}
    assert book.total_frames() == 3
