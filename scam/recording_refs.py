"""recording_refs.py —— 事件只登记"在哪段录像的第几秒"，不另切片。

此前事件闭合时用 ffmpeg 从分段录像里再切一份片段：同一段画面存两遍，
切片还依赖 ffprobe 推算分段起点（文件 mtime + 时长），时间一偏就切错。

现在：
- 分段起点只取自我们自己录像器写的文件名 seg_YYYYmmdd-HHMMSS.mp4（本地时间）；
- 分段终点 = 下一段的起点，没有下一段时按 segment_seconds 估计；
- 事件跨段时登记多条引用；工作台用媒体片段 #t=起,止 直接播放原分段；
- 分段被保留策略删除时，引用它的事件随之删除（统一保留口径）。
"""

from __future__ import annotations

import hashlib
import os
import re

from .recorder import _SEG_RE, seg_start_time, valid_day_segments

_DAY_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def camera_segment_root(storage_root, camera_id):
    """与 SegmentRecorder 一致的单相机分段目录。"""
    return os.path.join(storage_root, str(camera_id))


def segment_timeline(camera_root, segment_seconds):
    """按起点升序返回 [(path, start, end)]；end 取下一段起点与估计时长的较小者。"""
    starts = []
    for path in valid_day_segments(camera_root):
        start = seg_start_time(path)
        if start is not None:
            starts.append((start, os.path.abspath(path)))
    starts.sort()
    timeline = []
    span = max(1.0, float(segment_seconds or 600))
    for index, (start, path) in enumerate(starts):
        end = start + span
        if index + 1 < len(starts):
            end = min(end, starts[index + 1][0])
        timeline.append((path, start, end))
    return timeline


def windows_for_event(timeline, t_start, t_end, *, pad_before_s=2.0,
                      pad_after_s=2.0):
    """事件窗口（前后各留余量）与各分段的交集 → [(path, 段起点, 段内起, 段内止)]。"""
    want_start = float(t_start) - max(0.0, float(pad_before_s))
    want_end = max(float(t_end), float(t_start)) + max(0.0, float(pad_after_s))
    hits = []
    for path, start, end in timeline:
        lo = max(want_start, start)
        hi = min(want_end, end)
        if hi <= lo:
            continue
        hits.append((path, start, lo - start, hi - start))
    return hits


def ref_id_for(event_id, segment_path):
    digest = hashlib.sha256(("%s|%s" % (
        event_id, os.path.basename(str(segment_path)))).encode(
            "utf-8")).hexdigest()
    return "rec:" + digest[:24]


def record_event_refs(store, event, camera_root, *, segment_seconds=600,
                      pad_before_s=2.0, pad_after_s=2.0, commit=True):
    """为一个事件登记录像引用；返回新登记的 ref_id 列表（无分段返回空）。"""
    t_start = float(event["t_start"])
    t_end = float(event["t_end"] if event["t_end"] is not None
                  else event["t_last"])
    timeline = segment_timeline(camera_root, segment_seconds)
    added = []
    for path, seg_start, off_start, off_end in windows_for_event(
            timeline, t_start, t_end, pad_before_s=pad_before_s,
            pad_after_s=pad_after_s):
        ref_id = ref_id_for(event["event_id"], path)
        inserted = store.add_recording_ref(
            ref_id, event["event_id"], event["camera_id"], path, seg_start,
            off_start, off_end, seg_start + off_start, seg_start + off_end,
            commit=False)
        if inserted:
            added.append(ref_id)
    if commit:
        store.conn.commit()
    return added


def make_recording_hook(*, storage_root, segment_seconds_for=None,
                        pad_before_s=2.0, pad_after_s=2.0):
    """事件闭合时调用：context 需含 store、event（行）与 camera_id。"""
    def hook(context):
        store = context.get("store")
        event = context.get("event")
        camera_id = context.get("camera_id") or (event or {}).get("camera_id")
        if store is None or event is None or not camera_id:
            return {"error": "identity_missing"}
        seconds = (segment_seconds_for(camera_id)
                   if segment_seconds_for is not None else 600)
        root = camera_segment_root(storage_root, camera_id)
        if not os.path.isdir(root):
            return {"error": "segments_missing", "refs": []}
        refs = record_event_refs(store, event, root,
                                 segment_seconds=seconds,
                                 pad_before_s=pad_before_s,
                                 pad_after_s=pad_after_s)
        return {"refs": refs}

    return hook


def resolve_segment_file(segment_path):
    """库里登记的分段路径 → 可读文件；只认录像器的分段命名与日期目录。

    返回 (绝对路径, None) 或 (None, 原因码)。路径来自库而不是请求参数，
    这里再校验一次结构，防止库被改写后成为任意文件读取。
    """
    path = os.path.abspath(str(segment_path or ""))
    name = os.path.basename(path)
    if not _SEG_RE.search(name) or not name.startswith("seg_"):
        return None, "not_a_segment"
    day = os.path.basename(os.path.dirname(path))
    if not _DAY_DIR_RE.match(day):
        return None, "not_a_segment"
    if not os.path.isfile(path):
        return None, "missing"
    return path, None
