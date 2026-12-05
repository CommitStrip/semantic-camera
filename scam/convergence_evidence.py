"""事件证据：帧与关系裁图按内容哈希落盘，事件只登记引用。

设计 §5.1：Evidence 必须有哈希、时间、来源与完整性；证据不能成为第二事件
真值，只作为事件的受控附件。写入失败只降级证据状态，不阻断事件记录。

存放（v11）：<事件库目录>/evidence/blobs/<sha 前两位>/<sha>.jpg。同一内容只
存一份；事件↔证据关系写在 event_evidence 表里。超分/增强裁图只交给模型，
不落盘。
"""

from __future__ import annotations

import os
import time

from .blob_store import encode_jpeg, put_blob
from .event_store import EventStore


def evidence_root(event_db):
    """证据根：与事件库同目录的 evidence/。"""
    return os.path.join(os.path.dirname(os.path.abspath(event_db)), "evidence")


def _store_jpeg(event_db, store, *, kind, prefix, camera_id, event_id, image,
                role, observed_at, quality, root=None, meta=None):
    content = encode_jpeg(image, quality)
    if content is None:
        return None, "encode_failed"
    base = root or evidence_root(event_db)
    try:
        digest, relative, _created = put_blob(base, content)
    except OSError as exc:
        return None, "io_error:%s" % (type(exc).__name__,)
    db_dir = os.path.dirname(os.path.abspath(event_db))
    # 路径相对事件库目录保存，不把主机绝对路径写进数据库。
    stored_path = os.path.relpath(
        os.path.join(base, *relative.split("/")), db_dir).replace(os.sep, "/")
    evidence_id = "%s:%s" % (prefix, digest[:32])
    own = store is None
    target = EventStore(event_db) if own else store
    try:
        inserted = target.record_evidence(
            evidence_id, camera_id, kind, stored_path, digest, len(content),
            t_start=observed_at, t_end=observed_at, source="convergence",
            created_at=time.time(), commit=False)
        if not inserted:
            # 同内容已登记过：文件刚按内容重写/确认过，状态恢复为可用。
            target.mark_evidence_state(evidence_id, "available", commit=False)
        if event_id and target.get_event(event_id) is not None:
            target.link_evidence(event_id, evidence_id, role, commit=False)
        if meta:
            target.set_evidence_meta(evidence_id, meta, commit=False)
        target.conn.commit()
    except Exception:
        target.conn.rollback()
        raise
    finally:
        if own:
            target.close()
    return evidence_id, None


def save_event_frame(event_db, camera_id, event_id, frame_bgr, *,
                     observed_at, root=None, quality=90, store=None,
                     role="best_frame"):
    """保存事件帧（内容哈希去重）并关联到事件；返回 (evidence_id, 原因码)。

    失败返回 (None, 原因码)；绝不抛异常阻断事件链。store 给定时复用调用方
    的连接（运行时持有唯一写连接，另开连接容易互相等待）。
    """
    if frame_bgr is None:
        return None, "frame_missing"
    try:
        return _store_jpeg(event_db, store, kind="frame", prefix="frame",
                           camera_id=camera_id, event_id=event_id,
                           image=frame_bgr, role=role,
                           observed_at=observed_at, quality=quality,
                           root=root)
    except Exception as exc:  # noqa: BLE001
        return None, "error:%s" % (type(exc).__name__,)


def save_crop_image(event_db, camera_id, event_id, crop_bgr, *,
                    crop_id=None, payload=None, observed_at, root=None,
                    quality=90, store=None):
    """保存关系裁图（kind="crop"）；失败返回 (None, 原因码)，绝不抛异常。

    crop_id 只进元信息（文件名是内容哈希，不再内嵌事件号/裁图号）。
    """
    if crop_bgr is None:
        return None, "crop_missing"
    # 元信息只在调用方给了 payload 时写（与旧行为一致）；crop_id 随之记录。
    meta = dict(payload) if payload else None
    if meta is not None and crop_id is not None:
        meta.setdefault("crop_id", str(crop_id))
    try:
        return _store_jpeg(event_db, store, kind="crop", prefix="crop",
                           camera_id=camera_id, event_id=event_id,
                           image=crop_bgr, role="crop",
                           observed_at=observed_at, quality=quality,
                           root=root, meta=meta)
    except Exception as exc:  # noqa: BLE001
        return None, "error:%s" % (type(exc).__name__,)
