"""收敛链检测与区域规则接线（设计 §4.3：对象与规则不拥有事件创建权）。

- 检测结果只作为附加 Observation；没有开放事件时只落库，不建事件；
- 区域规则只写 RuleDecision，不改写事件边界；
- 规则裁决按真实跟踪轨迹与网格区域计算；
- 对象观察**按变化去重**：位置/置信度没变的帧不重复落库（见下）。

变化门控下的停留模型（用户定，2026-11-14）：检测只在首帧与画面变化时
运行，静止对象不再靠周期性复检驱动。停留时长由**跟踪状态 + 已流逝
时间**结算（`presence_tick`，不跑检测）：对象保持"在场"，直到它的
区域出现变化、检测随后不再找到它。
"""

from __future__ import annotations

import threading

from .observation import Observation
from .track import Tracker
from .verdict import ZoneRuntime, rule_fires
from .zones import Grid, bbox_center_cell, normalize_zones

#: 位置变化超过该比例（归一化坐标）才算"目标动了"，需要写新观察。
#: 实测静止目标连续多帧 bbox 完全相同，而真实移动通常远大于此。
DEDUP_POSITION_EPSILON = 0.01

#: 置信度变化超过该幅度才算"目标状态变了"。
DEDUP_CONF_EPSILON = 0.10

#: 心跳：即使完全静止，也要每隔这么久补写一条观察。
#: 没有心跳就无法判断"对象还在"还是"对象已经离开且没人再报"。
#: 变化门控下由 presence_tick 驱动（用跟踪状态补写，不重跑检测）。
DEDUP_HEARTBEAT_S = 5.0

class CameraDetection:
    """单相机的检测 + 跟踪 + 区域规则（不拥有事件创建权）。"""

    def __init__(self, camera_cfg, detector=None, *, dedup_scale=1.0):
        self.camera_id = camera_cfg["id"]
        self.detector = detector
        self.grid = Grid(**(camera_cfg.get("grid") or {}))
        self.zones = normalize_zones(camera_cfg.get("zones") or [], self.grid)
        self.tracker = Tracker()
        self.zone_runtime = ZoneRuntime()
        self._fired = set()
        #: 去重记录：track_id -> (bbox, conf, 上次写入时刻秒)
        self._last_written = {}
        self._candidate_changes = []
        self.dedup_scale = float(dedup_scale)
        # step（检测线程）与 presence_tick（相机/tick 线程）会并发进入，
        # 跟踪与区域状态必须串行结算。
        self._lock = threading.Lock()

    # ---- 在场推定 -------------------------------------------------------

    def _live_tracks(self, now_ms):
        """Confirmed objects remain present until their changed region is empty."""
        return self.tracker.get_confirmed()

    def _retire(self, track_id):
        """离场轨迹的滞留/去重/锁存状态一次性清理，防慢泄漏。"""
        self._last_written.pop(track_id, None)
        for key in [key for key in self._fired if key[0] == track_id]:
            self._fired.discard(key)

    # ---- 去重 -----------------------------------------------------------

    def _should_write(self, track, now_s):
        """该轨迹此刻是否需要落一条新观察。"""
        previous = self._last_written.get(track["id"])
        if previous is None:
            return True
        last_bbox, last_conf, last_at = previous
        bbox = list(track["bbox"])
        moved = max(abs(bbox[index] - last_bbox[index])
                    for index in range(4))
        if moved > DEDUP_POSITION_EPSILON * self.dedup_scale:
            return True
        if abs(float(track["conf"]) - last_conf) > DEDUP_CONF_EPSILON:
            return True
        # 心跳：静止太久也要补一条，否则无法判断对象是否还在。
        heartbeat = DEDUP_HEARTBEAT_S * self.dedup_scale
        return (now_s - last_at) >= heartbeat

    def _mark_written(self, track, now_s):
        self._last_written[track["id"]] = (
            list(track["bbox"]), float(track["conf"]), now_s)

    # ---- 两个入口：检测步进与在场推进 -----------------------------------

    def step(self, frame_bgr, now_ms, run_id, *, time_kind="host_receive",
             media_offset_s=None, change_regions=None, capture_seq=None):
        """跑一次检测并结算规则；detector 为 None 时返回空。

        time_kind/media_offset_s：对象观察沿用所在帧的时间类型（文件分析
        为媒体时钟），不一律标成主机接收时间。

        capture_seq（第 70 轮）：该帧在**采集时**分配的批次内递增源序号。
        它随对象观察写进 payload，成为 v2 源帧身份（相机+批次+序号）的
        真正来源；None 表示这一帧没有采集序号（合成/旧调用方），必须如实
        留空，**不得按采样时刻事后补编号**。
        """
        if self.detector is None:
            return [], []
        dets = self.detector.detect(frame_bgr) or []
        with self._lock:
            old = {tid: bool(track.get("confirmed"))
                   for tid, track in self.tracker.tracks.items()}
            # Sparse detections must not expire a confirmed stationary track.
            previous = {t["id"]: t["last"] for t in self.tracker.tracks.values()}
            for tid in previous:
                self.tracker.tracks[tid]["last"] = now_ms
            tracks = self.tracker.update(dets, now_ms)
            matched = {track["id"] for track in tracks}
            for track in list(self.tracker.tracks.values()):
                tid = track["id"]
                if tid in matched:
                    continue
                if self._region_changed(track["bbox"], change_regions):
                    self.tracker.tracks.pop(tid, None)
                elif tid in previous:
                    track["last"] = previous[tid]
            for tid, was_confirmed in old.items():
                track = self.tracker.tracks.get(tid)
                if was_confirmed:
                    continue
                if track is None:
                    self._candidate_changes.append({
                        "candidate_ref": "%s:%s:tentative:%s" % (
                            self.camera_id, run_id, tid),
                        "status": "retracted", "transition_at": now_ms / 1000.0,
                        "transition_reason": "changed_region_negative"})
                elif track.get("confirmed"):
                    self._candidate_changes.append({
                        "candidate_ref": "%s:%s:tentative:%s" % (
                            self.camera_id, run_id, tid),
                        "status": "confirmed_followup",
                        "transition_at": now_ms / 1000.0,
                        "transition_reason": "second_real_positive"})
            return self._evaluate(run_id, now_ms, time_kind=time_kind,
                                  media_offset_s=media_offset_s,
                                  capture_seq=capture_seq)

    def candidate_transitions(self):
        """Drain only changes supported by a completed real detection step."""
        with self._lock:
            changes, self._candidate_changes = self._candidate_changes, []
            return changes

    def due_hints(self, now_ms, run_id, *, time_kind="host_receive",
                  media_offset_s=None):
        """Qualified single-hit dwell, separate from objects and rule decisions."""
        from .verdict import rule_fires
        result = []
        for candidate in self.tentative_presence(now_ms, run_id):
            cell = bbox_center_cell(self.grid, candidate["bbox"])
            for zone in self.zones:
                if cell not in zone["cells"]:
                    continue
                for index, rule in enumerate(zone.get("rules") or ()):
                    threshold = float(rule.get("dwell_s", 0))
                    if threshold <= 0 or not rule_fires(
                            rule, candidate["cls"], True,
                            candidate["elapsed_s"]):
                        continue
                    result.append({
                        **candidate,
                        "hint_id": "%s:%s:%d" % (
                            candidate["candidate_ref"], zone["id"], index),
                        "zone_id": zone["id"], "rule_ref": "%s/%s" % (
                            zone["id"], rule.get("template", "enter-dwell")),
                        "threshold_s": threshold,
                        "identity_status": "unconfirmed",
                        "inference_origin": "one_real_positive_detection",
                        "time_kind": time_kind,
                        "media_offset_s": media_offset_s,
                        "evidence_state": "metadata_only",
                        "evidence_refs": [],
                        "first_detection_ref": "%s:%s:%d" % (
                            self.camera_id, run_id,
                            int(candidate["first_detected_at"] * 1000)),
                    })
        return result

    def tentative_presence(self, now_ms, run_id):
        """Elapsed candidate observations from real hits; never official object evidence.

        A candidate remains tentative until another independent detection matches it.
        Callers must not submit these records to the rule or notification projector.
        """
        with self._lock:
            result = []
            for track in self.tracker.tracks.values():
                if track.get("confirmed"):
                    continue
                cell = bbox_center_cell(self.grid, track["bbox"])
                result.append({
                    "camera_id": self.camera_id, "run_id": run_id,
                    "candidate_ref": "%s:%s:tentative:%s" % (
                        self.camera_id, run_id, track["id"]),
                    "identity_status": "tentative", "detection_count": track["count"],
                    "first_detected_at": track["bornAt"] / 1000.0,
                    "observed_at": now_ms / 1000.0,
                    "elapsed_s": max(0.0, (now_ms - track["bornAt"]) / 1000.0),
                    "cls": track["cls"], "conf": track["conf"],
                    "bbox": list(track["bbox"]),
                    "zone_ids": [z["id"] for z in self.zones if cell in z["cells"]],
                })
            return result

    @staticmethod
    def _region_changed(bbox, regions):
        if regions is None:
            return True  # A global change without localized boxes.
        x, y, w, h = bbox
        return any(x < rx + rw and rx < x + w and
                   y < ry + rh and ry < y + h for rx, ry, rw, rh in regions)

    def presence_tick(self, now_ms, run_id, *, time_kind="host_receive",
                      media_offset_s=None, capture_seq=None):
        """不跑检测，仅按跟踪状态与已流逝时间推进停留规则与心跳。

        变化门控下静止对象不会再触发检测；停留时长（dwell = 现在 -
        进区时刻）与心跳观察在这里按当前时刻结算，规则到点即触发，
        不需要为它重新跑一遍检测。

        第 71 轮：在场补写**不是**新的采集，但它确实是在某一个已采集帧上
        结算的。因此把调用方给的那一帧的采集序号**继承**下来，并在 payload
        里显式标 presence_derived_from=latest_capture：
          - 身份语义是'这条在场观察归属到该采集帧'，不是'又采了一帧'；
          - 调用方没有给序号时如实为空（不按时间推算）。
        """
        if self.detector is None:
            return [], []
        with self._lock:
            return self._evaluate(run_id, now_ms, time_kind=time_kind,
                                  media_offset_s=media_offset_s,
                                  capture_seq=capture_seq,
                                  presence_derived=True)

    # ---- 共同结算 -------------------------------------------------------

    def _evaluate(self, run_id, now_ms, *, time_kind="host_receive",
                  media_offset_s=None, capture_seq=None,
                  presence_derived=False):
        """按当前在场轨迹结算区域规则与去重观察（调用方持有 self._lock）。

        capture_seq：本次结算对应的采集序号（只有真实检测步进才有）。
        presence_tick 走的是"按已流逝时间补写"，没有新帧 → None。
        """
        tracks = self._live_tracks(now_ms)
        observations = []
        decisions = []
        now_s = now_ms / 1000.0
        live_ids = {track["id"] for track in tracks}
        # 离场（错过宽限耗尽或轨迹老化）即清理：滞留计时、去重记录与
        # 已触发锁存都不残留，避免影响下一轮进入。
        gone = [track_id for track_id in self._last_written
                if track_id not in live_ids]
        for track_id in dict.fromkeys(gone):
            self._retire(track_id)
            for zone in self.zones:
                self.zone_runtime.leave(track_id, zone["id"])
        for track in tracks:
            cell = bbox_center_cell(self.grid, track["bbox"])
            for zone in self.zones:
                in_zone = cell in zone["cells"]
                # 不在区域内也要结算：离区即清除进区时刻，重新进入时
                # 停留时长从零起算（不把离开的那段时间算成停留）。
                dwell = self.zone_runtime.update(
                    track["id"], zone["id"], in_zone, now_ms)
                if not in_zone:
                    continue
                for rule in zone.get("rules") or []:
                    if not rule_fires(rule, track["cls"], True, dwell):
                        continue
                    key = (track["id"], zone["id"], rule.get("template"),
                           rule.get("cls"))
                    if key in self._fired:
                        continue
                    self._fired.add(key)
                    decisions.append({
                        "decision_id": "rule:%s:%s:%s:%s" % (
                            self.camera_id, track["id"], zone["id"],
                            int(now_ms)),
                        "camera_id": self.camera_id,
                        "rule_ref": "%s/%s" % (zone["id"],
                                               rule.get("template")),
                        "zone_id": zone["id"],
                        "severity": rule.get("severity") or "medium",
                        "state": "closed",
                        "t_start": now_s,
                        "t_last": now_s,
                        "evidence_state": "metadata_only",
                        "payload": {"cls": track["cls"],
                                    "dwell_s": dwell,
                                    "template": rule.get("template")},
                    })
            if not self._should_write(track, now_s):
                continue
            self._mark_written(track, now_s)
            object_ref = "%s:%s:%s" % (self.camera_id, run_id, track["id"])
            # 第 51 轮：显式区分两种身份，避免再把目标观察 ID 当整帧身份。
            #   frame_id    —— **目标观察 ID**（同一帧每个目标各不相同）；
            #   observed_at —— 该采样的时刻，同一帧的所有目标相同，
            #                  配合 camera_id + run_id 才是整帧身份。
            # 下游按 (camera_id, run_id, observed_at) 归组取"整帧的全部目标"；
            # 若拿 frame_id 精确匹配，只能命中一个目标、丢掉其余目标。
            # 第 70 轮：v2 源帧身份（相机 + 采集批次 + 批次内序号）随观察落库。
            # 序号来自采集侧，不是这里按 now_ms 推算的；没有采集序号时
            # 如实为空，并标明这是"在场推进补写"而不是一次新的采集。
            _payload = {"cls": track["cls"], "conf": track["conf"],
                        "bbox": list(track["bbox"])}
            if capture_seq is not None:
                _payload["capture_batch"] = run_id
                _payload["frame_seq"] = int(capture_seq)
            if presence_derived:
                # 第 71 轮：在场补写不是新的采集；它只是结算在某个已采集
                # 帧上。显式标注来源，避免被当成又一次检测。
                _payload["presence_derived_from"] = "latest_capture"
            if capture_seq is None and not presence_derived:
                _payload["synthetic_presence"] = True
            observations.append(Observation.build(
                camera_id=self.camera_id, run_id=run_id, kind="object",
                observed_at=now_s,
                frame_id="%s:obj:%s:%d" % (self.camera_id, track["id"],
                                           int(now_ms)),
                payload=_payload,
                object_ref=object_ref, time_kind=time_kind,
                media_offset_s=media_offset_s))
        return observations, decisions
