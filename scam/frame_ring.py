"""frame_ring.py —— 每相机有界前后帧缓存（设计 P2）。

只保留**轻量副本**：按固定容量缓存最近若干帧，用于事件开启时取“变化前
一帧”、事件持续/闭合时取“变化代表帧/结束帧”。

纪律：
- 容量固定，超出即丢最旧（绝不无限增长）；
- 只存帧本身与时间戳，不存任何语义；
- 拿不到前帧就返回 None，**绝不用当前帧冒充前帧**。
"""

from __future__ import annotations

import threading
from collections import deque


class FrameRing:
    """固定容量的帧环形缓存（线程安全）。"""

    def __init__(self, capacity=6):
        if capacity < 1:
            raise ValueError("容量必须 >= 1")
        self.capacity = int(capacity)
        # 第 70 轮：条目为 (observed_at, frame, frame_seq)。
        # frame_seq 是**采集时**分配的批次内递增源序号（v2 源帧身份），
        # 不是拿采样时刻事后补算的——否则时间仍在实际承担唯一性。
        self._frames = deque(maxlen=self.capacity)
        self._lock = threading.Lock()

    def push(self, frame, observed_at, frame_seq=None):
        """存入一帧；帧为 None 时忽略（不占位、不造假）。

        frame_seq 为采集侧给出的批次内序号；缺省 None 表示该帧没有 v2 身份
        （旧调用方/合成适配器），下游必须如实当作"没有序号"，不得拿时间补。
        """
        if frame is None:
            return False
        with self._lock:
            self._frames.append((float(observed_at), frame, frame_seq))
        return True

    def _entry(self, index):
        item = self._frames[index]
        if len(item) >= 3:
            return (item[0], item[1], item[2])
        return (item[0], item[1], None)

    def latest(self):
        """最新一帧 (observed_at, frame)；条目里还有采集序号时不外露。

        第 70 轮：条目内部带 frame_seq，但既有调用方按二元组解包，
        这里保持二元组契约；需要序号的调用方用 latest_entry()。
        """
        with self._lock:
            if not self._frames:
                return None
            return self._entry(len(self._frames) - 1)[:2]

    def latest_entry(self):
        """最新一帧 (observed_at, frame, frame_seq)；没有则 None。"""
        with self._lock:
            if not self._frames:
                return None
            return self._entry(len(self._frames) - 1)

    def previous(self):
        """返回当前最新帧之前的一帧；不足两帧时返回 None（不冒充）。"""
        with self._lock:
            if len(self._frames) < 2:
                return None
            return self._entry(len(self._frames) - 2)[:2]

    def before(self, observed_at):
        """返回**严格早于**给定时刻的最近一帧；没有则 None。

        事件开启时当前帧已入缓存，必须用严格小于取“变化前”那一帧，
        否则会把当前帧当成前帧（曾因此只提交 1 帧）。
        """
        entry = self.before_entry(observed_at)
        if entry is None:
            return None
        return (entry[0], entry[1])

    def before_entry(self, observed_at):
        """返回 (observed_at, frame, frame_seq)；没有则 None（第 70 轮）。

        与 before() 同口径，但把**采集时分配的** v2 序号一并给出，供生产
        源帧记录直接采用，不再按采样时刻重新编号。
        """
        with self._lock:
            for index in range(len(self._frames) - 1, -1, -1):
                timestamp = self._frames[index][0]
                if timestamp < observed_at:
                    return self._entry(index)
        return None

    def at_or_before(self, observed_at):
        """返回不晚于给定时刻的最近一帧；没有则 None。"""
        entry = self.at_or_before_entry(observed_at)
        if entry is None:
            return None
        return (entry[0], entry[1])

    def at_or_before_entry(self, observed_at):
        """返回 (observed_at, frame, frame_seq)；没有则 None。"""
        with self._lock:
            for index in range(len(self._frames) - 1, -1, -1):
                timestamp = self._frames[index][0]
                if timestamp <= observed_at:
                    return self._entry(index)
        return None

    def frames_between(self, start, end):
        with self._lock:
            return [(t, f) for t, f, _seq in
                    (self._entry(i) for i in range(len(self._frames)))
                    if start <= t <= end]

    def size(self):
        with self._lock:
            return len(self._frames)

    def clear(self):
        with self._lock:
            self._frames.clear()


class RingBook:
    """按相机维护环形缓存；容量统一、按需创建。"""

    def __init__(self, capacity=6):
        self.capacity = int(capacity)
        self._rings = {}
        self._lock = threading.Lock()

    def ring(self, camera_id):
        with self._lock:
            ring = self._rings.get(camera_id)
            if ring is None:
                ring = FrameRing(capacity=self.capacity)
                self._rings[camera_id] = ring
            return ring

    def camera_ids(self):
        with self._lock:
            return tuple(self._rings)

    def total_frames(self):
        with self._lock:
            rings = list(self._rings.values())
        return sum(ring.size() for ring in rings)
