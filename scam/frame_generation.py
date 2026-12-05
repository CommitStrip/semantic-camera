"""frame_generation.py —— 连接代次的**准入判定**（不只是给帧打标记）。

问题：上一轮把 connection generation 写进 frame_id，那只是**标识**变化。
真正要防的是"旧连接的迟到帧被当成新连接的素材"——比如重连后，
旧管道里缓存的帧还在队列里漂，被消费时看起来和正常帧没区别。

本模块是一个小的**准入闸**：
- 每个相机维护当前代次；旧代次的帧一律拒绝并计数；
- 重连失败期间不接受任何帧（**不回退使用旧连接缓存帧**）；
- 相机之间完全隔离，代次不串用；
- 同一 (代次, 帧号) 只接受一次，避免重复投递导致重复事件；
- 换代**不影响**已落库证据的保留判定（历史不被误删）。

刻意保持无依赖：只有字典与锁，便于在并发读帧线程里安全调用。
"""

from __future__ import annotations

import threading


class FrameGenerationGuard:
    """每相机的连接代次准入闸。线程安全。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._generation = {}       # camera_id -> int（当前代次）
        self._failed = {}           # camera_id -> bool（重连失败中）
        self._seen = {}             # camera_id -> set[(gen, seq)]
        self._evidence = {}         # camera_id -> set[evidence_ref]
        self._rejected_stale = 0
        self._rejected_dup = 0
        self._rejected_failed = 0

    def note_generation(self, camera_id, generation):
        """登记新的连接代次（重连成功 / 首次建立）。

        换代时清空该相机的去重集合，但**不动**已登记的证据引用。
        """
        key = str(camera_id)
        with self._lock:
            self._generation[key] = int(generation)
            self._failed[key] = False
            self._seen[key] = set()

    def mark_failed(self, camera_id):
        """重连失败：进入失败态，期间不接受帧（不回退旧缓存）。"""
        key = str(camera_id)
        with self._lock:
            self._failed[key] = True

    def current_generation(self, camera_id):
        with self._lock:
            return self._generation.get(str(camera_id))

    def accept(self, camera_id, generation, *, frame_seq=None):
        """判定这一帧是否允许进入下游。返回 True/False。

        拒绝的三种情形分别计数，便于诊断"到底是被旧帧刷屏，还是重复投递"。
        """
        key = str(camera_id)
        gen = int(generation)
        with self._lock:
            current = self._generation.get(key)
            if self._failed.get(key):
                self._rejected_failed += 1
                return False
            if current is None or gen != current:
                # 旧代次（迟到帧）或未知代次：一律拒绝
                self._rejected_stale += 1
                return False
            if frame_seq is not None:
                marker = (gen, int(frame_seq))
                bucket = self._seen.setdefault(key, set())
                if marker in bucket:
                    self._rejected_dup += 1
                    return False
                bucket.add(marker)
            return True

    def remember_evidence(self, camera_id, evidence_ref):
        """登记已落库证据：换代不会让它失效。"""
        key = str(camera_id)
        with self._lock:
            self._evidence.setdefault(key, set()).add(str(evidence_ref))

    def evidence_retained(self, camera_id, evidence_ref):
        with self._lock:
            bucket = self._evidence.get(str(camera_id))
            return bool(bucket and str(evidence_ref) in bucket)

    def stats(self):
        with self._lock:
            return {"rejected_stale": self._rejected_stale,
                    "rejected_duplicate": self._rejected_dup,
                    "rejected_failed_state": self._rejected_failed,
                    "cameras": sorted(self._generation)}